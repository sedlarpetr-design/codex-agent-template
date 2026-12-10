from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from core.coordinator import Coordinator
from core.storage import StorageConfig
from core.web_audit.journeys import CONTACT_FORM_RECEIPT, CONTACT_FORM_WEB, isolated_form_submission
from core.web_audit.profile import enqueue_profile
from core.web_audit.worker import handle
from core.web_audit.workflow import catalogue_results, handle_job


SCENARIO = "WEB-FORM-03"
CORRELATION = "contact-fixture"


def scope(url, run):
    return {"site_id": "fixture", "run_id": run, "environment": "test", "primary_url": url,
            "allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port]}


def profile(url):
    return {"scenarios": {SCENARIO: {
        "url": url + "form", "applicable": {
            key: {"operator": "eq", "expected": True} for key in ("C1", "C2")
        },
        "profile_context": {"authorized_test_form": True, "isolated_recipient": True,
                            "correlation_id": CORRELATION},
        "interaction": {"action": "isolated_form_submission", "expected": {
            "post_url": url + "post", "receipt_url": url + "receipt",
            "correlation_selector": "#correlation", "submit_selector": "#submit",
            "confirmation_selector": "#confirmation", "confirmation_text": "Received",
        }},
    }}, "finalize_report": True}


def split_profile(url):
    settings = profile(url)
    web = settings["scenarios"][SCENARIO]
    settings["scenarios"] = {
        CONTACT_FORM_RECEIPT: {"applicable": {"C1": {"operator": "eq", "expected": True}}},
        CONTACT_FORM_WEB: web,
    }
    return settings


class Site(BaseHTTPRequestHandler):
    def respond(self, data, content_type="text/html", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == "/form" and self.server.form_available:
            self.respond(b'<form method="post" action="/post"><input id="correlation" name="correlation_id">'
                         b'<button id="submit" type="submit">Send</button></form>')
        elif path.path == "/receipt":
            self.server.receipt_reads += 1
            if self.server.redirect_receipt:
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return
            correlation = parse_qs(path.query)["correlation_id"][0]
            self.respond(json.dumps({"correlation_id": correlation,
                                     "count": self.server.receipts.count(correlation),
                                     "private": "do-not-store"}).encode(), "application/json")
        else:
            if path.path == "/elsewhere":
                self.server.unapproved_gets += 1
            self.respond(b"", status=404)

    def do_POST(self):
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.server.receipts.append(fields["correlation_id"][0])
        body = b'<p id="confirmation">Received</p>' if self.server.confirmation_visible else b"<p></p>"
        self.respond(body)

    def log_message(self, *_):
        pass


@contextmanager
def fixture():
    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        site.receipts = []
        site.form_available = True
        site.confirmation_visible = True
        site.redirect_receipt = False
        site.receipt_reads = 0
        site.unapproved_gets = 0
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield site, f"http://127.0.0.1:{site.server_port}/"
        finally:
            site.shutdown()
            thread.join()


def drain(queue):
    while job := queue.claim("fixture"):
        assert handle(queue, job)


class ContactFormTests(TestCase):
    def test_split_receipt_runs_after_interrupted_reserved_attempt_in_same_run(self):
        for count, verdict in ((0, "NEOVĚŘENO"), (1, "SPLNĚNO"), (2, "NESPLNĚNO")):
            with self.subTest(count=count), fixture() as (site, url), TemporaryDirectory() as root:
                with Coordinator() as queue, patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                    plan = enqueue_profile(queue, scope(url, "interrupted"), split_profile(url))
                    self.assertTrue(handle(queue, queue.claim("fixture")))
                    job = queue.claim("fixture")

                    def interrupt_after_reservation(*_args):
                        site.receipts.extend([CORRELATION] * count)
                        raise RuntimeError("interrupted")

                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        handle_job(queue, job, artifact_root=root, collect=None, interact=interrupt_after_reservation)
                    self.assertIsNone(queue.claim("fixture"))
                    self.assertEqual(site.receipt_reads, 0)
                    queue.db.execute("UPDATE job SET lease_until=0 WHERE id=?", (job["id"],))
                    self.assertTrue(queue.recover(job["id"], job["token"], stopped=True, safe_to_retry=True))
                    self.assertEqual(queue.get_job(job["id"])["state"], "blocked")
                    drain(queue)
                    results = catalogue_results(queue, plan["jobs"])
                    self.assertEqual(results[CONTACT_FORM_WEB]["verdict"], "NEOVĚŘENO")
                    receipt = results[CONTACT_FORM_RECEIPT]
                    self.assertEqual(receipt["verdict"], verdict, receipt)
                    self.assertEqual(receipt["result"]["form_submission"]["mode"], "receipt_only")
                    self.assertEqual(site.receipt_reads, 1)

    def test_split_receipt_requires_web_scenario_and_durable_reservation(self):
        with fixture() as (site, url), TemporaryDirectory() as root, Coordinator() as queue:
            with self.assertRaisesRegex(ValueError, "requires WEB-FORM-05"):
                enqueue_profile(queue, scope(url, "missing"), {"scenarios": {
                    CONTACT_FORM_RECEIPT: split_profile(url)["scenarios"][CONTACT_FORM_RECEIPT],
                }})
            self.assertIsNone(queue.claim("fixture"))
            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                plan = enqueue_profile(queue, scope(url, "failed_capture"), split_profile(url))
                capture = queue.claim("fixture")
                self.assertEqual(capture["id"], plan["capture_id"])
                self.assertTrue(queue.finish(capture["id"], capture["token"], {"retry_class": "none"},
                                             verdict="NEOVĚŘENO"))
                drain(queue)
            receipt = catalogue_results(queue, plan["jobs"])[CONTACT_FORM_RECEIPT]
            self.assertEqual(receipt["verdict"], "NEOVĚŘENO")
            self.assertEqual(receipt["result"]["form_submission"]["status"], "no_recorded_attempt")
            self.assertEqual(site.receipt_reads, 0)

    def test_interrupted_attempt_remains_reserved_after_recovery_archive_and_reopen(self):
        with fixture() as (site, url), TemporaryDirectory() as root, patch.dict(
            "os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root},
        ):
            db = Path(root) / "queue.sqlite"
            archive = Path(root) / "archive.sqlite"
            storage = StorageConfig(archive_enabled=True)
            with Coordinator(db, archive_path=archive, storage_config=storage) as queue:
                first = enqueue_profile(queue, scope(url, "first"), profile(url))
                self.assertTrue(handle(queue, queue.claim("fixture")))
                job = queue.claim("fixture")
                self.assertEqual(json.loads(job["payload"])["kind"], "web_interaction")
                self.assertIsNone(queue.reserve_web_form_submission(job["id"], "expired", "fixture", CORRELATION))

                def gone_after_receipt(_descriptor, _manifest):
                    site.receipts.append(CORRELATION)
                    raise RuntimeError("interrupted after receiver accepted")

                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    handle_job(queue, job, artifact_root=root, collect=None, interact=gone_after_receipt)
                queue.db.execute("UPDATE job SET lease_until=0 WHERE id=?", (job["id"],))
                self.assertTrue(queue.recover(job["id"], job["token"], stopped=True, safe_to_retry=True))
                self.assertEqual(queue.get_job(job["id"])["state"], "blocked")
                drain(queue)
                result = catalogue_results(queue, first["jobs"])[SCENARIO]
                self.assertEqual(result["form_submission"]["status"], "outcome_unknown")
                self.assertGreater(queue.archive_expired(retention_days=0, now_ts=time.time() + 1)["jobs_moved"], 0)
                self.assertIsNone(queue.get_job(job["id"]))

            site.form_available = False
            with Coordinator(db, archive_path=archive, storage_config=storage) as queue, patch(
                "core.web_audit.journeys.browser_collect",
            ) as browser:
                later = enqueue_profile(queue, scope(url, "later"), profile(url))
                drain(queue)
                browser.assert_not_called()
                result = catalogue_results(queue, later["jobs"])[SCENARIO]["result"]
                self.assertEqual([row["verdict"] for row in result["criteria"]], ["NEOVĚŘENO", "SPLNĚNO"])
                self.assertEqual(result["form_submission"],
                                 {"mode": "receipt_only", "status": "receipt_verified", "correlation_id": CORRELATION})
                report = json.loads(queue.get_job(later["report_job_id"])["artifact"])
                saved = json.loads((Path(root) / report["path"]).read_text())
                self.assertEqual(saved["tests"][SCENARIO]["result"]["form_submission"], result["form_submission"])
            self.assertEqual(site.receipts, [CORRELATION])

    def test_existing_receipt_prevents_a_post_and_receipt_lookup_does_not_follow_redirects(self):
        with fixture() as (site, url), TemporaryDirectory() as root, patch(
            "core.web_audit.journeys.browser_collect",
        ) as browser:
            settings = profile(url)["scenarios"][SCENARIO]
            descriptor = {**settings["interaction"], "profile_context": settings["profile_context"],
                          "url": settings["url"]}
            site.receipts.append(CORRELATION)
            result = isolated_form_submission(descriptor, scope(url, "existing-receipt"), root)
            self.assertEqual(list(result), ["C2"])
            self.assertTrue(result["C2"]["actual"])
            site.redirect_receipt = True
            result = isolated_form_submission({**descriptor, "receipt_only": True}, scope(url, "redirect"), root)
            self.assertEqual(result, {})
            browser.assert_not_called()
            self.assertEqual(site.unapproved_gets, 0)
            self.assertTrue(all(b"do-not-store" not in path.read_bytes()
                                for path in (Path(root) / "artifacts").iterdir()))

    def test_lost_visual_confirmation_recovers_receipt_without_sending_again(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as runtime:
            try:
                browser = runtime.chromium.launch(timeout=8000)
            except Error as error:
                if "Executable doesn't exist" in str(error) or "error while loading shared libraries" in str(error):
                    self.skipTest("Chromium or its runtime libraries are unavailable")
                raise
            browser.close()
        for visible, split in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(visible=visible, split=split), fixture() as (site, url), TemporaryDirectory() as root, Coordinator() as queue:
                site.confirmation_visible = visible
                with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                    build_profile = split_profile if split else profile
                    web_scenario = CONTACT_FORM_WEB if split else SCENARIO
                    receipt_scenario = CONTACT_FORM_RECEIPT if split else SCENARIO
                    first = enqueue_profile(queue, scope(url, "first"), build_profile(url))
                    drain(queue)
                    results = catalogue_results(queue, first["jobs"])
                    result = results[web_scenario]["result"]
                    self.assertEqual([row["verdict"] for row in result["criteria"]],
                                     ["SPLNĚNO" if visible else "NEOVĚŘENO", "SPLNĚNO"])
                    self.assertEqual(results[receipt_scenario]["result"]["form_submission"]["status"], "receipt_verified")
                    with patch("core.web_audit.journeys.browser_collect") as browser:
                        later = enqueue_profile(queue, scope(url, "receipt-only"), build_profile(url))
                        drain(queue)
                        browser.assert_not_called()
                    result = catalogue_results(queue, later["jobs"])[receipt_scenario]["result"]
                    self.assertEqual(result["form_submission"]["mode"], "receipt_only")
                    self.assertEqual(site.receipts, [CORRELATION])
                    self.assertTrue(all(b"do-not-store" not in file.read_bytes()
                                        for file in (Path(root) / "artifacts").iterdir()))
