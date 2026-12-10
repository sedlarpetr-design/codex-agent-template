from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.consent import BACKEND, BROWSER, PRECHECK, PRECHECK_REASON, SCENARIO, SUBMISSION
from core.web_audit.profile import enqueue_profile
from core.web_audit.worker import handle
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "consent-fixture", "site_id": "fixture-shop", "environment": "test"}
CONFIG = {"subject_id": "synthetic-session", "correlation_id": "consent-correlation",
          "event_name": "view_item", "receiver_id": "analytics-sandbox"}


def trace():
    identity = {key: CONFIG[key] for key in ("subject_id", "correlation_id")}
    denial = {**identity, "analytics": "denied"}
    return {
        "context": {**SCOPE, "scenario_id": SCENARIO, "correlation_id": CONFIG["correlation_id"]},
        "submitted_choice": denial,
        "server_write": {**denial, "committed": True, "record_id": "consent-record"},
        "server_read_after_reload": {**denial, "record_id": "consent-record",
                                     "page_reloaded": True, "read_from_server": True},
        "measurement_action": {**identity, "event_name": "view_item", "completed": True, "after_denial": True},
        "receipt": {"isolated_receiver": True, "receiver_id": CONFIG["receiver_id"],
                    "correlation_id": CONFIG["correlation_id"], "count": 0, "external_deliveries": 0,
                    "window_complete": True},
    }


class ServerConsentTests(TestCase):
    def run_scenario(self, record):
        with TemporaryDirectory() as root, Coordinator() as queue:
            settings = dict(CONFIG)
            if record is not None:
                settings["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
            plan = enqueue_profile(queue, SCOPE, {
                "scenarios": {SCENARIO: {"consent": settings}}, "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Server consent verification must only read pinned project evidence")

            while job := queue.claim("local"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected,
                                           interact=unexpected, review=unexpected))
            outcome = catalogue_results(queue, plan["jobs"])[SCENARIO]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][SCENARIO]["result"], outcome)
            return outcome

    def test_denial_is_persisted_and_no_event_is_received_after_the_action(self):
        result = self.run_scenario(trace())
        self.assertEqual(result["verdict"], "SPLNĚNO")
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO"] * 3)
        self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_refusal_must_be_submitted_and_committed_for_the_same_subject(self):
        for part, field, value in (
            ("submitted_choice", "analytics", "granted"), ("server_write", "analytics", "granted"),
            ("server_write", "committed", False), ("server_write", "subject_id", "another-session"),
            ("server_write", "correlation_id", "another-run"),
        ):
            with self.subTest(field=field, part=part):
                record = trace()
                record[part][field] = value
                self.assertEqual(self.run_scenario(record)["criteria"][0]["verdict"], "NESPLNĚNO")

    def test_fresh_load_requires_matching_authoritative_server_read(self):
        for field, value in (
            ("page_reloaded", False), ("read_from_server", False), ("record_id", "another-record"),
            ("analytics", "granted"), ("subject_id", "another-session"),
        ):
            with self.subTest(field=field):
                record = trace()
                record["server_read_after_reload"][field] = value
                self.assertEqual(self.run_scenario(record)["criteria"][1]["verdict"], "NESPLNĚNO")
        record = trace()
        record["server_read_after_reload"] = None
        self.assertEqual(self.run_scenario(record)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_counts_only_suffice_when_the_action_took_place_and_receiver_matches(self):
        for part, field, value in (
            ("measurement_action", "completed", False), ("measurement_action", "after_denial", False),
            ("measurement_action", "event_name", "other-event"), ("measurement_action", "subject_id", "unknown-session"),
            ("receipt", "count", 1), ("receipt", "external_deliveries", 1),
            ("receipt", "receiver_id", "other-receiver"), ("receipt", "isolated_receiver", False),
            ("receipt", "correlation_id", "another-run"),
        ):
            with self.subTest(part=part, field=field):
                record = trace()
                record[part][field] = value
                self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_zero_receipts_need_a_complete_window_and_persisted_denial(self):
        record = trace()
        record["receipt"]["window_complete"] = False
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NEOVĚŘENO")
        record["receipt"]["count"] = 1
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")
        record = trace()
        record["server_read_after_reload"]["analytics"] = "granted"
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_absence_of_receiver_evidence_is_not_a_zero_count(self):
        record = trace()
        del record["receipt"]
        result = self.run_scenario(record)
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO", "SPLNĚNO", "NEOVĚŘENO"])
        record["context"]["run_id"] = "previous-run"
        self.assertEqual(self.run_scenario(record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(None)["verdict"], "NEOVĚŘENO")

    def test_production_and_inline_verdicts_are_rejected(self):
        for environment, options, error in (
            ("production", {}, "requires environment test"),
            ("test", {"observations": {"C1": {"actual": True}}}, "fixed criteria"),
        ):
            with self.subTest(environment=environment), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, {**SCOPE, "environment": environment}, {
                        "scenarios": {SCENARIO: {"consent": CONFIG, **options}}, "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))


def submission_trace(status):
    proof = trace()
    return {
        "context": {**proof["context"], "scenario_id": SUBMISSION},
        "submitted_choice": proof["submitted_choice"],
        "http_submission": {"requests_sent": 1, "http_status": status,
                            "correlation_id": CONFIG["correlation_id"]},
    }


def backend_trace():
    proof = trace()
    proof["context"]["scenario_id"] = BACKEND
    del proof["submitted_choice"]
    return proof


class SplitConsentTests(TestCase):
    def test_backend_read_runs_only_after_successful_submission(self):
        scope = {**SCOPE, "primary_url": "https://test.shop.example/", "allowed_hosts": ["test.shop.example"]}
        endpoint = scope["primary_url"] + "backend-proof?mode=test"
        for status, verdict in ((204, "SPLNĚNO"), (409, "NESPLNĚNO"), (None, "NEOVĚŘENO")):
            with self.subTest(status=status), TemporaryDirectory() as root, Coordinator() as queue:
                digest = put_blob(root, json.dumps(submission_trace(status)).encode())
                # Put the backend first in the profile to verify that the planner orders the dependency.
                plan = enqueue_profile(queue, scope, {"finalize_report": True, "scenarios": {
                    BACKEND: {"consent": {**CONFIG, "backend_evidence_url": endpoint}},
                    SUBMISSION: {"consent": {"subject_id": CONFIG["subject_id"],
                                             "correlation_id": CONFIG["correlation_id"], "evidence_sha256": digest}},
                }})

                def backend(network_scope, url, kinds, **options):
                    self.assertEqual(queue.get_job(plan["jobs"][SUBMISSION])["verdict"], "SPLNĚNO")
                    self.assertEqual(network_scope["allowed_hosts"], ["test.shop.example"])
                    self.assertEqual(kinds, ("file",))
                    self.assertIs(options["follow_redirects"], False)
                    parts = urlsplit(url)
                    self.assertEqual(parts.path, "/backend-proof")
                    self.assertEqual(parse_qs(parts.query), {
                        "mode": ["test"], "run_id": [SCOPE["run_id"]], "site_id": [SCOPE["site_id"]],
                        "subject_id": [CONFIG["subject_id"]], "correlation_id": [CONFIG["correlation_id"]],
                    })
                    return {"file": json.dumps(backend_trace()).encode()}

                with patch("core.web_audit.consent.http_collect", side_effect=backend) as read:
                    first = queue.claim("local")
                    self.assertEqual(first["id"], plan["jobs"][SUBMISSION])
                    self.assertTrue(handle_job(queue, first, artifact_root=root, collect=None))
                    read.assert_not_called()
                    while job := queue.claim("local"):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
                    result = catalogue_results(queue, plan["jobs"])
                    self.assertEqual(result[SUBMISSION]["verdict"], verdict)
                    if status == 204:
                        read.assert_called_once()
                        self.assertEqual(result[BACKEND]["verdict"], "SPLNĚNO")
                    else:
                        read.assert_not_called()
                        self.assertEqual(result[BACKEND]["state"], "blocked")
                        self.assertEqual(result[BACKEND]["blocked_by"],
                                         {"job_id": plan["jobs"][SUBMISSION], "verdict": verdict})
                        report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
                        saved = json.loads((Path(root) / report["path"]).read_text())
                        self.assertEqual(saved["tests"][BACKEND]["blocked_by"], result[BACKEND]["blocked_by"])

    def test_submission_can_run_with_only_http_evidence(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            digest = put_blob(root, json.dumps(submission_trace(200)).encode())
            plan = enqueue_profile(queue, SCOPE, {"scenarios": {SUBMISSION: {"consent": {
                "subject_id": CONFIG["subject_id"], "correlation_id": CONFIG["correlation_id"],
                "evidence_sha256": digest,
            }}}})
            self.assertTrue(handle_job(queue, queue.claim("local"), artifact_root=root, collect=None))
            self.assertEqual(catalogue_results(queue, plan["jobs"])[SUBMISSION]["verdict"], "SPLNĚNO")

    def test_pinned_server_evidence_also_requires_matching_submission(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            sent = put_blob(root, json.dumps(submission_trace(200)).encode())
            server = put_blob(root, json.dumps(backend_trace()).encode())
            plan = enqueue_profile(queue, SCOPE, {"scenarios": {
                SUBMISSION: {"consent": {"subject_id": CONFIG["subject_id"],
                                         "correlation_id": CONFIG["correlation_id"], "evidence_sha256": sent}},
                BACKEND: {"consent": {**CONFIG, "evidence_sha256": server}},
            }})
            with patch("core.web_audit.consent.http_collect") as read:
                while job := queue.claim("local"):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
                read.assert_not_called()
            self.assertEqual(catalogue_results(queue, plan["jobs"])[BACKEND]["verdict"], "SPLNĚNO")

    def test_missing_or_unrelated_submission_and_outside_endpoint_are_rejected(self):
        scope = {**SCOPE, "allowed_hosts": ["test.shop.example"]}
        pair = {SUBMISSION: {"consent": {"subject_id": CONFIG["subject_id"],
                                         "correlation_id": CONFIG["correlation_id"]}}}
        for configs, error in (
            ({BACKEND: {"consent": CONFIG}}, "requires WEB-CONSENT-03"),
            ({**pair, BACKEND: {"consent": {**CONFIG, "correlation_id": "unrelated"}}}, "same subject and correlation"),
            ({**pair, BACKEND: {"consent": {**CONFIG, "backend_evidence_url": "https://outside.example/"}}},
             "outside capture scope"),
        ):
            with self.subTest(error=error), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, scope, {"scenarios": configs, "notify": True})
                self.assertIsNone(queue.claim("local"))


PRECHECK_OPTIONS = {
    "banner_selector": "#cmp", "accept_selector": "#accept", "reject_selector": "#reject",
    "measurement_cookie_prefixes": ["metric_"], "necessary_cookie_names": ["metric_session"],
    "observation_ms": 300,
}


class ConsentSite(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "metric_session=never-save-this-value; Path=/")
        if self.server.tracking:
            self.send_header("Set-Cookie", "metric_visitor=never-save-this-value; Path=/")
        self.end_headers()
        if self.server.banner:
            self.wfile.write(b'<section id="cmp"><button id="accept">Accept</button>'
                             b'<button id="reject">Reject</button></section>')
        else:
            self.wfile.write(b"<main>Welcome</main>")

    def log_message(self, *_):
        pass


@contextmanager
def consent_site(*, tracking, banner):
    with ThreadingHTTPServer(("127.0.0.1", 0), ConsentSite) as site:
        site.tracking, site.banner = tracking, banner
        worker = Thread(target=site.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{site.server_port}/"
        finally:
            site.shutdown()
            worker.join()


def gated_profile(root, base, *, status=200):
    submitted = put_blob(root, json.dumps(submission_trace(status)).encode())
    legacy = put_blob(root, json.dumps(trace()).encode())
    return {
        "finalize_report": True, "consent_precheck": PRECHECK_OPTIONS,
        "scenarios": {
            BROWSER: {
                "applicable": {key: {"operator": "eq", "expected": True} for key in ("C1", "C2")},
                "interaction": {"action": "reject_consent", "expected": {
                    "reject_selector": "#reject", "rejected_state_selector": "#rejected",
                    "measurement_cookie_prefixes": ["metric_"],
                }},
            },
            SCENARIO: {"consent": {**CONFIG, "evidence_sha256": legacy}},
            BACKEND: {"consent": {**CONFIG, "backend_evidence_url": base + "server-proof"}},
            SUBMISSION: {"consent": {"subject_id": CONFIG["subject_id"],
                                     "correlation_id": CONFIG["correlation_id"], "evidence_sha256": submitted}},
        },
    }


class ConsentPrecheckTests(TestCase):
    def run_gated_profile(self, base, root, queue, *, status=200, staged=False):
        scope = {**SCOPE, "primary_url": base, "allowed_hosts": ["127.0.0.1"],
                 "allowed_ports": [urlsplit(base).port]}
        profile = gated_profile(root, base, status=status)
        if staged:
            profile["preflight"] = {
                "website_type": "shop", "sitemaps": [], "features": {"commerce": False},
                "confirmed_variants": {"languages": ["cs"]},
            }
        run = enqueue_profile(queue, scope, profile, artifact_root=root)
        with patch("core.web_audit.worker.collect_consent", return_value={}) as browser, patch(
            "core.web_audit.consent.http_collect", return_value={"file": json.dumps(backend_trace()).encode()},
        ) as backend, patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
            while job := queue.claim("local"):
                self.assertTrue(handle(queue, job))
        if staged:
            run = json.loads(queue.get_job(run["plan_job_id"])["artifact"])
        outcomes = catalogue_results(queue, run["jobs"])
        report_job = json.loads(queue.get_job(run["report_job_id"])["artifact"])
        report = json.loads((Path(root) / report_job["path"]).read_text())
        self.assertIn(PRECHECK, report["tests"])
        return run, outcomes, browser.call_count, backend.call_count

    def test_browser_finds_measurement_cookies_without_banner_and_skips_consent_chain(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as runtime:
            try:
                engine = runtime.chromium.launch(timeout=8000)
            except Error as error:
                if "Executable doesn't exist" in str(error) or "error while loading shared libraries" in str(error):
                    self.skipTest("Chromium or its runtime libraries are unavailable")
                raise
            engine.close()

        for tracking, banner in ((True, False), (False, False), (True, True)):
            with self.subTest(tracking=tracking, banner=banner), consent_site(tracking=tracking, banner=banner) as base:
                with TemporaryDirectory() as root, Coordinator() as queue:
                    run, outcomes, browser_calls, backend_calls = self.run_gated_profile(base, root, queue)
                    precheck = outcomes[PRECHECK]["result"]["criteria"][0]
                    self.assertIn("metric_session", precheck["coverage"]["cookie_names"])
                    self.assertEqual(precheck["coverage"]["measurement_cookies"], ["metric_visitor"] if tracking else [])
                    if tracking and not banner:
                        self.assertEqual(outcomes[PRECHECK]["verdict"], "NESPLNĚNO")
                        self.assertEqual((browser_calls, backend_calls), (0, 0))
                        for identity in (BROWSER, SCENARIO, SUBMISSION, BACKEND):
                            self.assertEqual(outcomes[identity]["execution_status"], "PŘESKOČENO")
                            self.assertEqual(outcomes[identity]["result"]["reason"], PRECHECK_REASON)
                            self.assertEqual(outcomes[identity]["blocked_by"],
                                             {"job_id": run["jobs"][PRECHECK], "verdict": "NESPLNĚNO"})
                    else:
                        self.assertEqual(outcomes[PRECHECK]["verdict"], "SPLNĚNO")
                        self.assertEqual((browser_calls, backend_calls), (1, 1))
                        self.assertEqual(outcomes[BACKEND]["verdict"], "SPLNĚNO")
                    for path in (Path(root) / "artifacts").iterdir():
                        # Raw HTML capture stores markup, and browser proof stores only cookie names.
                        self.assertNotIn(b"never-save-this-value", path.read_bytes())

    def test_unknown_precheck_does_not_skip_sender_or_override_backend_dependency(self):
        with consent_site(tracking=False, banner=False) as base, TemporaryDirectory() as root, Coordinator() as queue:
            with patch("core.web_audit.worker.collect_precheck", return_value={}):
                run, outcomes, browser_calls, backend_calls = self.run_gated_profile(base, root, queue, status=409, staged=True)
            self.assertEqual(outcomes[PRECHECK]["verdict"], "NEOVĚŘENO")
            self.assertEqual(outcomes[SUBMISSION]["verdict"], "NESPLNĚNO")
            self.assertEqual((browser_calls, backend_calls), (1, 0))
            self.assertEqual(outcomes[BACKEND]["blocked_by"],
                             {"job_id": run["jobs"][SUBMISSION], "verdict": "NESPLNĚNO"})
