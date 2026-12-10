from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.shop_search import ACTION, SCENARIO, _read_saved_product
from core.web_audit.worker import handle
from core.web_audit.workflow import catalogue_results, enqueue_capture, handle_job, read_snapshot


URL = 'https://shop.example.test/'
SKU = 'lamp-1'
POLICY = {
    'sku': SKU, 'brand': 'Acme', 'category': 'lights', 'search_category': 'lights', 'query': 'blikačka',
    'brand_control': '#brand', 'brand_active': '#brand-on', 'category_control': '#category',
    'category_active': '#category-on', 'query_input': '#query', 'search_button': '#search',
    'next_page': '#next', 'page_marker': '#page', 'first_page': '1', 'second_page': '2', 'cards': '.card',
    'search_with_brand': True,
}


def scope(url=URL):
    origin = urlsplit(url)
    return {'run_id': 'search-fixture', 'site_id': 'fixture-shop', 'environment': 'test', 'primary_url': url,
            'allowed_hosts': [origin.hostname], **({'allowed_ports': [origin.port]} if origin.port else {})}


def profile(*, dependent=False, actual=SKU, expected=SKU, complete=True):
    settings = {'interaction': {'action': ACTION, 'expected': deepcopy(POLICY)}, 'requires_product_search': dependent}
    scenarios = {SCENARIO: settings}
    if dependent:
        scenarios['UX-WIKI-01'] = {
            'applicable': {'C1': {'operator': 'eq', 'expected': True}, 'C2': {'operator': 'eq', 'expected': expected}},
            'observations': {'C1': {'complete': True, 'actual': True, 'evidence': ['fixture-catalog']},
                             'C2': {'complete': complete, 'actual': actual, 'evidence': ['fixture-product']}},
        }
    return {'scenarios': scenarios, 'finalize_report': True}


def saved_settings(url):
    return {'urls': {sku: url + f'detail/{sku}' for sku in ('lamp-1', 'lamp-2')}, 'fields': {
        'sku': {'selector': '#product-sku'}, 'brand': {'selector': '#product-brand'},
        'category': {'selector': '#product-category'},
    }}


def product_detail(sku):
    return (f'<span id="product-sku">{sku}</span><span id="product-brand">Acme</span>'
            '<span id="product-category">lights</span>').encode()


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        location = urlsplit(self.path)
        if location.path.startswith('/detail/'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(product_detail(location.path.rsplit('/', 1)[-1]))
            return
        params = parse_qs(location.query)
        q = params.get('q', [''])[0]
        brand = params.get('brand', [''])[0]
        category = params.get('category', [''])[0]
        page = params.get('page', ['1'])[0]
        brand_status = '' if not brand else '<span id="brand-on">Acme</span>'
        category_status = '' if not category else '<span id="category-on">Lights</span>'
        display = 'lamp-2' if page == '2' else 'lamp-1'
        brand_hint = 'data-brand="Wrong"' if self.server.conflicting_brand else ''
        next_values = {'brand': brand, 'page': '2'}
        if not self.server.loses_query:
            next_values['q'] = q
        next_url = escape(urlencode(next_values))
        brand_url = escape(urlencode({'brand': 'acme', 'q': q}))
        next_button = f'<a id="next" href="/?{next_url}">Next</a>' if page == '1' else ''
        html = f'''<html lang="cs"><body>
            <a id="brand" href="/?{brand_url}">Acme</a>{brand_status}
            <a id="category" href="/?brand=acme&amp;category=lights">Lights</a>{category_status}
            <form method="get"><input id="query" name="q" value="{escape(q)}"><button id="search">Search</button></form>
            <span id="page">{page}</span><div class="card" data-sku="{display}" {brand_hint}></div>
            {next_button}</body></html>'''
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(html.encode())

    def log_message(self, *_):
        pass


class ShopSearchTests(TestCase):
    def test_dependency_blocks_browser_for_failed_predecessor_and_reports_why(self):
        for complete, verdict in ((True, 'NESPLNĚNO'), (False, 'NEOVĚŘENO')):
            with self.subTest(verdict=verdict), TemporaryDirectory() as root, Coordinator() as queue:
                plan = enqueue_profile(queue, scope(), profile(dependent=True, actual='other-sku', complete=complete))
                def unexpected(*args):
                    self.fail('Dependent browser action must not run')

                while job := queue.claim('fixture'):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=lambda *_: {'html': b'<p>shop</p>'},
                                               interact=unexpected))
                results = catalogue_results(queue, plan['jobs'])
                self.assertEqual(results['UX-WIKI-01']['verdict'], verdict)
                self.assertEqual(results[SCENARIO]['state'], 'blocked')
                self.assertEqual(results[SCENARIO]['blocked_by'], {'job_id': plan['jobs']['UX-WIKI-01'], 'verdict': verdict})

    def test_dependency_releases_browser_only_after_verified_same_sku(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = enqueue_profile(queue, scope(), profile(dependent=True))
            calls = []
            def observe(action, _snapshot):
                self.assertEqual(queue.get_job(plan['jobs']['UX-WIKI-01'])['verdict'], 'SPLNĚNO')
                calls.append(action['expected']['sku'])
                return {key: {'complete': True, 'actual': True, 'evidence': ['fixture-search']} for key in ('C1', 'C2', 'C3')}

            while job := queue.claim('fixture'):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=lambda *_: {'html': b'<p>shop</p>'},
                                           interact=observe))
            self.assertEqual(calls, [SKU])
            self.assertEqual(catalogue_results(queue, plan['jobs'])[SCENARIO]['verdict'], 'SPLNĚNO')
            self.assertEqual(queue.get_job(plan['report_job_id'])['verdict'], 'SPLNĚNO')

    def test_profile_rejects_mismatched_sku_before_queueing(self):
        with Coordinator() as queue, self.assertRaisesRegex(ValueError, 'same SKU'):
            try:
                enqueue_profile(queue, scope(), profile(dependent=True, expected='other-sku'))
            finally:
                self.assertIsNone(queue.claim('fixture'))

    def test_saved_product_detail_must_prove_the_requested_sku(self):
        with TemporaryDirectory() as root:
            saved = saved_settings(URL)
            detail = saved['urls'][SKU]
            digest = put_blob(root, product_detail('wrong-sku'))
            manifest = {'scope': scope(), 'artifacts': [
                {'url': detail, 'kind': 'html', 'profile': 'default', 'sha256': digest},
            ]}
            self.assertEqual(_read_saved_product(root, manifest, saved, 'default', SKU), ({}, []))

    def test_previous_run_reuses_only_product_details_with_compatible_evidence(self):
        for case in ('valid', 'wrong_environment', 'wrong_revision', 'expired', 'corrupt_blob', 'missing_job'):
            with self.subTest(case=case), TemporaryDirectory() as root, Coordinator() as queue:
                current = scope()
                previous = {**current, 'run_id': 'previous-search'}
                if case == 'wrong_environment':
                    previous['environment'] = 'production'
                if case == 'wrong_revision':
                    previous['revision'] = 'other-revision'
                saved = saved_settings(URL)
                detail = saved['urls'][SKU]
                settings = profile()
                settings['scenarios'][SCENARIO]['interaction']['expected']['saved_product_details'] = saved
                requests = [{'url': url, 'kinds': ['html']} for url in (URL, detail)]
                original_id = enqueue_capture(queue, previous, requests)
                original_collect = lambda *_: {'html': product_detail(SKU)}
                clock = datetime.now(timezone.utc) - timedelta(hours=25 if case == 'expired' else 1)
                with patch('core.web_audit.capture.datetime', wraps=datetime) as capture_clock:
                    capture_clock.now.return_value = clock
                    self.assertTrue(handle_job(queue, queue.claim('fixture'), artifact_root=root, collect=original_collect))
                original = read_snapshot(queue, original_id)
                if case == 'corrupt_blob':
                    digest = sha256(product_detail(SKU)).hexdigest()
                    (Path(root) / 'artifacts' / digest).write_bytes(b'changed')
                saved['prior_capture_ids'] = [original_id if case != 'missing_job' else 'capture-absent']
                plan = enqueue_profile(queue, current, settings)
                fetched = []

                def collect(_scope, url, _profile, _kinds):
                    fetched.append(url)
                    return {'html': product_detail(url.rsplit('/', 1)[-1]) if url != URL else b'<p>Current</p>'}

                def browser_check(_action, _snapshot):
                    return {key: {'complete': True, 'actual': True, 'evidence': ['live-fixture']}
                            for key in ('C1', 'C2', 'C3')}

                while job := queue.claim('fixture'):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=collect, interact=browser_check))
                snapshot = read_snapshot(queue, plan['capture_id'])
                items = {item['url']: item for item in snapshot['artifacts']}
                self.assertEqual(items[URL]['run_id'], current['run_id'])
                self.assertIn(URL, fetched)
                self.assertIn(saved['urls']['lamp-2'], fetched)
                report_job = json.loads(queue.get_job(plan['report_job_id'])['artifact'])
                report = json.loads((Path(root) / report_job['path']).read_text())
                self.assertEqual(report['capture']['job_id'], plan['capture_id'])
                if case == 'valid':
                    self.assertNotIn(detail, fetched)
                    self.assertIn(items[detail], original['artifacts'])
                    self.assertEqual(report['capture']['reused_artifacts'][0]['run_id'], previous['run_id'])
                else:
                    self.assertIn(detail, fetched)
                    self.assertEqual(items[detail]['run_id'], current['run_id'])
                    self.assertNotIn('reused_artifacts', report['capture'])

    def test_real_browser_reuses_saved_details_and_detects_lost_query_or_wrong_brand(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest('Playwright is not installed')
        with sync_playwright() as runtime:
            try:
                browser = runtime.chromium.launch(timeout=8000)
            except Error as error:
                if "Executable doesn't exist" in str(error) or 'error while loading shared libraries' in str(error):
                    self.skipTest('Playwright Chromium or its runtime libraries are unavailable')
                raise
            browser.close()
        with ThreadingHTTPServer(('127.0.0.1', 0), Site) as site, TemporaryDirectory() as root:
            listener = Thread(target=site.serve_forever, daemon=True)
            listener.start()
            try:
                url = f'http://127.0.0.1:{site.server_port}/'
                for loses_query, conflicting_brand in ((False, False), (True, False), (False, True)):
                    with self.subTest(loses_query=loses_query, conflicting_brand=conflicting_brand), Coordinator() as queue:
                        site.loses_query = loses_query
                        site.conflicting_brand = conflicting_brand
                        settings = profile()
                        saved = saved_settings(url)
                        previous = {**scope(url), 'run_id': 'previous-browser-search'}
                        original_id = enqueue_capture(queue, previous, [
                            {'url': detail, 'kinds': ['html']} for detail in saved['urls'].values()
                        ])
                        self.assertTrue(handle_job(
                            queue, queue.claim('fixture'), artifact_root=root,
                            collect=lambda _scope, detail, _profile, _kinds: {'html': product_detail(detail.rsplit('/', 1)[-1])},
                        ))
                        saved['prior_capture_ids'] = [original_id]
                        settings['scenarios'][SCENARIO]['interaction']['expected']['saved_product_details'] = saved
                        plan = enqueue_profile(queue, scope(url), settings)
                        with patch.dict('os.environ', {'CODEX_WEB_AUDIT_ARTIFACTS': root}):
                            while job := queue.claim('fixture'):
                                self.assertTrue(handle(queue, job))
                        snapshot = read_snapshot(queue, plan['capture_id'])
                        self.assertEqual({row['run_id'] for row in snapshot['artifacts']
                                          if row['url'] in saved['urls'].values()}, {previous['run_id']})
                        report = catalogue_results(queue, plan['jobs'])[SCENARIO]['result']['criteria']
                        self.assertEqual({row['criterion_id']: row['verdict'] for row in report}, {
                            'C1': 'NESPLNĚNO' if conflicting_brand else 'SPLNĚNO', 'C2': 'SPLNĚNO',
                            'C3': 'NESPLNĚNO' if loses_query or conflicting_brand else 'SPLNĚNO',
                        })
                        for row, sku in ((report[0], 'lamp-1'), (report[2], 'lamp-2')):
                            self.assertIn('artifact://sha256/' + sha256(product_detail(sku)).hexdigest(), row['evidence'])
            finally:
                site.shutdown()
                listener.join(timeout=3)
