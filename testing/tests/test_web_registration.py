import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from core.coordinator import Coordinator
from core.web_audit.profile import enqueue_profile
from core.web_audit.registration import (
    ACCOUNT, ACTIVATION, ACTIVATION_ATTEMPT, MAILBOX, SUBMISSION, activation_observations, registration_submission,
    reserve_submission,
)
from core.web_audit.worker import handle
from core.web_audit.workflow import catalogue_results, enqueue_interaction, handle_job


URL = 'http://127.0.0.1:8080/'
AUTH = {'authorized_test_registration': True, 'isolated_mailbox': True, 'correlation_id': 'reg-fixture'}
TOKEN = 'synthetic-activation-token'
ACCOUNT_ID = 'synthetic-account-id'


def scope(url=URL, environment='test'):
    return {'site_id': 'fixture-shop', 'run_id': 'fixture-run', 'environment': environment,
            'allowed_hosts': ['127.0.0.1'], 'allowed_ports': [urlsplit(url).port], 'primary_url': url}


def criteria(*ids):
    return {name: {'operator': 'eq', 'expected': True} for name in ids}


def submission(url=URL, context=AUTH):
    return {
        'url': url, 'applicable': criteria('C1', 'C2', 'C3'), 'profile_context': context,
        'interaction': {'action': 'registration_submission', 'expected': {
            'post_url': url + 'register', 'receipt_url': url + 'receipt', 'email_field': 'email',
            'email_selector': '#email', 'password_selector': '#password', 'submit_selector': '#register',
            'confirmation_selector': '#confirmation', 'confirmation_text': 'Test account pending',
            'account_state': 'pending_verification',
        }},
    }


def preview(url=URL):
    return {'url': url, 'applicable': criteria('C1', 'C2', 'C3'),
            'interaction': {'action': 'registration_preview', 'expected': {'checkpoints': [
                {'criterion': 'C1', 'selector': 'form'},
                {'criterion': 'C2', 'key': 'Tab', 'selector': '#email', 'focused': True},
                {'criterion': 'C3', 'selector': '#guest'},
            ]}}}


def split_registration(url=URL):
    browser = submission(url)
    browser['applicable'] = criteria('C1', 'C2')
    expected = browser['interaction']['expected']
    del expected['receipt_url'], expected['account_state']
    return {
        MAILBOX: {'applicable': criteria('C1'), 'registration_receipt': {
            'receipt_url': url + 'mailbox', 'correlation_id': AUTH['correlation_id'],
        }},
        ACCOUNT: {'applicable': criteria('C1'), 'registration_receipt': {
            'receipt_url': url + 'account', 'correlation_id': AUTH['correlation_id'],
            'account_state': 'pending_verification',
        }},
        SUBMISSION: browser,
    }


def registration_with_activation(url=URL):
    return {ACTIVATION: {'applicable': criteria('C1', 'C2', 'C3'), 'registration_activation': {
        'activation_url': url + 'activate', 'authorized_test_activation': True,
    }}, **split_registration(url)}


def descriptor(url=URL):
    settings = submission(url)
    return {**settings['interaction'], **{key: scope(url)[key] for key in ('site_id', 'environment', 'run_id')},
            'url': url, 'profile': 'default', 'profile_context': AUTH}


class Site(BaseHTTPRequestHandler):
    def respond(self, text, content_type='text/html', status=200):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        requested = urlsplit(self.path)
        if requested.path == '/activate':
            if parse_qs(requested.query).get('token') != [TOKEN]:
                self.respond('', status=400)
                return
            self.server.activation_attempts += 1
            self.server.account_state = 'active'
            self.send_response(303)
            self.send_header('Location', '/activation-redirect')
            self.end_headers()
            return
        if requested.path == '/activation-redirect':
            self.server.activation_redirects += 1
            self.respond('')
            return
        if requested.path in ('/account', '/mailbox'):
            correlation = parse_qs(requested.query)['correlation_id'][0]
            self.server.receipts.append((requested.path, correlation))
            receipt = {'correlation_id': correlation, 'verification_token': 'never-store-this'}
            if requested.path == '/account':
                receipt.update(account_count=len(self.server.addresses), account_state=self.server.account_state,
                               account_id=ACCOUNT_ID)
            else:
                receipt.update(verification_count=1, isolated_mailbox=True,
                               recipient=correlation + '@registration.invalid',
                               activation_url=f'http://127.0.0.1:{self.server.server_port}/activate?token={TOKEN}')
            self.respond(json.dumps(receipt), 'application/json')
            return
        if self.path.startswith('/receipt?'):
            request = parse_qs(urlsplit(self.path).query)['correlation_id'][0]
            self.respond(json.dumps({'correlation_id': request, 'account_count': len(self.server.addresses),
                                     'account_state': 'pending_verification', 'verification_count': 1,
                                     'isolated_mailbox': True, 'verification_token': 'never-store-this'}), 'application/json')
            return
        self.respond('''<html lang="cs"><form action="/register" method="post">
            <label for="email">Email</label><input id="email" name="email" type="email" required>
            <label for="password">Password</label><input id="password" name="password" type="password" required>
            <button id="register" type="submit">Register</button></form><a id="guest" href="/guest">Guest</a></html>''')

    def do_POST(self):
        submitted = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
        self.server.addresses.extend(submitted.get('email', []))
        self.respond('<p id="confirmation">Test account pending</p>')

    def log_message(self, *_):
        pass


class RegistrationTests(TestCase):
    def test_activation_requires_both_receipts_pending_state_and_authorized_loopback(self):
        for variant in ('missing-account', 'missing-mailbox', 'already-active', 'unauthorized', 'outside'):
            scenarios = registration_with_activation()
            activation = scenarios[ACTIVATION]['registration_activation']
            if variant == 'missing-account':
                del scenarios[ACCOUNT]
            elif variant == 'missing-mailbox':
                del scenarios[MAILBOX]
            elif variant == 'already-active':
                scenarios[ACCOUNT]['registration_receipt']['account_state'] = 'active'
            elif variant == 'unauthorized':
                activation['authorized_test_activation'] = False
            else:
                activation['activation_url'] = 'https://shop.example/activate'
            with self.subTest(variant=variant), Coordinator() as queue:
                with self.assertRaises(ValueError):
                    enqueue_profile(queue, scope(), {'scenarios': scenarios, 'notify': True})
                self.assertIsNone(queue.claim('fixture'))

    def test_activation_stays_blocked_if_either_receipt_fails(self):
        for failing in (ACCOUNT, MAILBOX):
            with self.subTest(failing=failing), TemporaryDirectory() as root, Coordinator() as queue:
                run = enqueue_profile(queue, scope(), {'scenarios': registration_with_activation()})

                def capture(*_args):
                    return {'html': b'<html lang="cs"></html>'}

                def interact(*_args):
                    return {name: {'complete': True, 'actual': True, 'evidence': ['fixture']}
                            for name in ('C1', 'C2')}

                def receipt(_, url, kinds, **kwargs):
                    self.assertFalse(kwargs['follow_redirects'])
                    target = urlsplit(url)
                    if target.path == '/account':
                        record = {'account_count': int(failing != ACCOUNT), 'account_state': 'pending_verification'}
                    elif target.path == '/mailbox':
                        record = {'verification_count': int(failing != MAILBOX), 'isolated_mailbox': True,
                                  'recipient': 'reg-fixture@registration.invalid'}
                    else:
                        self.fail('Failed prerequisites must block activation')
                    return {'file': json.dumps({**record, 'correlation_id': AUTH['correlation_id']}).encode()}

                with patch('core.web_audit.registration.http_collect', side_effect=receipt) as reads:
                    while job := queue.claim('fixture'):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=capture, interact=interact))
                    self.assertEqual(reads.call_count, 2)
                result = catalogue_results(queue, run['jobs'])[ACTIVATION]
                self.assertEqual(result['blocked_by']['job_id'], run['jobs'][failing])

    def test_activation_rejects_altered_link_and_checks_same_account(self):
        scenarios = registration_with_activation()
        settings = scenarios[ACTIVATION]['registration_activation']
        account, mailbox = (scenarios[key]['registration_receipt'] for key in (ACCOUNT, MAILBOX))
        link = URL + 'activate?token=' + TOKEN

        def proof(**values):
            return {'file': json.dumps({'correlation_id': AUTH['correlation_id'], **values}).encode()}

        pending = proof(account_count=1, account_state='pending_verification', account_id=ACCOUNT_ID)

        def email(url):
            return proof(verification_count=1, isolated_mailbox=True, recipient='reg-fixture@registration.invalid',
                         activation_url=url)

        with TemporaryDirectory() as root:
            for url in (link + '&other=1', link + '#fragment', URL + 'other?token=' + TOKEN,
                        'https://example.org/activate?token=' + TOKEN):
                with self.subTest(url=url), patch('core.web_audit.registration.http_collect',
                                                  side_effect=[pending, email(url)]) as request:
                    reserve = MagicMock(return_value=True)
                    result = activation_observations(settings, account, mailbox, scope(), root, reserve)
                    self.assertFalse(result['C2']['actual'])
                    self.assertEqual(request.call_count, 2)
                    reserve.assert_not_called()
            with patch('core.web_audit.registration.http_collect', side_effect=[
                pending, email(link), {'http': b'{"status":200}'},
                proof(account_count=1, account_state='active', account_id='wrong-account'),
            ]) as request:
                result = activation_observations(settings, account, mailbox, scope(), root, lambda: True)
                self.assertTrue(result['C2']['actual'])
                self.assertFalse(result['C3']['actual'])
                self.assertFalse(request.call_args_list[2].kwargs['follow_redirects'])
            with patch('core.web_audit.registration.http_collect', side_effect=[pending, email(link)]) as request:
                result = activation_observations(settings, account, mailbox, scope(), root, lambda: False)
                self.assertNotIn('C2', result)
                self.assertEqual(request.call_count, 2)

    def test_activation_reservation_prevents_reopening_link_after_timeout(self):
        scenarios = registration_with_activation()
        settings = scenarios[ACTIVATION]['registration_activation']
        account, mailbox = (scenarios[key]['registration_receipt'] for key in (ACCOUNT, MAILBOX))
        link = URL + 'activate?token=' + TOKEN
        pending = {'file': json.dumps({'correlation_id': AUTH['correlation_id'], 'account_count': 1,
                                       'account_state': 'pending_verification', 'account_id': ACCOUNT_ID}).encode()}
        mail = {'file': json.dumps({'correlation_id': AUTH['correlation_id'], 'verification_count': 1,
                                    'isolated_mailbox': True, 'recipient': 'reg-fixture@registration.invalid',
                                    'activation_url': link}).encode()}
        with TemporaryDirectory() as root, Coordinator() as queue:
            queue.enqueue(id=ACTIVATION, task=ACTIVATION, role='overovatel', resource='verify_cpu',
                          phase='verify_cpu', payload={})
            job = queue.claim('fixture')

            def reserve():
                return reserve_submission(queue, job, ACTIVATION_ATTEMPT)

            with patch('core.web_audit.registration.http_collect',
                       side_effect=[pending, mail, TimeoutError, pending, pending, mail]) as request:
                first = activation_observations(settings, account, mailbox, scope(), root, reserve)
                second = activation_observations(settings, account, mailbox, scope(), root, reserve)
                self.assertNotIn('C2', first)
                self.assertNotIn('C2', second)
                self.assertEqual(sum(call.args[1] == link for call in request.call_args_list), 1)

    def test_followups_require_correlated_test_submission_before_queueing(self):
        for variant in ('missing', 'different', 'duplicate', 'outside'):
            scenarios = split_registration()
            if variant == 'missing':
                del scenarios[SUBMISSION]
            elif variant == 'different':
                scenarios[MAILBOX]['registration_receipt']['correlation_id'] = 'another-run'
            elif variant == 'duplicate':
                scenarios['SHOP-REG-03'] = submission()
            else:
                scenarios[ACCOUNT]['registration_receipt']['receipt_url'] = 'https://shop.example/account'
            with self.subTest(variant=variant), Coordinator() as queue:
                with self.assertRaises(ValueError):
                    enqueue_profile(queue, scope(), {'scenarios': scenarios})
                self.assertIsNone(queue.claim('fixture'))

    def test_receipt_checks_are_independent_and_wait_for_successful_browser_result(self):
        expected = {
            'account': (0, 'pending_verification'), 'mailbox': (1, 'reg-fixture@registration.invalid'),
        }

        def capture(_, url, profile, kinds):
            return {'html': b'<html lang="cs"></html>'}

        for post_result in (True, False, None):
            with self.subTest(post_result=post_result), TemporaryDirectory() as root, Coordinator() as queue:
                run = enqueue_profile(queue, scope(), {'scenarios': split_registration()})

                def interact(descriptor, manifest):
                    self.assertIs(descriptor['submission_only'], True)
                    if post_result is None:
                        return {}
                    return {name: {'complete': True, 'actual': post_result, 'evidence': ['fixture']}
                            for name in ('C1', 'C2')}

                def receipt(_, url, kinds, **kwargs):
                    self.assertFalse(kwargs['follow_redirects'])
                    target = urlsplit(url)
                    correlation = parse_qs(target.query)['correlation_id'][0]
                    self.assertEqual(correlation, AUTH['correlation_id'])
                    source = target.path.strip('/')
                    count, detail = expected[source]
                    value = ({'account_count': count, 'account_state': detail} if source == 'account' else
                             {'verification_count': count, 'isolated_mailbox': True, 'recipient': detail})
                    return {'file': json.dumps({**value, 'correlation_id': correlation,
                                                'token': 'never-store-this'}).encode()}

                with patch('core.web_audit.registration.http_collect', side_effect=receipt) as reads:
                    while job := queue.claim('fixture'):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=capture, interact=interact))
                    results = catalogue_results(queue, run['jobs'])
                    if post_result is True:
                        self.assertEqual(reads.call_count, 2)
                        self.assertEqual(results[ACCOUNT]['verdict'], 'NESPLNĚNO')
                        self.assertEqual(results[MAILBOX]['verdict'], 'SPLNĚNO')
                        self.assertTrue(all(b'never-store-this' not in path.read_bytes()
                                            and b'@registration.invalid' not in path.read_bytes()
                                            for path in (Path(root) / 'artifacts').iterdir()))
                    else:
                        reads.assert_not_called()
                        for identity in (ACCOUNT, MAILBOX):
                            self.assertEqual(results[identity]['blocked_by']['job_id'], run['jobs'][SUBMISSION])

    def test_submit_fails_before_queueing_outside_test_or_without_authorized_mail(self):
        for env, settings in (
            ('production', submission()), ('staging', submission()),
            ('test', submission(context={**AUTH, 'isolated_mailbox': False})),
            ('test', submission('https://shop.example/')),
        ):
            with self.subTest(env=env, settings=settings), Coordinator() as queue, self.assertRaises(ValueError):
                try:
                    enqueue_profile(queue, scope(environment=env), {'preflight': {'website_type': 'shop'},
                                                                    'scenarios': {'SHOP-REG-03': settings}})
                finally:
                    self.assertIsNone(queue.claim('fixture'))

    def test_browser_only_submission_saves_post_status_and_does_not_read_receipts(self):
        page, context = MagicMock(), MagicMock()
        page.locator.return_value.evaluate.return_value = {'method': 'post', 'url': URL + 'register'}
        page.locator.return_value.first.inner_text.return_value = 'Test account pending'
        event = page.expect_response.return_value.__enter__.return_value
        interaction = {**descriptor(), 'submission_only': True,
                       'expected': split_registration()[SUBMISSION]['interaction']['expected']}

        def capture(_, url, kinds, *, observe, **kwargs):
            return observe(page, context)

        with TemporaryDirectory() as root, patch('core.web_audit.registration.browser_collect', side_effect=capture):
            for status, accepted in ((200, True), (303, True), (422, False)):
                event.value.status = status
                result = registration_submission(interaction, scope(), root)
                self.assertEqual(set(result), {'C1', 'C2'})
                self.assertTrue(result['C1']['actual'])
                self.assertIs(result['C2']['actual'], accepted)
            context.request.get.assert_not_called()

    def test_no_submit_scenario_rejects_enter_click_and_submit_action(self):
        for change in ({'key': 'Enter'}, {'action': 'click'}, {'key': 'Space'}):
            settings = preview()
            settings['interaction']['expected']['checkpoints'][1].update(change)
            with Coordinator() as queue, self.assertRaisesRegex(ValueError, 'without submission'):
                enqueue_profile(queue, scope(), {'scenarios': {'SHOP-REG-01': settings}})
        with Coordinator() as queue, self.assertRaisesRegex(ValueError, 'own registration'):
            enqueue_profile(queue, scope(), {'scenarios': {'SHOP-REG-01': submission()}})

    def test_runtime_requires_test_scope_and_blocks_non_synthetic_post_body(self):
        with TemporaryDirectory() as root:
            with patch('core.web_audit.registration.browser_collect') as browser:
                with self.assertRaisesRegex(ValueError, 'isolated test run'):
                    registration_submission(descriptor(), scope(environment='production'), root)
                browser.assert_not_called()

            def capture(*_, local_post_url, local_post_guard, **kwargs):
                self.assertEqual(local_post_url, URL + 'register')
                allowed = 'email=reg-fixture%40registration.invalid&password=fixture'
                headers = {'content-type': 'application/x-www-form-urlencoded'}
                for data in ('email=person%40example.org', allowed + '&email=person%40example.org', ''):
                    self.assertFalse(local_post_guard(SimpleNamespace(post_data=data, headers=headers)))
                self.assertFalse(local_post_guard(SimpleNamespace(post_data=allowed, headers={})))
                self.assertTrue(local_post_guard(SimpleNamespace(post_data=allowed, headers=headers)))
                return {}

            with patch('core.web_audit.registration.browser_collect', side_effect=capture):
                self.assertEqual(registration_submission(descriptor(), scope(), root), {})

    def test_interrupted_submission_is_reserved_and_never_automatically_requeued(self):
        with Coordinator() as queue:
            identity = enqueue_interaction(queue, descriptor())
            self.assertEqual(enqueue_interaction(queue, descriptor()), identity)
            job = queue.claim('fixture')
            def interrupted(*args):
                raise RuntimeError('interrupted after reservation')

            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                handle_job(queue, job, artifact_root='.', collect=None, interact=interrupted)
            self.assertFalse(handle_job(queue, job, artifact_root='.', collect=None, interact=interrupted))
            queue.db.execute('UPDATE job SET lease_until=0 WHERE id=?', (identity,))
            self.assertTrue(queue.recover(identity, job['token'], stopped=True, safe_to_retry=True))
            self.assertEqual(queue.get_job(identity)['state'], 'blocked')
            self.assertIsNone(queue.claim('fixture'))

    def test_security_uses_pinned_project_evidence_without_browser_or_model(self):
        import hashlib

        with TemporaryDirectory() as root, Coordinator() as queue:
            raw = b'{"identity":true,"limits":false,"privacy":true}'
            (Path(root) / 'security.json').write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            bindings = {f'C{index}': {'scalar': True, 'cases': {'audit': {
                'file': 'security.json', 'sha256': digest, 'path': [field],
            }}} for index, field in enumerate(('identity', 'limits', 'privacy'), start=1)}
            settings = {'applicable': criteria('C1', 'C2', 'C3'), 'evidence_bindings': bindings}
            run = enqueue_profile(queue, scope(environment='production'), {'scenarios': {'SHOP-REG-02': settings}})
            def unexpected(*args):
                self.fail('Security scenario must use pinned project evidence')

            self.assertTrue(handle_job(queue, queue.claim('fixture'), artifact_root=root, collect=unexpected,
                                       observe=unexpected, review=unexpected, interact=unexpected, model=unexpected))
            self.assertEqual(catalogue_results(queue, run['jobs'])['SHOP-REG-02']['verdict'], 'NESPLNĚNO')

    def test_submission_result_requires_correlated_receipt_and_redacts_its_fields(self):
        page, context = MagicMock(), MagicMock()
        page.locator.return_value.evaluate.return_value = {'method': 'post', 'url': URL + 'register'}
        confirmation = page.locator.return_value.first
        confirmation.inner_text.return_value = 'Test account pending'
        receipt = context.request.get.return_value
        receipt.ok = True
        receipt.json.return_value = {'correlation_id': 'reg-fixture', 'account_count': 1,
                                     'account_state': 'pending_verification', 'verification_count': 1,
                                     'isolated_mailbox': True, 'secret': 'never-store-this'}

        def capture(_, url, kinds, *, observe, **kwargs):
            return observe(page, context)

        with TemporaryDirectory() as root, patch('core.web_audit.registration.browser_collect', side_effect=capture):
            outcome = registration_submission(descriptor(), scope(), root)
            self.assertTrue(all(result['complete'] and result['actual'] for result in outcome.values()))
            receipt.json.return_value['correlation_id'] = 'another-registration'
            outcome = registration_submission(descriptor(), scope(), root)
            self.assertFalse(outcome['C2']['complete'])
            self.assertFalse(outcome['C3']['complete'])
            page.locator.return_value.evaluate.return_value = {'method': 'get', 'url': URL + 'register'}
            page.locator.return_value.click.reset_mock()
            self.assertEqual(registration_submission(descriptor(), scope(), root), {})
            page.locator.return_value.click.assert_not_called()
            self.assertTrue(all(b'never-store-this' not in path.read_bytes()
                                for path in (Path(root) / 'artifacts').iterdir()))

    def test_browser_preview_has_zero_posts_and_isolated_submission_has_one(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest('Playwright is not installed')
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True, timeout=8000)
            except Error as error:
                if "Executable doesn't exist" in str(error) or 'error while loading shared libraries' in str(error):
                    self.skipTest('Playwright Chromium or its runtime libraries are unavailable')
                raise
            browser.close()

        with ThreadingHTTPServer(('127.0.0.1', 0), Site) as site, TemporaryDirectory() as root:
            site.addresses = []
            site.receipts = []
            site.account_state = 'pending_verification'
            site.activation_attempts = 0
            site.activation_redirects = 0
            listener = Thread(target=site.serve_forever, daemon=True)
            listener.start()
            self.addCleanup(listener.join, 3)
            self.addCleanup(site.shutdown)
            url = f'http://127.0.0.1:{site.server_port}/'
            with patch.dict('os.environ', {'CODEX_WEB_AUDIT_ARTIFACTS': root}):
                for identity, settings, env, addresses in (
                    ('SHOP-REG-01', preview(url), 'production', []),
                    ('SHOP-REG-03', submission(url), 'test', ['reg-fixture@registration.invalid']),
                ):
                    with self.subTest(identity=identity), Coordinator() as queue:
                        run = enqueue_profile(queue, scope(url, env), {
                            'environment': {'name': env, 'origin': url.rstrip('/')},
                            'scenarios': {identity: settings},
                        })
                        while job := queue.claim('fixture'):
                            self.assertTrue(handle(queue, job))
                        result = catalogue_results(queue, run['jobs'])[identity]
                        self.assertEqual(result['verdict'], 'SPLNĚNO', result)
                        self.assertEqual(site.addresses, addresses)
                site.addresses.clear()
                with Coordinator() as queue:
                    run = enqueue_profile(queue, scope(url), {
                        'environment': {'name': 'test', 'origin': url.rstrip('/')},
                        'scenarios': registration_with_activation(url),
                    })
                    while job := queue.claim('fixture'):
                        self.assertTrue(handle(queue, job))
                    results = catalogue_results(queue, run['jobs'])
                    for identity in (SUBMISSION, ACCOUNT, MAILBOX, ACTIVATION):
                        self.assertEqual(results[identity]['verdict'], 'SPLNĚNO', results[identity])
                    self.assertEqual(queue.task_item_progress(run['jobs'][ACTIVATION])['total'], 1)
                self.assertEqual(site.addresses, ['reg-fixture@registration.invalid'])
                self.assertEqual(site.activation_attempts, 1)
                self.assertEqual(site.activation_redirects, 0)
                self.assertEqual(site.account_state, 'active')
                self.assertCountEqual(site.receipts, [('/account', 'reg-fixture')] * 3 + [('/mailbox', 'reg-fixture')] * 2)
            for secret in ('never-store-this', TOKEN, ACCOUNT_ID):
                self.assertTrue(all(secret.encode() not in path.read_bytes()
                                    for path in (Path(root) / 'artifacts').iterdir()))
