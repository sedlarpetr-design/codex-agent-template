"""Registration review, isolated test submission and account activation."""

from http.client import HTTPException
import json
import re
from secrets import token_urlsafe
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .capture import put_blob, scoped_url
from .journeys import criterion_journey
from .transport import browser_collect, http_collect


SUBMISSION = 'SHOP-REG-04'
ACCOUNT = 'SHOP-REG-05'
MAILBOX = 'SHOP-REG-06'
ACTIVATION = 'SHOP-REG-07'
ACTIVATION_PREREQUISITES = (ACCOUNT, MAILBOX)
ACTIVATION_ATTEMPT = 'registration_activation'
FOLLOWUPS = {ACCOUNT, MAILBOX}
ACTIONS = {'SHOP-REG-01': 'registration_preview', 'SHOP-REG-03': 'registration_submission',
           SUBMISSION: 'registration_submission'}
SCENARIOS = {*ACTIONS, *FOLLOWUPS, ACTIVATION, 'SHOP-REG-02'}
ACCOUNT_STATES = ('pending_verification', 'active')


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _correlation(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}', value))


def _loopback_origin(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in {'http', 'https'} or parsed.hostname not in {'127.0.0.1', '::1'}
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('Registration fixture requires a loopback URL without credentials or query')
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def validate_descriptor(descriptor):
    settings = descriptor.get('expected')
    if not isinstance(settings, dict):
        raise ValueError('Registration interaction requires explicit settings')
    if descriptor['action'] == ACTIONS['SHOP-REG-01']:
        steps = settings.get('checkpoints')
        if not isinstance(steps, list) or not 1 <= len(steps) <= 30 or any(
            not isinstance(step, dict) or not _text(step.get('selector'))
            or step.get('criterion') not in {'C1', 'C2', 'C3'}
            or step.get('action') not in {None, 'navigate', 'reload', 'back'}
            or step.get('key') not in {None, 'Tab', 'Shift+Tab'}
            or 'measurement' in step
            for step in steps
        ):
            raise ValueError('Registration without submission accepts navigation, focus and visibility checks only')
        return
    context = descriptor.get('profile_context') or {}
    correlation = context.get('correlation_id') if isinstance(context, dict) else None
    if (not isinstance(context, dict) or descriptor.get('environment') != 'test'
            or not _text(descriptor.get('site_id')) or not _text(descriptor.get('run_id')) or context.get('authorized_test_registration') is not True
            or context.get('isolated_mailbox') is not True or not _correlation(correlation)):
        raise ValueError('Registration submission requires environment test, explicit authorization and isolated mail')
    fields = (
        'email_selector', 'email_field', 'password_selector', 'submit_selector', 'confirmation_selector',
        'confirmation_text', 'post_url',
    )
    submission_only = descriptor.get('submission_only') is True
    urls = ('post_url',) if submission_only else ('post_url', 'receipt_url')
    if not all(_text(settings.get(key)) for key in (*fields, *urls)):
        raise ValueError('Missing isolated registration form or receipt settings')
    if not submission_only and settings.get('account_state') not in ACCOUNT_STATES:
        raise ValueError('Unknown expected registration account state')
    if (not _text(descriptor.get('url'))
            or len({_loopback_origin(url) for url in (descriptor['url'], *(settings[key] for key in urls))}) != 1):
        raise ValueError('Registration, submission and receipt must share the same loopback origin')


def validate_profile(identity, settings):
    if not isinstance(settings, dict):
        raise ValueError('Missing registration project settings')
    if (settings.get('observations') or settings.get('measurements') or not isinstance(settings.get('applicable'), dict)
            or any(rule != {'operator': 'eq', 'expected': True} or rule['expected'] is not True
                   for rule in settings['applicable'].values())):
        raise ValueError('Registration requires deterministic criteria and original evidence')
    passive = identity == 'SHOP-REG-02'
    if passive:
        if settings.get('interaction') or settings.get('interaction_id') or not settings.get('evidence_bindings'):
            raise ValueError('Registration security requires pinned project evidence and has no interaction')
        return
    if settings.get('evidence_bindings'):
        raise ValueError('Registration journey criteria require browser or isolated receiver evidence')
    if identity in FOLLOWUPS or identity == ACTIVATION:
        if settings.get('interaction') is not None or settings.get('interaction_id') is not None:
            raise ValueError('Registration receipt and activation scenarios use scoped test endpoints')
        return
    if settings.get('preflight_not_applicable') is True:
        return
    action, interaction = settings.get('interaction'), settings.get('interaction_id')
    if action is None and _text(interaction):
        return
    if (not isinstance(action, dict) or action.get('action') != ACTIONS[identity] or interaction):
        raise ValueError(f'{identity} requires its own registration interaction')


def receipt_options(identity, settings, scope):
    fields = {'receipt_url', 'correlation_id'}
    if identity == ACCOUNT:
        fields.add('account_state')
    if (scope.get('environment') != 'test' or not isinstance(settings, dict) or set(settings) != fields
            or not _correlation(settings['correlation_id']) or not _text(settings['receipt_url'])
            or (identity == ACCOUNT and settings['account_state'] not in ACCOUNT_STATES)):
        raise ValueError(f'{identity} requires scoped test receipt settings')
    _loopback_origin(settings['receipt_url'])
    scoped_url(settings['receipt_url'], scope)
    return settings


def activation_options(settings, scope):
    if (scope.get('environment') != 'test' or not isinstance(settings, dict)
            or set(settings) != {'activation_url', 'authorized_test_activation'}
            or settings['authorized_test_activation'] is not True or not _text(settings['activation_url'])):
        raise ValueError('Account activation requires an explicitly authorized test endpoint')
    url = settings['activation_url']
    if '?' in url or '#' in url:
        raise ValueError('Account activation endpoint must be configured without the token')
    _loopback_origin(url)
    scoped_url(url, scope)


def validate_selection(selections):
    def correlation(identity):
        context = selections.get(identity, {}).get('profile_context')
        return context.get('correlation_id') if isinstance(context, dict) else None

    subject = correlation(SUBMISSION)
    if subject and subject == correlation('SHOP-REG-03'):
        raise ValueError('Choose one registration submission scenario for this correlation ID')
    for identity in FOLLOWUPS & selections.keys():
        settings = selections[identity].get('registration_receipt')
        if not subject or not isinstance(settings, dict) or settings.get('correlation_id') != subject:
            raise ValueError(f'{identity} requires {SUBMISSION} with the same correlation ID')
    if ACTIVATION in selections:
        if not set(ACTIVATION_PREREQUISITES) <= selections.keys():
            raise ValueError(f'{ACTIVATION} requires {ACCOUNT} and {MAILBOX} in the same run')
        if selections[ACCOUNT]['registration_receipt'].get('account_state') != 'pending_verification':
            raise ValueError('Account activation requires an account awaiting verification')


def _receipt_details(settings, scope):
    correlation = settings['correlation_id']
    url = settings['receipt_url'] + '?' + urlencode({'correlation_id': correlation})
    try:
        response = http_collect(scope, url, {'file'}, timeout=4, max_bytes=16_384, follow_redirects=False)
        details = json.loads(response['file']) if 'file' in response else None
    except (OSError, HTTPException, ValueError):
        return {}
    if not isinstance(details, dict) or details.get('correlation_id') != correlation:
        return {}
    return details


def receipt_observations(identity, settings, scope, root):
    receipt_options(identity, settings, scope)
    details = _receipt_details(settings, scope)
    correlation = settings['correlation_id']

    count_field = 'account_count' if identity == ACCOUNT else 'verification_count'
    count = details.get(count_field)
    if type(count) is not int or count < 0:
        return {}
    evidence = {'correlation_id': correlation, count_field: count}
    if identity == ACCOUNT:
        state = details.get('account_state')
        if count == 1 and not _text(state):
            return {}
        matches = state == settings['account_state']
        evidence['account_state_matches'] = matches
    else:
        isolated, recipient = details.get('isolated_mailbox'), details.get('recipient')
        if type(isolated) is not bool or (count == 1 and not _text(recipient)):
            return {}
        recipient_matches = recipient == f'{correlation}@registration.invalid'
        matches = isolated and recipient_matches
        evidence.update(isolated_mailbox=isolated, recipient_matches=recipient_matches)
    ref = put_blob(root, json.dumps(evidence).encode())
    return {'C1': {'complete': True, 'actual': count == 1 and matches, 'evidence': [f'artifact://sha256/{ref}']}}


def reserve_submission(queue, job, item_id='registration_submission'):
    """Commit the right to attempt a test write once."""
    with queue._transaction():
        now = time.time()
        if not queue._active_item_owner(job['id'], job['token'], now):
            return False
        return bool(queue.db.execute(
            """INSERT INTO task_item(job_id,item_id,payload,updated_at) VALUES (?,?,'{}',?)
               ON CONFLICT(job_id,item_id) DO NOTHING""", (job['id'], item_id, now),
        ).rowcount)


def _account_subject(details):
    count = details.get('account_count')
    if type(count) is not int or count < 0:
        return None
    if count != 1:
        return '', ''
    account_id, state = details.get('account_id'), details.get('account_state')
    if not _text(account_id) or not _text(state):
        return None
    return account_id, state


def _activate_mailbox_link(settings, details, correlation, scope, reserve):
    count = details.get('verification_count')
    isolated = details.get('isolated_mailbox')
    recipient = details.get('recipient')
    if type(count) is not int or count < 0 or type(isolated) is not bool or not _text(recipient):
        return None, False
    if count != 1 or not isolated or recipient != f'{correlation}@registration.invalid':
        return False, False
    link = details.get('activation_url')
    if not _text(link):
        return None, False
    endpoint = settings['activation_url'] + '?token='
    if not link.startswith(endpoint) or not re.fullmatch(r'[A-Za-z0-9_-]{16,512}', link[len(endpoint):]):
        return False, False
    if not reserve():
        return None, False
    try:
        response = http_collect(scope, link, {'http'}, timeout=4, max_bytes=1024, follow_redirects=False)
        status = json.loads(response['http'])['status']
    except (OSError, HTTPException, ValueError, KeyError):
        return None, True
    return 200 <= status < 300 or status in (302, 303), True


def activation_observations(settings, account, mailbox, scope, root, reserve):
    activation_options(settings, scope)
    receipt_options(ACCOUNT, account, scope)
    receipt_options(MAILBOX, mailbox, scope)
    correlation = account['correlation_id']
    if mailbox['correlation_id'] != correlation or account['account_state'] != 'pending_verification':
        raise ValueError('Account activation requires the matching account and mailbox')
    before = _account_subject(_receipt_details(account, scope))
    if before is None:
        return {}
    checks = {'C1': before[1] == 'pending_verification'}
    if checks['C1']:
        checks['C2'], attempted = _activate_mailbox_link(
            settings, _receipt_details(mailbox, scope), correlation, scope, reserve,
        )
        if attempted:
            after = _account_subject(_receipt_details(account, scope))
            if after is not None:
                checks['C3'] = after == (before[0], 'active')
    evidence = {'correlation_id': correlation, 'checks': checks}
    ref = put_blob(root, json.dumps(evidence).encode())
    return {key: {'complete': True, 'actual': passed, 'evidence': [f'artifact://sha256/{ref}']}
            for key, passed in checks.items() if passed is not None}


def registration_preview(descriptor, scope, root):
    validate_descriptor(descriptor)
    return criterion_journey(descriptor, scope, root)


def registration_submission(descriptor, scope, root):
    if (scope.get('environment') != 'test' or not descriptor.get('site_id')
            or any(descriptor.get(key) != scope.get(key) for key in ('site_id', 'run_id'))):
        raise ValueError('Registration submission requires the current isolated test run')
    validate_descriptor(descriptor)
    settings = descriptor['expected']
    correlation = descriptor['profile_context']['correlation_id']
    address = f'{correlation}@registration.invalid'
    form_url = scoped_url(descriptor['url'], scope)
    post_url = scoped_url(settings['post_url'], scope)
    submission_only = descriptor.get('submission_only') is True
    receipt_url = None if submission_only else scoped_url(settings['receipt_url'], scope)

    def isolated_recipient(request):
        kind = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if kind != 'application/x-www-form-urlencoded':
            return False
        values = parse_qs(request.post_data or '', keep_blank_values=True, max_num_fields=100)
        return values.get(settings['email_field']) == [address]

    def observe(page, context):
        from playwright.sync_api import TimeoutError

        submit = page.locator(settings['submit_selector'])
        target = submit.evaluate("""el => el.form && ({
            method: (el.getAttribute('formmethod') || el.form.method).toLowerCase(),
            url: el.hasAttribute('formaction') ? el.formAction : el.form.action,
        })""")
        if target != {'method': 'post', 'url': post_url}:
            return {}
        page.locator(settings['email_selector']).fill(address)
        page.locator(settings['password_selector']).fill(token_urlsafe(24) + 'aA1!')
        with page.expect_response(lambda response: response.url == post_url and response.request.method == 'POST') as submission:
            submit.click()
        confirmation = page.locator(settings['confirmation_selector'])
        try:
            confirmation.first.wait_for(state='visible', timeout=2500)
            ui_matches = confirmation.first.inner_text(timeout=2500).strip() == settings['confirmation_text']
        except TimeoutError:
            ui_matches = False
        if submission_only:
            status = submission.value.status
            return {'receipt': json.dumps({
                'correlation_id': correlation, 'confirmation_matches': ui_matches, 'post_status': status,
            }).encode()}
        receipt = context.request.get(receipt_url, params={'correlation_id': correlation},
                                      timeout=2500, max_redirects=0)
        try:
            details = receipt.json() if receipt.ok else {}
        except (ValueError, TypeError):
            details = {}
        details = details if isinstance(details, dict) and details.get('correlation_id') == correlation else {}
        count, delivery = details.get('account_count'), details.get('verification_count')
        state = details.get('account_state')
        isolated = details.get('isolated_mailbox')
        return {'receipt': json.dumps({
            'correlation_id': correlation, 'confirmation_matches': ui_matches,
            'account_count': count if type(count) is int and count >= 0 else None,
            'account_state': state if state in ('pending_verification', 'active', 'rejected') else None,
            'verification_count': delivery if type(delivery) is int and delivery >= 0 else None,
            'isolated_mailbox': isolated if type(isolated) is bool else None,
        }).encode()}

    browser_settings = scope.get('browser_profiles', {}).get(descriptor['profile'], {})
    response = browser_collect(scope, form_url, (), timeout=25, observe=observe, local_post_url=post_url,
                               local_post_guard=isolated_recipient, engine=browser_settings.get('engine', 'chromium'),
                               viewport=browser_settings.get('viewport'))
    if 'receipt' not in response:
        return {}
    evidence = [f'artifact://sha256/{put_blob(root, response["receipt"])}']
    receipt = json.loads(response['receipt'])
    if submission_only:
        status = receipt['post_status']
        return {
            'C1': {'complete': True, 'actual': receipt['confirmation_matches'], 'evidence': evidence},
            'C2': {'complete': True, 'actual': 200 <= status < 300 or status in (302, 303), 'evidence': evidence},
        }
    count, delivery = receipt['account_count'], receipt['verification_count']
    matches = (
        (True, receipt['confirmation_matches']),
        (count is not None and (count != 1 or receipt['account_state'] is not None),
         count == 1 and receipt['account_state'] == settings['account_state']),
        (delivery is not None and receipt['isolated_mailbox'] is not None,
         receipt['isolated_mailbox'] is True and delivery == 1),
    )
    return {f'C{index}': {'complete': complete, 'actual': actual, 'evidence': evidence}
            for index, (complete, actual) in enumerate(matches, start=1)}
