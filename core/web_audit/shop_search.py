"""Read-only e-shop search, category filtering and pagination."""

import json
from urllib.parse import urljoin

from .capture import put_blob, scoped_url
from .transport import browser_collect


SCENARIO = 'SHOP-SEARCH-01'
ACTION = 'shop_search'
PREDECESSOR = 'UX-WIKI-01'
CRITERIA = {key: {'operator': 'eq', 'expected': True} for key in ('C1', 'C2', 'C3')}
_FIELDS = (
    'sku', 'brand', 'category', 'search_category', 'query', 'brand_control', 'brand_active',
    'category_control', 'category_active', 'query_input', 'search_button', 'next_page', 'page_marker',
    'first_page', 'second_page', 'cards',
)


def validate_expected(settings):
    if not isinstance(settings, dict) or any(not isinstance(settings.get(key), str) or not settings[key].strip()
                                             for key in _FIELDS):
        raise ValueError('Shop search requires expected SKU, taxonomy, query, controls and page markers')
    if settings['first_page'] == settings['second_page'] or type(settings.get('search_with_brand', False)) is not bool:
        raise ValueError('Shop search needs distinct page markers and an explicit brand switch')
    fields = settings.get('card_fields', {})
    if not isinstance(fields, dict) or set(fields) - {'sku', 'brand', 'category'} or any(
        not isinstance(rule, dict) or not rule or set(rule) - {'selector', 'attribute'}
        or any(not isinstance(value, str) or not value.strip() for value in rule.values())
        for rule in fields.values()
    ):
        raise ValueError('Invalid shop search card field bindings')
    if 'results_ready' in settings and (not isinstance(settings['results_ready'], str)
                                       or not settings['results_ready'].strip()):
        raise ValueError('Shop search readiness requires a selector')
    if 'saved_product_details' in settings:
        saved = settings['saved_product_details']
        if (not isinstance(saved, dict) or set(saved) - {'urls', 'fields', 'kind', 'prior_capture_ids', 'max_age_hours'}
                or saved.get('kind', 'html') not in {'html', 'rendered_dom'}):
            raise ValueError('Invalid saved product details')
        ids = saved.get('prior_capture_ids', [])
        if not isinstance(ids, list) or any(not isinstance(ref, str) or not ref.strip() for ref in ids):
            raise ValueError('Saved product prior_capture_ids must be a list of capture job IDs')
        hours = saved.get('max_age_hours', 24)
        if type(hours) is not int or hours < 1:
            raise ValueError('Saved product max_age_hours must be a positive integer')
        urls, fields = saved.get('urls'), saved.get('fields')
        if (not isinstance(urls, dict) or not urls or any(
            not isinstance(sku, str) or not sku or not isinstance(url, str) or not url for sku, url in urls.items()
        )):
            raise ValueError('Map each saved product SKU to its detail URL')
        if (not isinstance(fields, dict) or set(fields) != {'sku', 'brand', 'category'} or any(
            not isinstance(rule, dict) or set(rule) - {'selector', 'attribute'} or 'selector' not in rule
            or any(not isinstance(value, str) or not value.strip() for value in rule.values())
            for rule in fields.values()
        )):
            raise ValueError('Saved product details require SKU, brand and category selectors')


def validate_selection(selections):
    if SCENARIO not in selections:
        return
    settings = selections[SCENARIO]
    if not isinstance(settings, dict) or type(settings.get('requires_product_search', False)) is not bool:
        raise ValueError('Invalid shop search profile')
    action = settings.get('interaction')
    if not isinstance(action, dict) or action.get('action') != ACTION:
        raise ValueError('Shop search requires its own interaction')
    expected = action.get('expected')
    validate_expected(expected)
    if settings.get('requires_product_search'):
        prior = selections.get(PREDECESSOR) or {}
        assertion = (prior.get('applicable') or {}).get('C2')
        if assertion != {'operator': 'eq', 'expected': expected['sku']}:
            raise ValueError('Shop search predecessor C2 must verify the same SKU')


def validate_scenario(settings):
    criteria = settings.get('applicable', CRITERIA)
    if (criteria != CRITERIA or any(criteria[key]['expected'] is not True for key in CRITERIA)
            or any(settings.get(key) for key in ('observations', 'measurements', 'evidence_bindings'))):
        raise ValueError('Shop search uses fixed deterministic criteria and browser evidence')


def _landmark(page, selector, expected):
    from playwright.sync_api import TimeoutError, expect

    try:
        expect(page.locator(selector)).to_have_text(expected, timeout=3000)
        return True
    except (AssertionError, TimeoutError):
        return False


def _active(page, selector):
    from playwright.sync_api import TimeoutError

    try:
        page.locator(selector).first.wait_for(state='visible', timeout=3000)
        return True
    except TimeoutError:
        return False


def _cards(page, settings):
    if settings.get('results_ready'):
        page.locator(settings['results_ready']).wait_for(state='visible', timeout=3000)
    custom = settings.get('card_fields', {})
    fields = {key: custom.get(key, {'attribute': f'data-{key}'}) for key in ('sku', 'brand', 'category')}
    return page.locator(settings['cards']).evaluate_all("""(cards, rules) => cards.map(card =>
        Object.fromEntries(Object.entries(rules).map(([field, rule]) => {
            const element = rule.selector ? card.querySelector(rule.selector) : card;
            const value = rule.attribute ? element?.getAttribute(rule.attribute) : element?.textContent;
            return [field, value?.trim() || null];
        }))
    )""", fields)


def _matches(cards, category, brand=None):
    if any(not card['sku'] or not card['category'] or brand is not None and not card['brand'] for card in cards):
        return None
    return bool(cards) and all(card['category'] == category and (brand is None or card['brand'] == brand)
                               for card in cards)


def _click_control(page, selector, scope):
    """Use visible controls and keep direct navigation within the audit scope."""
    control = page.locator(selector)
    href = control.get_attribute('href', timeout=3000)
    if href is not None:
        scoped_url(urljoin(page.url, href), scope)
    control.click(timeout=3000)


def saved_product_requests(settings, scope, profile):
    saved = settings.get('saved_product_details', {})
    return [{'url': scoped_url(url, scope), 'kinds': [saved.get('kind', 'html')], 'profile': profile}
            for url in dict.fromkeys(saved.get('urls', {}).values())]


def _read_saved_product(root, manifest, saved, profile, sku):
    from .workflow import snapshot_observations

    if not manifest or sku not in saved.get('urls', {}):
        return {}, []
    kind = saved.get('kind', 'html')
    bindings = {
        key: {'url': saved['urls'][sku], 'profile': profile, **rule,
              'measurement': f'{kind}.selector_attribute' if 'attribute' in rule else f'{kind}.selector_text'}
        for key, rule in saved['fields'].items()
    }
    rows = snapshot_observations(root, manifest, bindings)
    observed_sku = rows.get('sku', {}).get('actual')
    if not isinstance(observed_sku, str) or observed_sku.strip() != sku:
        return {}, []
    fields, evidence = {}, list(rows['sku']['evidence'])
    for key in ('brand', 'category'):
        row = rows.get(key, {})
        actual = row.get('actual')
        if isinstance(actual, str) and actual.strip():
            fields[key] = actual.strip()
            evidence.extend(row['evidence'])
    return fields, list(dict.fromkeys(evidence))


def shop_search_journey(descriptor, scope, root, *, manifest=None):
    settings = descriptor['expected']
    validate_expected(settings)
    profile = descriptor['profile']
    browser = scope.get('browser_profiles', {}).get(profile, {})
    url = scoped_url(descriptor['url'], scope)
    saved = settings.get('saved_product_details', {})
    known_details = {}

    def fill_missing_product_fields(products):
        used = []
        for product in products:
            sku = product['sku']
            if not sku or (product['brand'] and product['category']):
                continue
            if sku not in known_details:
                known_details[sku] = _read_saved_product(root, manifest, saved, profile, sku)
            fields, refs = known_details[sku]
            missing = {key: value for key, value in fields.items() if not product[key]}
            if missing:
                product.update(missing)
                product['saved_fields'] = sorted(missing)
                used.extend(refs)
        return list(dict.fromkeys(used))

    def brand_and_category(page, _context):
        _click_control(page, settings['brand_control'], scope)
        _click_control(page, settings['category_control'], scope)
        category_active = _active(page, settings['category_active'])
        brand_active = _active(page, settings['brand_active'])
        products = _cards(page, settings)
        saved_refs = fill_missing_product_fields(products)
        matches = _matches(products, settings['category'], settings['brand'])
        actual = False if not (brand_active and category_active) else (
            matches and any(product['sku'] == settings['sku'] for product in products) if matches is not None else None
        )
        return {'result': json.dumps({'sku': settings['sku'], 'brand_active': brand_active,
                                      'category_active': category_active, 'products': products,
                                      'C1': actual, 'saved_evidence': saved_refs}, ensure_ascii=False).encode(), 'screenshot': page.screenshot()}

    def search_and_next(page, _context):
        query = page.locator(settings['query_input'])
        query.fill(settings['query'], timeout=3000)
        _click_control(page, settings['search_button'], scope)
        use_brand = settings.get('search_with_brand', False)
        if use_brand:
            _click_control(page, settings['brand_control'], scope)
        first = _landmark(page, settings['page_marker'], settings['first_page'])
        initial_query = query.input_value(timeout=3000)
        initial_brand = _active(page, settings['brand_active']) if use_brand else None
        initial = _cards(page, settings)
        before = page.screenshot()
        has_next = _active(page, settings['next_page'])
        second = False
        later, final_query, final_brand = [], None, None
        if has_next:
            _click_control(page, settings['next_page'], scope)
            second = _landmark(page, settings['page_marker'], settings['second_page'])
            if second:
                final_query = query.input_value(timeout=3000) if query.count() == 1 else None
                final_brand = _active(page, settings['brand_active']) if use_brand else None
                later = _cards(page, settings)
        initial_ids = {row['sku'] for row in initial}
        later_ids = {row['sku'] for row in later}
        valid_start = first and initial_query == settings['query'] and (not use_brand or initial_brand)
        page_changed = (None if not valid_start or None in initial_ids | later_ids else
                        bool(second and initial_ids and later_ids - initial_ids))
        saved_refs = []
        if page_changed:
            saved_refs = fill_missing_product_fields(later)
            matches = _matches(later, settings['search_category'], settings['brand'] if use_brand else None)
            kept = final_query == settings['query'] and (not use_brand or final_brand is True)
            faithful = matches if kept else False
        else:
            faithful = None
        return {'result': json.dumps({
            'first_page': first, 'second_page': second, 'initial_query': initial_query,
            'final_query': final_query, 'initial_brand': initial_brand, 'final_brand': final_brand,
            'initial_products': initial, 'final_products': later, 'C2': page_changed, 'C3': faithful,
            'saved_evidence': saved_refs,
        }, ensure_ascii=False).encode(), 'before': before, 'after': page.screenshot()}

    observations = {}
    for collect, keys in ((brand_and_category, ('C1',)), (search_and_next, ('C2', 'C3'))):
        captured = browser_collect(scope, url, (), timeout=30, observe=collect,
                                   engine=browser.get('engine', 'chromium'), viewport=browser.get('viewport'))
        if 'result' not in captured:
            continue
        data = json.loads(captured['result'])
        links = [f'artifact://sha256/{put_blob(root, raw)}' for raw in captured.values()]
        for key in keys:
            actual = data[key]
            evidence = links if key == 'C2' else list(dict.fromkeys(links + data['saved_evidence']))
            observations[key] = {'complete': type(actual) is bool, 'actual': actual, 'evidence': evidence}
    return observations
