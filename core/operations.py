"""Authorize project operations and atomically enqueue approved work."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import json
import re
import time
from types import MappingProxyType
from typing import Any, Literal
from uuid import uuid4

from .storage import apply_schema


_SCHEMA = """
CREATE TABLE IF NOT EXISTS operation_approval (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    environment TEXT NOT NULL,
    operation TEXT NOT NULL,
    revision TEXT NOT NULL,
    requester TEXT NOT NULL,
    requester_role TEXT NOT NULL,
    requester_task TEXT,
    represented_user TEXT,
    parameters TEXT NOT NULL,
    expires_at REAL NOT NULL,
    job_id TEXT
);
CREATE TABLE IF NOT EXISTS operation_audit (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    project TEXT NOT NULL,
    environment TEXT NOT NULL,
    operation TEXT NOT NULL,
    actor TEXT NOT NULL,
    role TEXT NOT NULL,
    task_id TEXT,
    represented_user TEXT,
    outcome TEXT NOT NULL,
    approval_id TEXT
);
"""
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


class OperationDenied(PermissionError):
    """The operation or its approval is unavailable to the caller."""


@dataclass(frozen=True)
class Scope:
    project: str
    environment: str


@dataclass(frozen=True)
class Grant:
    actor: str
    role: str
    scope: Scope
    operation: str
    targets: tuple[tuple[str, str], ...]
    permission: Literal['invoke', 'approve'] = 'invoke'

    def matches(self, actor, role, scope, operation, parameters, permission):
        return (
            (self.actor, self.role, self.scope, self.operation, self.permission)
            == (actor, role, scope, operation, permission)
            and len(self.targets) == len(parameters)
            and dict(self.targets) == parameters
        )


@dataclass(frozen=True)
class Caller:
    """Authenticated runtime identity and, if delegated, its narrowed grants."""

    actor: str
    role: str
    represented_user: str | None = None
    delegation: tuple[Grant, ...] | None = None
    task_id: str | None = None


@dataclass(frozen=True)
class Job:
    task: str
    role: str
    resource: str
    phase: str
    domain: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class Operation:
    project: str
    id: str
    revision: str
    fields: tuple[str, ...]
    handler: Callable[[Scope, Mapping[str, str]], Any]
    kind: Literal['read', 'enqueue']


class OperationService:
    def __init__(self, queue, operations: Iterable[Operation], grants: Iterable[Grant]):
        self.queue = queue
        self.grants = tuple(grants)
        self.operations = {}
        for entry in operations:
            key = (entry.project, entry.id)
            if key in self.operations or entry.kind not in {'read', 'enqueue'} or not callable(entry.handler):
                raise ValueError('Invalid or duplicate operation')
            if (not entry.fields or len(set(entry.fields)) != len(entry.fields)
                    or not all(map(_identifier, (*key, entry.revision, *entry.fields)))):
                raise ValueError('Operations require stable identifiers and unique fields')
            self.operations[key] = entry
        with queue._transaction():
            apply_schema(queue.db, _SCHEMA)

    def _permitted(self, caller, scope, operation, parameters, permission):
        if not any(grant.matches(caller.actor, caller.role, scope, operation, parameters, permission)
                   for grant in self.grants):
            return False
        if caller.delegation is not None:
            if not _identifier(caller.task_id) or not any(
                grant.matches(caller.actor, caller.role, scope, operation, parameters, permission)
                for grant in caller.delegation
            ):
                return False
        return caller.represented_user is None or any(
            grant.matches(caller.represented_user, 'uzivatel', scope, operation, parameters, permission)
            for grant in self.grants
        )

    def _audit(self, caller, scope, operation, outcome, approval_id=None):
        self.queue.db.execute(
            """INSERT INTO operation_audit
               (at,project,environment,operation,actor,role,task_id,represented_user,outcome,approval_id)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (time.time(), scope.project, scope.environment, operation if _identifier(operation) else '<invalid>',
             caller.actor, caller.role, caller.task_id, caller.represented_user, outcome, approval_id),
        )

    def _authorize(self, caller, scope, operation, parameters, kind):
        entry = self.operations.get((scope.project, operation)) if _identifier(operation) else None
        if entry is None or not isinstance(parameters, Mapping) or entry.kind != kind:
            raise OperationDenied('Operation unavailable')
        values = dict(parameters)
        if values.keys() != set(entry.fields) or not all(map(_identifier, values.values())):
            raise OperationDenied('Operation unavailable')
        if not self._permitted(caller, scope, operation, values, 'invoke'):
            raise OperationDenied('Operation unavailable')
        return entry, values

    def read(self, caller: Caller, scope: Scope, operation: str, parameters: Mapping[str, str]):
        try:
            entry, values = self._authorize(caller, scope, operation, parameters, 'read')
        except OperationDenied:
            self._audit(caller, scope, operation, 'denied')
            raise
        result = entry.handler(scope, MappingProxyType(values))
        self._audit(caller, scope, operation, 'read')
        return result

    def request(self, caller: Caller, scope: Scope, operation: str, parameters: Mapping[str, str],
                *, ttl_seconds: int = 900) -> str:
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError('Approval lifetime must be a positive number of seconds')
        try:
            entry, values = self._authorize(caller, scope, operation, parameters, 'enqueue')
        except OperationDenied:
            self._audit(caller, scope, operation, 'denied')
            raise
        approval_id = uuid4().hex
        with self.queue._transaction():
            self.queue.db.execute(
                """INSERT INTO operation_approval
                   (id,project,environment,operation,revision,requester,requester_role,requester_task,
                    represented_user,parameters,expires_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (approval_id, scope.project, scope.environment, operation, entry.revision, caller.actor, caller.role,
                 caller.task_id, caller.represented_user, json.dumps(values, sort_keys=True), time.time() + ttl_seconds),
            )
            self._audit(caller, scope, operation, 'approval_requested', approval_id)
        return approval_id

    def _approval(self, approval_id, requester, approver, scope):
        if not _identifier(approval_id):
            raise OperationDenied('Approval unavailable')
        row = self.queue.db.execute('SELECT * FROM operation_approval WHERE id=?', (approval_id,)).fetchone()
        if (row is None or (row['project'], row['environment']) != (scope.project, scope.environment)
                or (row['requester'], row['requester_role'], row['requester_task'], row['represented_user'])
                != (requester.actor, requester.role, requester.task_id, requester.represented_user)):
            raise OperationDenied('Approval unavailable')
        operation = row['operation']
        entry, values = self._authorize(requester, scope, operation, json.loads(row['parameters']), 'enqueue')
        if (entry.revision != row['revision'] or approver.role != 'uzivatel'
                or approver.represented_user is not None
                or not self._permitted(approver, scope, operation, values, 'approve')
                or (row['job_id'] is None and row['expires_at'] <= time.time())):
            raise OperationDenied('Approval unavailable')
        return row, entry, values

    def review(self, approval_id: str, requester: Caller, approver: Caller, scope: Scope) -> dict:
        """Return the bound parameters for display to the authorized approver."""
        try:
            row, entry, values = self._approval(approval_id, requester, approver, scope)
        except OperationDenied:
            self._audit(approver, scope, '<unknown>', 'denied', approval_id if _identifier(approval_id) else None)
            raise
        return {'id': approval_id, 'project': scope.project, 'environment': scope.environment,
                'operation': entry.id, 'revision': entry.revision, 'parameters': values,
                'expires_at': row['expires_at'], 'job_id': row['job_id']}

    def confirm(self, approval_id: str, requester: Caller, approver: Caller, scope: Scope) -> str:
        """Use fresh authenticated identities and current project grants on each call."""
        operation = '<unknown>'
        try:
            with self.queue._transaction():
                row, entry, values = self._approval(approval_id, requester, approver, scope)
                operation = entry.id
                if row['job_id'] is not None:
                    self._audit(approver, scope, operation, 'approval_replayed', approval_id)
                    return row['job_id']
                job = entry.handler(scope, MappingProxyType(values))
                if not isinstance(job, Job):
                    raise TypeError('An enqueue operation must return Job')
                job_id = self.queue._insert_job(
                    id=f'operation-{approval_id}', task=job.task, role=job.role, resource=job.resource,
                    phase=job.phase, domain=job.domain, payload={
                        **job.payload,
                        'operation_context': {
                            'project': scope.project, 'environment': scope.environment, 'operation': operation,
                            'approval_id': approval_id,
                        },
                    },
                )
                self.queue.db.execute('UPDATE operation_approval SET job_id=? WHERE id=?', (job_id, approval_id))
                self._audit(approver, scope, operation, 'enqueued', approval_id)
                return job_id
        except OperationDenied:
            self._audit(approver, scope, operation, 'denied', approval_id if _identifier(approval_id) else None)
            raise
