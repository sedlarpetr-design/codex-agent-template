"""Deterministic e-shop currency checks over pinned project observations."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .capture import read_blob
from .catalogue_evidence import _decimal


SCENARIOS = {'SHOP-CURRENCY-01', 'SHOP-FX-01', 'SHOP-FX-02'}
CRITERIA = {key: {'operator': 'eq', 'expected': True} for key in ('C1', 'C2', 'C3')}
_SOURCE_FIELDS = ('provider', 'list_id', 'quote_type', 'source_ref', 'visibility', 'base_currency', 'currency', 'direction', 'unit')
_ROUNDING = {'half_up': ROUND_HALF_UP, 'half_even': ROUND_HALF_EVEN}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Expected a non-empty identifier')
    return value


def _currency(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Z]{3}', value):
        raise ValueError('Expected a three-letter currency code')
    return value


def _money(value):
    number = _decimal(value)
    if len(number.as_tuple().digits) > 24 or (number and abs(number.adjusted()) > 18):
        raise ValueError('Amount outside supported decimal precision')
    return number


def _positive(value):
    number = _money(value)
    if number <= 0:
        raise ValueError('Expected a positive value')
    return number


def _timestamp(value):
    moment = datetime.fromisoformat(value.replace('Z', '+00:00') if isinstance(value, str) else value)
    if moment.utcoffset() is None:
        raise ValueError('Expected an explicit time zone offset')
    return moment.astimezone(timezone.utc)


def _boolean(value):
    if type(value) is not bool:
        raise ValueError('Expected a boolean observation')
    return value


def _source(raw):
    source = {key: _text(raw[key]) for key in _SOURCE_FIELDS if key != 'unit'}
    for key in ('base_currency', 'currency'):
        _currency(source[key])
    if source['direction'] not in {'target_per_base', 'base_per_target'}:
        raise ValueError('Unsupported rate direction')
    if source['visibility'] == 'public':
        link = urlsplit(source['source_ref'])
        if link.scheme != 'https' or not link.hostname or link.username or link.password or link.query or link.fragment:
            raise ValueError('Public rate source must be a plain HTTPS URL')
    elif source['visibility'] != 'internal':
        raise ValueError('Specify public or internal rate source')
    source['unit'] = _positive(raw['unit'])
    return source


def validate_settings(identity, settings):
    if settings.get('applicable', CRITERIA) != CRITERIA or any(settings.get(key) for key in (
        'observations', 'measurements', 'evidence_bindings', 'interaction', 'interaction_id',
    )):
        raise ValueError(f'{identity} uses fixed criteria and pinned pricing evidence')
    pricing = settings.get('pricing')
    if not isinstance(pricing, dict) or set(pricing) - {'evidence_sha256', 'cases'}:
        raise ValueError(f'{identity} requires pricing settings')
    digest = pricing.get('evidence_sha256')
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)):
        raise ValueError('Expected a pricing evidence SHA-256')
    cases = pricing.get('cases')
    if not isinstance(cases, dict) or not cases:
        raise ValueError('Specify at least one named pricing case')
    for case_id, case in cases.items():
        _text(case_id)
        if not isinstance(case, dict):
            raise ValueError('Each pricing case must be an object')
        try:
            _text(case['sku'])
            _text(case['market'])
            _currency(case['currency'])
            if identity == 'SHOP-CURRENCY-01':
                _currency(case['payment_currency'])
                _positive(case['quantity'])
                stages = case['stages']
                if (not isinstance(stages, list) or not {'product', 'cart', 'checkout'} <= set(stages)
                        or len(stages) != len(set(stages)) or any(not _text(stage) for stage in stages)):
                    raise ValueError('Specify unique stages including product, cart and checkout')
            elif identity == 'SHOP-FX-01':
                if case['mode'] == 'fixed':
                    _text(case['price_list'])
                    _money(case['fixed_amount'])
                elif case['mode'] == 'converted':
                    source = _source(case['source'])
                    if source['currency'] != case['currency'] or source['base_currency'] == source['currency']:
                        raise ValueError('Rate pair does not match the pricing case')
                    if (type(case['decimal_places']) is not int or not 0 <= case['decimal_places'] <= 6
                            or case['rounding'] not in _ROUNDING or case['round_at'] not in {'unit', 'line'}):
                        raise ValueError('Invalid rounding policy')
                    if _money(case.get('markup_percent', '0')) <= -100:
                        raise ValueError('Invalid markup')
                    _positive(case['quantity'])
                else:
                    raise ValueError('Specify fixed or converted pricing')
                _boolean(case.get('require_disclosure', False))
            else:
                _text(case['provider'])
                _text(case['list_id'])
                schedule = case['schedule']
                ZoneInfo(schedule['timezone'])
                clock = time.fromisoformat(schedule['import_by'])
                days = schedule['weekdays']
                if (clock.tzinfo is not None or not isinstance(days, list) or not days
                        or any(type(day) is not int or not 0 <= day <= 6 for day in days)
                        or len(days) != len(set(days))):
                    raise ValueError('Specify local import time and weekdays 0–6')
                holidays = schedule.get('holidays', [])
                if not isinstance(holidays, list):
                    raise ValueError('Holidays must be a list of ISO dates')
                for holiday in holidays:
                    date.fromisoformat(holiday)
                if type(schedule['max_age_hours']) is not int or schedule['max_age_hours'] <= 0:
                    raise ValueError('Expected a positive max_age_hours')
                if (case['cart_policy'] not in {'lock', 'reprice'}
                        or case['stale_policy'] not in {'hold_last', 'suspend_converted_price'}):
                    raise ValueError('Invalid cart or stale-rate policy')
        except (KeyError, TypeError, DecimalException) as error:
            raise ValueError(f'Incomplete pricing case for {identity}') from error
    return pricing


def _step_identity(case, steps):
    expected = (case['sku'], case['market'], _positive(case['quantity']), case['currency'])
    return all((step['sku'], step['market'], _positive(step['quantity']), step['currency']) == expected
               for step in (steps[stage] for stage in case['stages']))


def _step_totals(case, steps):
    for stage in case['stages']:
        step = steps[stage]
        components = step['components']
        if not isinstance(components, list) or not components:
            raise ValueError('Missing signed price components')
        with localcontext() as context:
            context.prec = 70
            if (any(item['currency'] != step['currency'] for item in components)
                    or sum(_money(item['amount']) for item in components) != _money(step['total'])):
                return False
    return True


def _checkout_currency(case, steps):
    checkout = steps['checkout']
    return _boolean(checkout['payment_currency_disclosed']) and (
        checkout['payment_currency'] == case['payment_currency']
    )


def _rate_provenance(case, evidence):
    record = evidence['record']
    if record['mode'] != case['mode']:
        return False
    if case['mode'] == 'fixed':
        return _text(record['price_list']) == case['price_list'] and bool(_text(record['price_list_version']))
    expected = _source(case['source'])
    reference, applied = evidence['reference'], record['applied']
    return (_source(reference) == _source(applied) == expected
            and _text(reference['rate_id']) == _text(applied['rate_id'])
            and _positive(reference['rate']) == _positive(applied['rate'])
            and _timestamp(reference['published_at']) <= _timestamp(applied['effective_at'])
            <= _timestamp(record['observed_at']))


def _recalculate(case, evidence):
    record = evidence['record']
    if record['mode'] != case['mode'] or record['currency'] != case['currency']:
        return False
    actual = _money(record['observed_amount'])
    if case['mode'] == 'fixed':
        expected = _money(case['fixed_amount'])
        return actual == expected, {'actual': str(actual), 'expected': str(expected)}
    if not _rate_provenance(case, evidence):
        raise ValueError('No matching rate for recalculation')
    quantity = _positive(case['quantity'])
    if _positive(record['quantity']) != quantity:
        return False
    source = _source(case['source'])
    base, rate = _money(record['base_unit_amount']), _positive(evidence['reference']['rate'])
    quantum = Decimal(1).scaleb(-case['decimal_places'])
    rounding = _ROUNDING[case['rounding']]
    with localcontext() as context:
        context.prec = 70
        amount = base * rate / source['unit'] if source['direction'] == 'target_per_base' else base * source['unit'] / rate
        amount *= 1 + _money(case.get('markup_percent', '0')) / 100
        if case['round_at'] == 'unit':
            amount = amount.quantize(quantum, rounding=rounding)
        expected = (amount * quantity).quantize(quantum, rounding=rounding)
        return actual == expected, {'actual': str(actual), 'expected': str(expected)}


def _disclosure(case, evidence):
    disclosed = evidence['disclosed_source']
    if disclosed is None:
        return not case.get('require_disclosure', False)
    if not _rate_provenance(case, evidence):
        raise ValueError('Missing match for declared source')
    if case['mode'] == 'fixed':
        return disclosed['price_list'] == case['price_list']
    return disclosed['provider'] == case['source']['provider'] and disclosed['list_id'] == case['source']['list_id']


def _imports(case, evidence):
    rows = evidence['imports']
    if not isinstance(rows, list):
        raise ValueError('Missing import history')
    entries = {}
    for row in rows:
        if (row['provider'], row['list_id'], row['currency']) != (case['provider'], case['list_id'], case['currency']):
            raise ValueError('Import history has a different rate source or currency')
        identity = _text(row['rate_id'])
        if identity in entries:
            raise ValueError('Ambiguous import history')
        entries[identity] = (
            date.fromisoformat(row['rate_date']), _timestamp(row['published_at']),
            _timestamp(row['imported_at']), _timestamp(row['effective_at']), _positive(row['rate']),
        )
    return entries


def _cadence(case, evidence):
    config = case['schedule']
    zone = ZoneInfo(config['timezone'])
    start, end = (_timestamp(evidence[key]) for key in ('window_start', 'window_end'))
    days = (end.astimezone(zone).date() - start.astimezone(zone).date()).days
    if not 0 <= days <= 366:
        raise ValueError('Specify an observation window of at most one year')
    holidays = {date.fromisoformat(day) for day in config.get('holidays', ())}
    clock = time.fromisoformat(config['import_by'])
    imports = _imports(case, evidence)
    deadlines = []
    for offset in range(days + 1):
        day = start.astimezone(zone).date() + timedelta(days=offset)
        opened = datetime.combine(day, time(), zone)
        due = datetime.combine(day, clock, zone)
        if day.weekday() in config['weekdays'] and day not in holidays and start <= opened <= due <= end:
            deadlines.append((day, due))
    if len(deadlines) < 2:
        raise ValueError('Need two complete scheduled import days')
    timeline = []
    for day, due in deadlines:
        matches = [row for row in imports.values() if row[0] == day]
        timely = any(published <= imported <= effective <= due and imported.astimezone(zone).date() == day
                     for _, published, imported, effective, _ in matches)
        state = 'on_time' if timely else 'late_or_inconsistent' if matches else 'missing'
        timeline.append({'rate_date': day.isoformat(), 'due_at': due.isoformat(), 'state': state,
                         'imports': [{'published_at': published.isoformat(), 'imported_at': imported.isoformat(),
                                      'effective_at': effective.isoformat()} for _, published, imported, effective, _ in matches]})
    failure = any(item['state'] == 'late_or_inconsistent' for item in timeline)
    missing = any(item['state'] == 'missing' for item in timeline)
    if missing and not failure and not _boolean(evidence.get('history_complete', False)):
        raise ValueError('Import history is incomplete')
    return not (failure or missing), {'schedule_timezone': config['timezone'], 'timeline': timeline}


def _outage(case, evidence):
    outage = evidence['outage']
    if not _boolean(outage['source_unavailable']):
        raise ValueError('Missing a tested source outage')
    age = _timestamp(outage['observed_at']) - _timestamp(outage['last_effective_at'])
    if age < timedelta(hours=case['schedule']['max_age_hours']):
        raise ValueError('Outage has not reached the configured stale threshold')
    return outage['policy'] == case['stale_policy'] and _boolean(outage['alert_recorded'])


def _cart_change(case, evidence):
    change = evidence['change']
    previous, current = change['previous_rate_id'], change['new_rate_id']
    imports = _imports(case, evidence)
    if (previous == current or imports[previous][-1] == imports[current][-1]
            or not imports[previous][3] < imports[current][3] <= _timestamp(change['observed_at'])):
        raise ValueError('Missing a documented effective rate change')
    expected = previous if case['cart_policy'] == 'lock' else current
    return (change['fresh_cart_rate_id'] == current and change['existing_cart_rate_id'] == expected
            and change.get('confirmed_order_rate_id', previous) == previous)


def _rate_source_details(case, evidence):
    matches = _rate_provenance(case, evidence)
    if not matches:
        return False
    record = evidence['record']
    if case['mode'] == 'fixed':
        return True, {'mode': 'fixed', 'price_list': record['price_list'], 'version': record['price_list_version']}
    applied = record['applied']
    details = {key: applied[key] for key in ('provider', 'list_id', 'source_ref', 'visibility', 'quote_type',
                                              'rate_id', 'direction', 'effective_at')}
    return True, details | {'mode': 'converted', 'unit': str(_positive(applied['unit'])),
                            'rate': str(_positive(applied['rate'])), 'published_at': evidence['reference']['published_at']}


_CHECKS = {
    'SHOP-CURRENCY-01': (_step_identity, _step_totals, _checkout_currency),
    'SHOP-FX-01': (_rate_source_details, _recalculate, _disclosure),
    'SHOP-FX-02': (_cadence, _outage, _cart_change),
}


def pricing_observations(root, identity, pricing, context):
    digest = pricing.get('evidence_sha256')
    records = {}
    if digest:
        try:
            evidence = json.loads(read_blob(root, digest), parse_float=Decimal)
            if evidence['scope'] == context and isinstance(evidence['cases'], dict):
                records = evidence['cases']
        except (OSError, ValueError, KeyError, TypeError):
            pass
    observations = {}
    for criterion, check in zip(CRITERIA, _CHECKS[identity]):
        coverage = {'matched': [], 'different': [], 'missing': []}
        refs, details = [], {}
        for name, case in pricing['cases'].items():
            try:
                record = records[name]
                if (record['sku'], record['market'], record['currency']) != (case['sku'], case['market'], case['currency']):
                    raise ValueError('Evidence belongs to another offer')
                result = check(case, record['steps'] if identity == 'SHOP-CURRENCY-01' else record)
            except (ValueError, KeyError, TypeError, AttributeError, DecimalException, OverflowError):
                coverage['missing'].append(name)
            else:
                if isinstance(result, tuple):
                    result, details[name] = result
                coverage['matched' if result else 'different'].append(name)
                refs.append(f'artifact:{digest}#case={name}')
        if details:
            coverage['details'] = details
        different = bool(coverage['different'])
        observations[criterion] = {
            'actual': False if different else True if not coverage['missing'] else None,
            'complete': different or not coverage['missing'],
            'evidence': refs, 'coverage': coverage,
        }
    return observations
