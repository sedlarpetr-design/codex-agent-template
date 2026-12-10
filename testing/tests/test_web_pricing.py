from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.workflow import catalogue_results, handle_job

SCOPE = {'run_id': 'pricing-fixture', 'site_id': 'shop-fixture', 'environment': 'test'}
OFFER = {'sku': 'item-17', 'market': 'cz', 'currency': 'CZK'}
SOURCE = {
    'provider': 'fixture-bank', 'list_id': 'daily-list', 'quote_type': 'reference',
    'source_ref': 'https://rates.example.test/list', 'visibility': 'public',
    'base_currency': 'JPY', 'currency': 'CZK', 'direction': 'target_per_base', 'unit': '100',
}


def as_step():
    return {**OFFER, 'quantity': '2', 'total': '502.00',
            'components': [{'currency': 'CZK', 'amount': '510.00'}, {'currency': 'CZK', 'amount': '-8.00'}]}


def as_rate(identity, day, value):
    return {'rate_id': identity, 'rate_date': day, 'provider': SOURCE['provider'], 'list_id': SOURCE['list_id'],
            'currency': 'CZK', 'rate': value, 'published_at': f'{day}T14:30:00+01:00',
            'imported_at': f'{day}T15:00:00+01:00', 'effective_at': f'{day}T15:05:00+01:00'}


class PricingTests(TestCase):
    def setUp(self):
        self.policies = {
            'SHOP-CURRENCY-01': {**OFFER, 'quantity': '2', 'payment_currency': 'EUR',
                                'stages': ['product', 'cart', 'checkout']},
            'SHOP-FX-01': {**OFFER, 'mode': 'converted', 'source': SOURCE, 'quantity': '2',
                           'markup_percent': '1', 'decimal_places': 2, 'rounding': 'half_up', 'round_at': 'line'},
            'SHOP-FX-02': {**OFFER, 'provider': SOURCE['provider'], 'list_id': SOURCE['list_id'],
                           'schedule': {'timezone': 'Europe/Prague', 'weekdays': [0, 1, 2, 3, 4],
                                        'import_by': '16:00', 'holidays': ['2026-12-07'], 'max_age_hours': 24},
                           'cart_policy': 'lock', 'stale_policy': 'hold_last'},
        }
        self.evidence = {**OFFER, 'steps': {stage: as_step() for stage in ('product', 'cart', 'checkout')},
                         'reference': {**SOURCE, 'rate_id': 'rate-1', 'rate': '15.40',
                                       'published_at': '2026-12-04T14:30:00+01:00'},
                         'record': {'mode': 'converted', 'currency': 'CZK', 'quantity': '2',
                                    'base_unit_amount': '1000', 'observed_amount': '311.08',
                                    'observed_at': '2026-12-04T16:00:00+01:00',
                                    'applied': {**SOURCE, 'rate_id': 'rate-1', 'rate': '15.40',
                                                'effective_at': '2026-12-04T15:05:00+01:00'}},
                         'disclosed_source': {'provider': SOURCE['provider'], 'list_id': SOURCE['list_id']},
                         'window_start': '2026-12-04T00:00:00+01:00', 'window_end': '2026-12-08T17:00:00+01:00',
                         'imports': [as_rate('rate-1', '2026-12-04', '15.40'), as_rate('rate-2', '2026-12-08', '16.00')],
                         'outage': {'source_unavailable': True, 'last_effective_at': '2026-12-04T15:05:00+01:00',
                                    'observed_at': '2026-12-05T16:00:00+01:00', 'policy': 'hold_last', 'alert_recorded': True},
                         'change': {'previous_rate_id': 'rate-1', 'new_rate_id': 'rate-2',
                                    'observed_at': '2026-12-08T16:00:00+01:00', 'fresh_cart_rate_id': 'rate-2',
                                    'existing_cart_rate_id': 'rate-1'}}
        self.evidence['steps']['checkout'].update(payment_currency='EUR', payment_currency_disclosed=True)

    def run_profile(self, root, queue, evidence=None, *, source_scope=SCOPE, corrupt=False):
        data = json.dumps({'scope': source_scope, 'cases': {'cs-jpy': self.evidence if evidence is None else evidence}})
        digest = put_blob(root, data.encode())
        if corrupt:
            (Path(root) / 'artifacts' / digest).write_text('{}')
        profile = {'finalize_report': True, 'llm_routing': {'defaults': {'provider': 'local'}}, 'scenarios': {
            identity: {'pricing': {'evidence_sha256': digest, 'cases': {'cs-jpy': policy}}}
            for identity, policy in self.policies.items()
        }}
        plan = enqueue_profile(queue, SCOPE, profile)
        while job := queue.claim('pricing-fixture'):
            def unexpected(*args):
                self.fail('Pricing checks must use pinned observations and deterministic code')

            handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected, model=unexpected,
                       review=unexpected)
        report = json.loads(queue.get_job(plan['report_job_id'])['artifact'])
        self.assertTrue((Path(root) / report['path']).is_file())
        return catalogue_results(queue, plan['jobs'])

    def test_pinned_pricing_checks_run_through_normal_queue_and_report(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            results = self.run_profile(root, queue)
            self.assertEqual({key: results[key]['verdict'] for key in self.policies},
                             dict.fromkeys(self.policies, 'SPLNĚNO'))

    def test_staged_preflight_reaches_pricing_checks_through_plan(self):
        url = 'https://shop.example.test/'
        scope = {**SCOPE, 'primary_url': url, 'allowed_hosts': ['shop.example.test']}
        with TemporaryDirectory() as root, Coordinator() as queue:
            digest = put_blob(root, json.dumps({'scope': SCOPE, 'cases': {'cs-jpy': self.evidence}}).encode())
            profile = {'preflight': {'website_type': 'ecommerce', 'sitemaps': [], 'features': {'commerce': True},
                                     'confirmed_variants': {'languages': ['cs'], 'currencies': ['CZK', 'EUR']}},
                       'finalize_report': True, 'scenarios': {
                           identity: {'pricing': {'evidence_sha256': digest, 'cases': {'cs-jpy': policy}}}
                           for identity, policy in self.policies.items()
                       }}
            plan = enqueue_profile(queue, scope, profile, artifact_root=root)
            with patch('core.web_audit.profile.http_collect', side_effect=AssertionError('Setup must stay offline')):
                self.assertTrue(handle_job(queue, queue.claim('setup'), artifact_root=root, collect=None))
            self.assertEqual(queue.get_job(plan['setup_job_id'])['verdict'], 'SPLNĚNO')
            response = {'html': b'<html lang="cs"><title>Fixture shop</title></html>',
                        'http': json.dumps({'status': 200, 'final_url': url,
                                            'headers': {'content-type': 'text/html'}}).encode()}
            with patch('core.web_audit.profile.http_collect', return_value=response):
                while job := queue.claim('fixture'):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
            plan = json.loads(queue.get_job(plan['plan_job_id'])['artifact'])
            self.assertCountEqual(plan['jobs'], self.policies)
            self.assertEqual(queue.get_job(plan['report_job_id'])['verdict'], 'SPLNĚNO')
            self.assertTrue(all(queue.get_job(job_id)['verdict'] == 'SPLNĚNO' for job_id in plan['jobs'].values()))

    def test_currency_and_rate_mismatches_are_reported(self):
        self.evidence['steps']['checkout']['payment_currency_disclosed'] = False
        self.evidence['record']['observed_amount'] = '308.00'
        self.evidence['imports'][1]['effective_at'] = '2026-12-08T16:01:00+01:00'
        self.evidence['change'].update(existing_cart_rate_id='rate-2', observed_at='2026-12-08T17:00:00+01:00')
        with TemporaryDirectory() as root, Coordinator() as queue:
            results = self.run_profile(root, queue)
            for key, criteria in {'SHOP-CURRENCY-01': ('C3',), 'SHOP-FX-01': ('C2',), 'SHOP-FX-02': ('C1', 'C3')}.items():
                self.assertEqual(results[key]['verdict'], 'NESPLNĚNO')
                self.assertEqual([row['criterion_id'] for row in results[key]['result']['criteria']
                                  if row['verdict'] == 'NESPLNĚNO'], list(criteria))

    def test_missing_history_and_checkout_are_unverified(self):
        del self.evidence['steps']['checkout']
        self.evidence['imports'].pop()
        del self.evidence['reference']
        with TemporaryDirectory() as root, Coordinator() as queue:
            results = self.run_profile(root, queue)
            self.assertEqual({key: results[key]['verdict'] for key in self.policies},
                             dict.fromkeys(self.policies, 'NEOVĚŘENO'))

    def test_fixed_prices_use_versioned_price_list_without_forex(self):
        self.policies = {'SHOP-FX-01': {**OFFER, 'mode': 'fixed', 'price_list': 'cz-fixed', 'fixed_amount': '129.00'}}
        evidence = {**OFFER, 'disclosed_source': None, 'record': {
            'mode': 'fixed', 'currency': 'CZK', 'observed_amount': '129.00',
            'price_list': 'cz-fixed', 'price_list_version': 'winter',
        }}
        with TemporaryDirectory() as root, Coordinator() as queue:
            self.assertEqual(self.run_profile(root, queue, evidence)['SHOP-FX-01']['verdict'], 'SPLNĚNO')

    def test_inverse_exchange_rate_rounds_unit_or_line_as_configured(self):
        for precision, expected in (('unit', '0.66'), ('line', '0.67')):
            with self.subTest(precision=precision), TemporaryDirectory() as root, Coordinator() as queue:
                self.policies['SHOP-FX-01'].update(
                    source={**SOURCE, 'direction': 'base_per_target', 'unit': '1'},
                    round_at=precision, markup_percent='0',
                )
                self.evidence['reference'].update(direction='base_per_target', unit='1', rate='3')
                record = self.evidence['record']
                record.update(base_unit_amount='1', observed_amount=expected)
                record['applied'].update(direction='base_per_target', unit='1', rate='3')
                rows = self.run_profile(root, queue)['SHOP-FX-01']['result']['criteria']
                self.assertEqual(rows[1]['coverage']['details']['cs-jpy']['expected'], expected)
                self.assertEqual(rows[1]['verdict'], 'SPLNĚNO')

    def test_foreign_or_modified_artifact_never_counts_as_evidence(self):
        for options in ({'source_scope': {**SCOPE, 'environment': 'production'}}, {'corrupt': True}):
            with self.subTest(options=options), TemporaryDirectory() as root, Coordinator() as queue:
                results = self.run_profile(root, queue, **options)
                self.assertEqual({key: results[key]['verdict'] for key in self.policies},
                                 dict.fromkeys(self.policies, 'NEOVĚŘENO'))

    def test_profile_cannot_override_deterministic_criteria_or_supply_boolean_observations(self):
        for override in ({'applicable': {'C1': {'operator': 'eq', 'expected': False}}}, {'observations': {'C1': True}}):
            with self.subTest(override=override), Coordinator() as queue, self.assertRaisesRegex(ValueError, 'pinned'):
                enqueue_profile(queue, SCOPE, {'scenarios': {'SHOP-FX-01': {
                    'pricing': {'cases': {'offer': deepcopy(self.policies['SHOP-FX-01'])}}, **override,
                }}})
                self.assertIsNone(queue.claim('fixture'))
