from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.operations import Caller, Grant, Job, Operation, OperationDenied, OperationService, Scope

WEB = Scope('web-tester', 'pilot')
AVEMAR = Scope('avemar-analyza', 'pilot')
COORDINATOR = Caller('runner', 'koordinator', 'operator')
APPROVER = Caller('operator', 'uzivatel')
VERIFIER = Caller('verifier', 'overovatel')
MAIN = Caller('main-agent', 'hlavni_agent')


def grant(caller, scope, operation, params, permission='invoke'):
    return Grant(caller.actor, caller.role, scope, operation, tuple(params.items()), permission)


class OperationTests(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.database = str(Path(root.name) / 'queue.sqlite3')
        self.queue = Coordinator(self.database)
        self.addCleanup(self.queue.close)
        self.calls = []
        self.web_read = {'run_id': 'web-17'}
        self.web_start = {'profile_id': 'smoke'}
        self.doc_read = {'inspection_id': 'review-8'}
        self.doc_start = {'document_id': 'fixture-55', 'check_type': 'format'}
        self.operations = [
            Operation(WEB.project, 'web.run.status', '1', ('run_id',), self.read_handler, 'read'),
            Operation(WEB.project, 'web.run.start', '1', ('profile_id',), self.job_handler, 'enqueue'),
            Operation(AVEMAR.project, 'document.check.status', '1', ('inspection_id',), self.read_handler, 'read'),
            Operation(AVEMAR.project, 'document.check.start', '1', ('document_id', 'check_type'),
                      self.job_handler, 'enqueue'),
        ]
        self.grants = [
            grant(VERIFIER, WEB, 'web.run.status', self.web_read),
            grant(MAIN, AVEMAR, 'document.check.status', self.doc_read),
        ]
        for scope, operation, params in (
            (WEB, 'web.run.start', self.web_start), (AVEMAR, 'document.check.start', self.doc_start),
        ):
            self.grants.extend([
                grant(COORDINATOR, scope, operation, params),
                grant(APPROVER, scope, operation, params),
                grant(APPROVER, scope, operation, params, 'approve'),
            ])
        self.service = self.open_service(self.queue)

    def open_service(self, queue):
        return OperationService(queue, self.operations, self.grants)

    def read_handler(self, scope, parameters):
        self.calls.append(scope)
        return {'state': 'done', **parameters}

    def job_handler(self, scope, parameters):
        self.calls.append(scope)
        role = 'tester_webu' if scope == WEB else 'kontrolor_dokladu'
        return Job('fixture-task', role, 'cpu', 'specialist', scope.project, dict(parameters))

    def test_allowed_reads_for_both_pilots_and_no_implicit_access_for_main(self):
        self.assertEqual(self.service.read(VERIFIER, WEB, 'web.run.status', self.web_read)['state'], 'done')
        self.assertEqual(self.service.read(MAIN, AVEMAR, 'document.check.status', self.doc_read)['state'], 'done')
        with self.assertRaises(OperationDenied):
            self.service.read(MAIN, WEB, 'web.run.status', self.web_read)
        self.assertEqual(self.calls, [WEB, AVEMAR])

    def test_denies_wrong_role_environment_record_and_delegation_before_handler(self):
        for actor, scope, message in (
            (MAIN, WEB, self.web_read),
            (VERIFIER, Scope(WEB.project, 'production'), self.web_read),
            (VERIFIER, AVEMAR, self.web_read),
            (VERIFIER, WEB, {'run_id': 'another'}),
            (replace(VERIFIER, delegation=()), WEB, self.web_read),
            (VERIFIER, WEB, {'run_id': 'web-17', 'role': 'main-agent'}),
        ):
            with self.subTest(actor=actor, scope=scope, message=message), self.assertRaises(OperationDenied):
                self.service.read(actor, scope, 'web.run.status', message)
        self.assertEqual(self.calls, [])

    def test_approval_displays_exact_scope_and_enqueues_job_in_both_pilots(self):
        for scope, operation, params, role in (
            (WEB, 'web.run.start', self.web_start, 'tester_webu'),
            (AVEMAR, 'document.check.start', self.doc_start, 'kontrolor_dokladu'),
        ):
            with self.subTest(scope=scope):
                approval = self.service.request(COORDINATOR, scope, operation, params)
                self.assertIsNone(self.queue.get_job(f'operation-{approval}'))
                display = self.service.review(approval, COORDINATOR, APPROVER, scope)
                self.assertEqual(display['parameters'], params)
                identity = self.service.confirm(approval, COORDINATOR, APPROVER, scope)
                self.assertEqual(self.queue.get_job(identity)['role'], role)
        self.assertEqual(self.calls, [WEB, AVEMAR])

    def test_rejects_wrong_approver_and_revoked_requester(self):
        approval = self.service.request(COORDINATOR, WEB, 'web.run.start', self.web_start)
        for requester, approver, scope in (
            (COORDINATOR, VERIFIER, WEB), (COORDINATOR, APPROVER, AVEMAR),
            (replace(COORDINATOR, actor='another'), APPROVER, WEB),
            (replace(COORDINATOR, delegation=()), APPROVER, WEB),
        ):
            with self.assertRaises(OperationDenied):
                self.service.confirm(approval, requester, approver, scope)
        self.grants.remove(grant(APPROVER, WEB, 'web.run.start', self.web_start))
        with self.assertRaises(OperationDenied):
            self.open_service(self.queue).confirm(approval, COORDINATOR, APPROVER, WEB)
        self.assertEqual(self.calls, [])

    def test_confirm_stays_bound_to_the_delegated_task(self):
        target = grant(COORDINATOR, WEB, 'web.run.start', self.web_start)
        caller = replace(COORDINATOR, delegation=(target,), task_id='assigned-1')
        approval = self.service.request(caller, WEB, 'web.run.start', self.web_start)
        with self.assertRaises(OperationDenied):
            self.service.confirm(approval, replace(caller, task_id='assigned-2'), APPROVER, WEB)
        self.assertEqual(self.service.confirm(approval, caller, APPROVER, WEB), f'operation-{approval}')

    def test_expired_or_changed_operation_is_denied(self):
        expired = self.service.request(COORDINATOR, WEB, 'web.run.start', self.web_start)
        self.queue.db.execute('UPDATE operation_approval SET expires_at=0 WHERE id=?', (expired,))
        with self.assertRaises(OperationDenied):
            self.service.confirm(expired, COORDINATOR, APPROVER, WEB)
        approval = self.service.request(COORDINATOR, WEB, 'web.run.start', self.web_start)
        self.operations[1] = replace(self.operations[1], revision='2')
        with self.assertRaises(OperationDenied):
            self.open_service(self.queue).confirm(approval, COORDINATOR, APPROVER, WEB)
        self.assertEqual(self.calls, [])

    def test_concurrent_confirmation_and_reopened_database_return_same_job(self):
        approval = self.service.request(COORDINATOR, WEB, 'web.run.start', self.web_start)

        def confirm():
            with Coordinator(self.database) as queue:
                return self.open_service(queue).confirm(approval, COORDINATOR, APPROVER, WEB)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(confirm), pool.submit(confirm))]
        self.assertEqual(first, second)
        self.assertEqual(confirm(), first)
        self.assertEqual(self.calls, [WEB])
        self.assertEqual(self.queue.db.execute('SELECT count(*) FROM job').fetchone()[0], 1)

    def test_transaction_rolls_back_if_recording_success_fails(self):
        approval = self.service.request(COORDINATOR, WEB, 'web.run.start', self.web_start)
        self.queue.db.execute("""CREATE TRIGGER reject_audit BEFORE INSERT ON operation_audit
                                WHEN NEW.outcome = 'enqueued'
                                BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.confirm(approval, COORDINATOR, APPROVER, WEB)
        self.assertEqual(self.queue.db.execute('SELECT count(*) FROM job').fetchone()[0], 0)
        self.assertIsNone(self.service.review(approval, COORDINATOR, APPROVER, WEB)['job_id'])
        self.queue.db.execute('DROP TRIGGER reject_audit')
        self.assertEqual(self.service.confirm(approval, COORDINATOR, APPROVER, WEB), f'operation-{approval}')
