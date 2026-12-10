from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.returns import BACKEND, MAILBOX, PREVIEW, SUBMISSION, WEB_SUBMISSION
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "return-fixture", "site_id": "fixture-shop", "environment": "test"}
REQUEST = {"order_id": "source-order-1", "sku": "lamp-1", "quantity": 1, "reason": "not-needed"}
REFUND = {"amount": "125.00", "currency": "CZK"}


def config(identity, label_mode="sandbox", refund_mode="sandbox"):
    value = {"request": REQUEST, "correlation_id": "return-correlation"}
    if identity == SUBMISSION:
        value.update(return_status="received", label_mode=label_mode, refund_mode=refund_mode)
        if refund_mode == "sandbox":
            value["refund"] = REFUND
    return value


def trace(identity, *, label_mode="sandbox", refund_mode="sandbox", scope=SCOPE):
    result = {
        "context": {**scope, "scenario_id": identity, "correlation_id": "return-correlation"},
        "request": {**REQUEST, "eligible": True},
        "before_submission": {"requires_submission": True, "returns_created": 0, "refunds": 0,
                              "labels": 0, "messages": 0},
    }
    if identity == SUBMISSION:
        labelled = label_mode == "sandbox"
        refunded = refund_mode == "sandbox"
        result["after_submission"] = {
            "submitted_by_customer": True, "returns_created": 1,
            "return_case": {**REQUEST, "status": "received", "return_id": "case-1"},
            "confirmation_email": {"isolated_mailbox": True, "count": 1, "return_id": "case-1"},
            "label_mode": label_mode, "refund_mode": refund_mode,
            "external_messages": 0, "live_labels": 0, "live_refunds": 0,
            "sandbox_label_count": int(labelled), "sandbox_refund_count": int(refunded),
            "sandbox_label": {"label_id": "label-fixture", "return_id": "case-1"} if labelled else None,
            "sandbox_refund": {**REFUND, "amount": "125.0", "return_id": "case-1"} if refunded else None,
        }
    return result


class ReturnsTests(TestCase):
    def test_split_return_checks_do_not_require_each_others_evidence(self):
        baseline = trace(SUBMISSION)
        for visible, mail_case, expected in (
            (True, "case-1", ("SPLNĚNO", "SPLNĚNO", "SPLNĚNO")),
            (True, "different-return", ("SPLNĚNO", "SPLNĚNO", "NESPLNĚNO")),
            (False, "case-1", ("NESPLNĚNO", "NEOVĚŘENO", "NEOVĚŘENO")),
        ):
            with self.subTest(visible=visible, mail_case=mail_case), TemporaryDirectory() as root, Coordinator() as queue:
                backend = dict(baseline["after_submission"])
                mail = {**backend.pop("confirmation_email"), "return_id": mail_case}
                external_messages = backend.pop("external_messages")
                records = {
                    BACKEND: {"after_submission": backend},
                    MAILBOX: {"after_submission": {"confirmation_email": mail, "external_messages": external_messages}},
                    WEB_SUBMISSION: {"request": baseline["request"], "before_submission": baseline["before_submission"],
                                     "web_submission": {"submitted_by_customer": True, "confirmation_visible": visible,
                                                        "return_id": "case-1"}},
                }
                settings = {**config(SUBMISSION), "return_id": "case-1"}
                scenarios = {}
                for identity, record in records.items():
                    record["context"] = {**baseline["context"], "scenario_id": identity}
                    scenarios[identity] = {"returns": {**settings, "evidence_sha256": put_blob(root, json.dumps(record).encode())}}
                plan = enqueue_profile(queue, SCOPE, {"scenarios": scenarios})

                def unexpected(*_args):
                    self.fail("Split return must only read pinned project evidence")

                while job := queue.claim("local"):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected,
                                               observe=unexpected, interact=unexpected))
                results = catalogue_results(queue, plan["jobs"])
                for identity, verdict in zip((WEB_SUBMISSION, BACKEND, MAILBOX), expected, strict=True):
                    self.assertEqual(results[identity]["verdict"], verdict, results[identity])
                    if not visible and identity != WEB_SUBMISSION:
                        self.assertEqual(results[identity]["blocked_by"]["job_id"], plan["jobs"][WEB_SUBMISSION])

    def run_scenario(self, identity, record, *, scope=SCOPE, label_mode="sandbox", refund_mode="sandbox"):
        with TemporaryDirectory() as root, Coordinator() as queue:
            settings = config(identity, label_mode, refund_mode)
            if record is not None:
                settings["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
            plan = enqueue_profile(queue, scope, {
                "scenarios": {identity: {"returns": settings}}, "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Return verification must only read pinned project evidence")

            while job := queue.claim("local"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected,
                                           interact=unexpected, review=unexpected))
            outcome = catalogue_results(queue, plan["jobs"])[identity]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][identity]["result"], outcome)
            return outcome

    def test_preview_checks_pairing_and_proves_no_side_effects(self):
        scope = {**SCOPE, "environment": "production"}
        baseline = trace(PREVIEW, scope=scope)
        self.assertEqual(self.run_scenario(PREVIEW, baseline, scope=scope)["verdict"], "SPLNĚNO")
        record = deepcopy(baseline)
        record["request"]["order_id"] = "wrong-order"
        record["before_submission"]["refunds"] = 1
        self.assertEqual([row["verdict"] for row in self.run_scenario(PREVIEW, record, scope=scope)["criteria"]],
                         ["NESPLNĚNO", "NESPLNĚNO"])
        baseline["after_submission"] = trace(SUBMISSION)["after_submission"]
        self.assertEqual(self.run_scenario(PREVIEW, baseline, scope=scope)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_submitted_return_and_optional_sandbox_outputs(self):
        for label_mode, refund_mode in (("sandbox", "sandbox"), ("disabled", "sandbox"), ("disabled", "disabled")):
            with self.subTest(label_mode=label_mode, refund_mode=refund_mode):
                record = trace(SUBMISSION, label_mode=label_mode, refund_mode=refund_mode)
                result = self.run_scenario(SUBMISSION, record, label_mode=label_mode, refund_mode=refund_mode)
                self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO"] * 4)
                self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_duplicate_return_or_wrong_state_is_rejected(self):
        record = trace(SUBMISSION)
        record["after_submission"]["returns_created"] = 2
        result = self.run_scenario(SUBMISSION, record)
        self.assertEqual(result["criteria"][2]["verdict"], "NESPLNĚNO")
        record["after_submission"]["returns_created"] = 1
        record["after_submission"]["return_case"]["status"] = "different"
        self.assertEqual(self.run_scenario(SUBMISSION, record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_confirmation_and_side_effects_must_match_the_return_and_stay_isolated(self):
        for path, value in (
            (("confirmation_email", "return_id"), "another"), (("confirmation_email", "count"), 2),
            (("sandbox_label", "return_id"), "another"), (("sandbox_refund", "amount"), "126.00"),
            (("sandbox_refund", "currency"), "EUR"), (("external_messages",), 1),
            (("live_labels",), 1), (("live_refunds",), 1),
        ):
            with self.subTest(path=path):
                record = trace(SUBMISSION)
                section = record["after_submission"]
                for key in path[:-1]:
                    section = section[key]
                section[path[-1]] = value
                result = self.run_scenario(SUBMISSION, record)
                self.assertEqual(result["criteria"][3]["verdict"], "NESPLNĚNO")

    def test_foreign_or_missing_evidence_is_unverified(self):
        record = trace(SUBMISSION)
        record["context"]["run_id"] = "previous-run"
        self.assertEqual(self.run_scenario(SUBMISSION, record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(SUBMISSION, None)["verdict"], "NEOVĚŘENO")
        record = trace(SUBMISSION)
        del record["after_submission"]["confirmation_email"]
        self.assertEqual(self.run_scenario(SUBMISSION, record)["criteria"][3]["verdict"], "NEOVĚŘENO")

    def test_submission_outside_test_and_live_refund_are_rejected(self):
        for env, refund_mode, error in (
            ("production", "sandbox", "requires environment test"), ("test", "live", "sandbox or disabled"),
        ):
            with self.subTest(env=env, refund_mode=refund_mode), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, {**SCOPE, "environment": env}, {
                        "scenarios": {SUBMISSION: {"returns": config(SUBMISSION, refund_mode=refund_mode)}},
                        "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))
