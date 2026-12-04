"""Token-protected progress for a stage of a Web Tester run."""

import json
from hashlib import sha256


def _item_identity(kind, key):
    return kind + "-" + sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def stage_checkpoint(queue, job, *, planned=()):
    job_id, token = job["id"], job["token"]
    if planned and not queue.seed_task_items(job_id, token, [
        (_item_identity(kind, key), {"stage": kind, "key": key}) for kind, key in planned
    ]):
        raise RuntimeError("Stage worker lost its lease before planning checkpoints")
    items = {identity: result for identity, _, result in queue.task_items(job_id) if result is not None}

    def checkpoint(kind, key, operation):
        identity = _item_identity(kind, key)
        if identity not in items:
            if not queue.seed_task_items(job_id, token, [(identity, {"stage": kind, "key": key})]):
                raise RuntimeError("Stage worker lost its lease before processing a checkpoint")
            result = operation()
            if not queue.finish_task_item(job_id, token, identity, {"value": result}):
                raise RuntimeError("Stage worker lost its lease before storing a checkpoint")
            return result
        return items[identity]["value"]

    return checkpoint
