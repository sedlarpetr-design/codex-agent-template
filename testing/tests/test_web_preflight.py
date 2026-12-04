"""Internal acceptance for preflight, language routing and run notifications."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.web_audit.capture import KINDS, read_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.scenarios import load_inventory
from core.web_audit.worker import handle
from core.web_audit.transport import http_collect
from core.web_audit.workflow import catalogue_results, read_snapshot


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/auto/" and self.headers.get("Accept-Language") in {"en-GB", "en-US"}:
            self.send_response(302)
            self.send_header("Location", "/en/contact/")
            self.end_headers()
            return
        titles = {"/cs/kontakt/": ("cs", "Kontakt"), "/en/contact/": ("en", "Contact")}
        if self.path not in titles:
            self.send_error(404)
            return
        lang, title = titles[self.path]
        body = (f'<html lang="{lang}"><head><title>{title}</title>'
                '<link rel="alternate" hreflang="cs" href="/cs/kontakt/">'
                '<link rel="alternate" hreflang="en-GB" href="/en/contact/">'
                '<meta name="description" content="Fixture"></head>'
                f'<main><h1>{title}</h1><h2>Fixture</h2></main></html>').encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@contextmanager
def site():
    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", server.server_port
        finally:
            server.shutdown()
            thread.join()


class PreflightTests(TestCase):
    def test_inventory_metadata(self):
        inventory = load_inventory()
        self.assertEqual(len(inventory), 60)
        self.assertEqual(sum(row.get("kind") == "support" for row in inventory.values()), 2)
        for identity, row in inventory.items():
            with self.subTest(identity=identity):
                meta = row["preflight"]
                self.assertTrue(all(meta[field] for field in ("applies_to", "evidence", "settings")))
                self.assertLessEqual(set(meta["capture_kinds"]), KINDS)
                dependencies = set(meta["dependencies"])
                for refs in meta.get("conditional_dependencies", {}).values():
                    dependencies.update(refs)
                self.assertLessEqual(dependencies, inventory.keys() - {identity})
                self.assertIn(meta["url_scope"], {"configured", "mapped", "language_pairs"})

    def test_browser_failure_is_isolated(self):
        from playwright.sync_api import Error
        from core.web_audit.language_switches import _switch_directions

        with patch("core.web_audit.language_switches._switch_direction",
                   side_effect=[Error("Browser fixture failed"), {"state": "SPLNĚNO"}]):
            outcomes = json.loads(_switch_directions(None, "", {"en": {}, "sk": {}}, {}, "main")["language_switches"])
        self.assertEqual(outcomes["en"]["error_type"], "Error")
        self.assertEqual(outcomes["en"]["detail"], "Browser fixture failed")
        self.assertEqual(outcomes["sk"]["state"], "SPLNĚNO")

    def test_local_setup_restart_and_optional_report(self):
        for finalize in (False, True):
            with self.subTest(finalize=finalize), site() as (base, port), TemporaryDirectory() as root:
                db = Path(root) / "queue.sqlite"
                scope = {"run_id": "preflight", "site_id": "fixture", "environment": "test",
                         "allowed_hosts": ["127.0.0.1"], "allowed_ports": [port],
                         "primary_url": base + "/cs/kontakt/", "content_languages": ["cs", "en", "sk"]}
                selected = ("UX-LANG-02A", "UX-LANG-02B", "UX-LANG-02C")
                config = {"preflight": {"website_type": "presentation", "sitemaps": []},
                          "notify": True, "finalize_report": finalize, "scenarios": {
                              identity: {"applicable": {"C1": {"operator": "eq", "expected": True}}}
                              for identity in selected}}
                events = []

                def notify(_run_id, status, _summary, report_path):
                    if report_path:
                        self.assertTrue((Path(root) / report_path).is_file())
                    events.append((status, bool(report_path)))
                    return {"sent": True, "reason": "fixture"}

                with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                    "notifier.send_run_notification", side_effect=notify,
                ):
                    with Coordinator(db) as queue:
                        run = enqueue_profile(queue, scope, config, artifact_root=root)
                        self.assertTrue(handle(queue, queue.claim("start")))
                        self.assertEqual(events, [("START", False)])
                    with Coordinator(db) as queue:
                        while job := queue.claim("resume"):
                            self.assertTrue(handle(queue, job))
                        completed = json.loads(queue.get_job(run["plan_job_id"])["artifact"])
                        run = {**run, **completed}
                        snapshot = read_snapshot(queue, run["capture_id"])
                        outcomes = catalogue_results(queue, run["jobs"])
                self.assertEqual(snapshot["scope"]["setup_ref"], run["setup_ref"])
                setup = json.loads(read_blob(root, run["setup_ref"]))
                self.assertEqual(setup["language_dictionary"]["en"]["hreflang"], ["en-gb"])
                self.assertEqual(setup["language_dictionary"]["en"]["html_lang"], ["en"])
                self.assertEqual(len(snapshot["requested"]), 2)
                self.assertEqual(events[-1], ("INCOMPLETE", finalize))
                self.assertEqual(outcomes["UX-LANG-02A"]["verdict"], "NESPLNĚNO")
                report_ref = outcomes["UX-LANG-02A"]["result"]["report_ref"]
                checks = [json.loads(row) for row in read_blob(root, report_ref.split("/")[-1]).splitlines()]
                self.assertTrue(any(row["target_language"] == "en-gb" and row["verdict"] == "SPLNĚNO"
                                    for row in checks))
                self.assertTrue(any(row["target_language"] == "sk" and row["verdict"] == "NESPLNĚNO"
                                    for row in checks))
                self.assertTrue(outcomes["UX-LANG-02C"]["items"]["total"])


    def test_missing_dom_does_not_stop_html_and_report_error_sends_notification(self):
        with site() as (base, port), TemporaryDirectory() as root, Coordinator() as queue:
            scope = {"run_id": "missing", "site_id": "fixture", "environment": "test",
                     "allowed_hosts": ["127.0.0.1"], "allowed_ports": [port],
                     "primary_url": base + "/cs/kontakt/"}
            selection = {
                "SEO-TECH-03": {"applicable": {
                    "C1": {"operator": "eq", "expected": True},
                    "C2": {"operator": "eq", "expected": True}},
                    "measurements": {"C1": {"measurement": "rendered_dom.selector_count", "selector": "main"}}},
                "WEB-FORM-04": {"applicable": {"C1": {"operator": "eq", "expected": True}}},
                "SEO-CONTENT-02": {"applicable": {"C1": {"operator": "eq", "expected": "Kontakt Fixture"}},
                                   "measurements": {"C1": {"measurement": "html.main_text"}}},
            }
            config = {"scenarios": selection, "preflight": {"website_type": "presentation", "sitemaps": [], "features": {"form": False}},
                      "notify": True, "finalize_report": True}
            run = enqueue_profile(queue, scope, config, artifact_root=root)
            (Path(root) / "reports").write_text("cannot create report directory", encoding="utf-8")

            def collect_without_dom(scope, url, _profile, kinds):
                return http_collect(scope, url, set(kinds) - {"rendered_dom"})

            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.worker.collect", side_effect=collect_without_dom,
            ), patch("notifier.send_run_notification", return_value={"sent": True}) as sender:
                while job := queue.claim("worker"):
                    self.assertTrue(handle(queue, job))
            calls = sender.call_args_list
            self.assertEqual([call.args[1] for call in calls], ["START", "ERROR"])
            self.assertEqual(calls[-1].args[2]["report"], "report_write_failed")
            self.assertIsNone(calls[-1].args[3])
            notification = queue.get_job(f"{scope['run_id']}-web-notify-end")
            self.assertEqual(notification["verdict"], "SPLNĚNO")
            outcome = json.loads(notification["artifact"])
            self.assertTrue(outcome["sent"])
            self.assertEqual(outcome["status"], "ERROR")
            completed = json.loads(queue.get_job(run["plan_job_id"])["artifact"])
            run = {**run, **completed}
            snapshot = read_snapshot(queue, run["capture_id"])
            source_request = next(row for row in snapshot["requested"] if row["url"] == scope["primary_url"])
            self.assertEqual(source_request["kinds"], ["html", "rendered_dom"])
            tests = catalogue_results(queue, run["jobs"])
            self.assertEqual(tests["SEO-TECH-03"]["verdict"], "NEOVĚŘENO")
            self.assertEqual(tests["SEO-TECH-03"]["result"]["preflight"][0]["missing"],
                             {"rendered_dom": "capture_missing"})
            self.assertEqual(tests["SEO-CONTENT-02"]["verdict"], "SPLNĚNO")
            self.assertEqual(tests["WEB-FORM-04"]["result"]["preflight"],
                             [{"state": "not_applicable", "reason": "feature_disabled:form"}])

    def test_setup_storage_failure_sends_error(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            scope = {"run_id": "failed-setup", "site_id": "fixture", "environment": "test",
                     "allowed_hosts": ["fixture.invalid"], "primary_url": "https://fixture.invalid/",
                     "content_languages": ["cs", "en"]}
            config = {"preflight": {"website_type": "presentation", "sitemaps": []},
                      "scenarios": {"UX-LANG-02A": {"applicable": {
                          "C1": {"operator": "eq", "expected": True},
                      }}}, "notify": True}
            run = enqueue_profile(queue, scope, config, artifact_root=root)
            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.profile.http_collect", side_effect=AssertionError("setup must stay offline"),
            ), patch("core.web_audit.profile.save_setup", side_effect=OSError), patch(
                "notifier.send_run_notification", return_value={"sent": True},
            ) as sender:
                while job := queue.claim("worker"):
                    self.assertTrue(handle(queue, job))
            self.assertEqual([call.args[1] for call in sender.call_args_list], ["START", "ERROR"])
            self.assertEqual(sender.call_args.args[2]["setup"], "setup_failed")
            self.assertIsNone(sender.call_args.args[3])
            self.assertIsNone(queue.get_job(run["setup_job_id"])["verdict"])

    def test_mapping_error_limit_is_reported_in_end_notification(self):
        from core.web_audit.discovery import MappingErrorLimit

        with TemporaryDirectory() as root, Coordinator() as queue:
            scope = {"run_id": "mapping-error-limit", "site_id": "fixture", "environment": "test",
                     "allowed_hosts": ["fixture.invalid"], "primary_url": "https://fixture.invalid/",
                     "content_languages": ["cs", "en"]}
            config = {"preflight": {"website_type": "presentation", "sitemaps": []},
                      "scenarios": {"UX-LANG-02A": {"applicable": {
                          "C1": {"operator": "eq", "expected": True},
                      }}}, "notify": True}
            run = enqueue_profile(queue, scope, config, artifact_root=root)
            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.profile.prepare",
                side_effect=MappingErrorLimit(2, 2, "html_parser_rejected"),
            ), patch("notifier.send_run_notification", return_value={"sent": True}) as sender:
                while job := queue.claim("worker"):
                    self.assertTrue(handle(queue, job))
            self.assertEqual([call.args[1] for call in sender.call_args_list], ["START", "ERROR"])
            summary = sender.call_args.args[2]
            self.assertEqual(
                {key: summary[key] for key in ("scenarios", "map", "code", "error_count", "error_limit", "last_reason")},
                {"scenarios": 0, "map": "map_failed", "code": "mapping_error_limit",
                 "error_count": 2, "error_limit": 2, "last_reason": "html_parser_rejected"},
            )
            self.assertEqual(summary["job_id"], run["map_job_id"])
            self.assertEqual(summary["role"], "koordinator")
            self.assertIsNone(queue.get_job(run["map_job_id"])["verdict"])
            self.assertEqual(queue.get_job(run["setup_job_id"])["verdict"], "SPLNĚNO")

    def test_auto_language_uses_explicit_preferences(self):
        from core.web_audit.journeys import language_switch

        with site() as (base, port), TemporaryDirectory() as root:
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [port]}
            with patch("core.web_audit.journeys.browser_collect", return_value={
                "journey": b'{"direction": true, "equivalent": true}',
            }) as browser:
                for locale in ("en-GB", "en-US"):
                    descriptor = {"profile": "default", "url": base + "/auto/", "expected": {
                        "auto_locale": locale, "target_url": base + "/en/contact/",
                        "target_lang": "en", "identity_selector": "main",
                    }}
                    result = language_switch(descriptor, scope, root)
                    self.assertTrue(result["C1"]["actual"])
                    self.assertEqual(browser.call_args.args[1], base + "/en/contact/")
                    self.assertEqual(browser.call_args.kwargs["locale"], locale)


    def test_setup_retry_reuses_checkpoint_and_registered_jobs(self):
        with site() as (base, port), TemporaryDirectory() as root, Coordinator() as queue:
            scope = {"run_id": "retry", "site_id": "fixture", "environment": "test",
                     "allowed_hosts": ["127.0.0.1"], "allowed_ports": [port],
                     "primary_url": base + "/cs/kontakt/", "content_languages": ["cs", "en"]}
            config = {"scenarios": {"UX-LANG-02A": {"applicable": {
                "C1": {"operator": "eq", "expected": True},
            }}}, "preflight": {"website_type": "presentation", "sitemaps": []}, "finalize_report": True}
            run = enqueue_profile(queue, scope, config, artifact_root=root)
            setup = queue.claim("interrupted-worker")
            self.assertEqual(setup["id"], run["setup_job_id"])
            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                with patch.object(queue, "finish", return_value=False):
                    self.assertFalse(handle(queue, setup))
                self.assertIsNone(queue.claim("capture-before-setup"))
                with patch("core.coordinator.time.time", return_value=setup["lease_until"] + 3):
                    self.assertTrue(queue.recover(setup["id"], setup["token"], stopped=True, safe_to_retry=True))
                with patch("core.coordinator.time.time", return_value=setup["lease_until"] + 70), patch(
                    "core.web_audit.profile.prepare", side_effect=AssertionError("setup must not recrawl"),
                ):
                    resumed = queue.claim("replacement-worker")
                    self.assertEqual(resumed["id"], setup["id"])
                    self.assertTrue(handle(queue, resumed))
                    self.assertEqual(queue.get_job(setup["id"])["verdict"], "SPLNĚNO")
                while job := queue.claim("worker"):
                    self.assertTrue(handle(queue, job))
            self.assertEqual(catalogue_results(queue, run["jobs"])["UX-LANG-02A"]["verdict"], "SPLNĚNO")

    def test_regions_preserve_distinct_targets_and_required_missing_variant(self):
        from core.web_audit.preflight import language_inventory

        base = "https://fixture.invalid/"
        inventory = [{"url": base, "html_lang": "cs", "alternates": [
            {"language": "en-GB", "url": base + "gb/"},
            {"language": "en-US", "url": base + "us/"},
        ]}]
        _, pairs = language_inventory({"allowed_hosts": ["fixture.invalid"]}, inventory, ["cs", "en"], ["en-CA"])
        self.assertEqual({pair["target_hreflang"]: pair["target_url"] for pair in pairs},
                         {"en-gb": base + "gb/", "en-us": base + "us/", "en-ca": None})
        missing = next(pair for pair in pairs if pair["target_hreflang"] == "en-ca")
        self.assertEqual(missing["mapping_issue"], "missing_target")
        self.assertEqual(missing["target_required_locale"], "en-ca")

    def test_setup_is_offline_and_mapping_and_capture_resume_by_url(self):
        from core.web_audit.workflow import handle_job

        base = "https://fixture.invalid"
        source, target = base + "/cs/", base + "/en/"
        scope = {"run_id": "stages", "site_id": "fixture", "environment": "test",
                 "allowed_hosts": ["fixture.invalid"], "primary_url": source,
                 "content_languages": ["cs", "en"]}
        profile = {"preflight": {"website_type": "presentation", "sitemaps": []},
                   "scenarios": {"UX-LANG-02A": {"applicable": {
                       "C1": {"operator": "eq", "expected": True},
                   }}}, "finalize_report": True}

        def response(_scope, url, kinds):
            language, alternate, peer = ("cs", "en", target) if url == source else ("en", "cs", source)
            html = (f'<html lang="{language}"><head><link rel="alternate" hreflang="{alternate}" href="{peer}">'
                    f'</head><main>{language}</main></html>').encode()
            return {kind: (html if kind == "html" else json.dumps(
                {"status": 200, "final_url": url, "headers": {"content-type": "text/html"}},
            ).encode()) for kind in kinds}

        def retry(queue, job):
            queue.db.execute("UPDATE job SET lease_until=0 WHERE id=?", (job["id"],))
            self.assertTrue(queue.recover(job["id"], job["token"], stopped=True, safe_to_retry=True))
            queue.db.execute("UPDATE job SET ready_at=0 WHERE id=?", (job["id"],))
            return queue.claim("replacement")

        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = enqueue_profile(queue, scope, profile, artifact_root=root)
            profile["preflight"]["website_type"] = "modified-after-enqueue"
            with patch("core.web_audit.profile.http_collect", side_effect=AssertionError("setup must stay offline")):
                self.assertTrue(handle_job(queue, queue.claim("setup"), artifact_root=root, collect=None))
            self.assertEqual(queue.task_item_progress(plan["setup_job_id"]),
                             {"total": 5, "completed": 5, "pending": 0})
            saved = json.loads(queue.get_job(plan["setup_job_id"])["artifact"])
            configuration_ref = saved["configuration_ref"]
            self.assertEqual(json.loads(read_blob(root, configuration_ref))["profile"]["preflight"]["website_type"],
                             "presentation")
            self.assertIsNone(queue.get_job(plan["plan_job_id"]))

            mapping = queue.claim("map")
            with patch("core.web_audit.profile.http_collect", side_effect=[
                response(scope, source, ("html", "http")), RuntimeError("interrupted map"),
            ]):
                with self.assertRaisesRegex(RuntimeError, "interrupted map"):
                    handle_job(queue, mapping, artifact_root=root, collect=None)
            self.assertEqual(queue.task_item_progress(mapping["id"])["completed"], 1)
            mapping = retry(queue, mapping)
            with patch("core.web_audit.profile.http_collect", side_effect=response) as fetch:
                self.assertTrue(handle_job(queue, mapping, artifact_root=root, collect=None))
            self.assertEqual([call.args[1] for call in fetch.call_args_list], [target])
            self.assertTrue(handle_job(queue, queue.claim("plan"), artifact_root=root, collect=None))
            saved_plan = json.loads(queue.get_job(plan["plan_job_id"])["artifact"])
            self.assertEqual(saved_plan["configuration_ref"], configuration_ref)
            self.assertEqual(json.loads(read_blob(root, saved_plan["setup_ref"]))["configuration_ref"],
                             configuration_ref)

            capture = queue.claim("capture")
            calls = []

            def interrupted_capture(scope, url, _browser_profile, kinds):
                calls.append((url, kinds))
                if len(calls) == 2:
                    raise RuntimeError("interrupted capture")
                return response(scope, url, kinds)

            with self.assertRaisesRegex(RuntimeError, "interrupted capture"):
                handle_job(queue, capture, artifact_root=root, collect=interrupted_capture)
            self.assertEqual(queue.task_item_progress(capture["id"])["completed"], 1)
            capture = retry(queue, capture)

            def finish_capture(scope, url, _browser_profile, kinds):
                calls.append((url, kinds))
                return response(scope, url, kinds)

            self.assertTrue(handle_job(queue, capture, artifact_root=root, collect=finish_capture))
            self.assertEqual(calls, [(source, ["http"]), (target, ["http"]), (target, ["http"])])
            snapshot = read_snapshot(queue, capture["id"])
            self.assertEqual(snapshot["scope"]["configuration_ref"], configuration_ref)
            self.assertEqual(len(snapshot["artifacts"]), 4)
            while job := queue.claim("finish"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
            self.assertEqual(catalogue_results(queue, plan["jobs"])["UX-LANG-02A"]["verdict"], "SPLNĚNO")
            self.assertEqual(queue.get_job(saved_plan["report_job_id"])["verdict"], "SPLNĚNO")
