from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.profile import enqueue_profile
from core.web_audit.workflow import catalogue_results, handle_job


BASE = "https://fixture.invalid/"
SCOPE = {"site_id": "site", "environment": "test", "run_id": "lang",
         "primary_url": BASE, "allowed_hosts": ["fixture.invalid"], "revision": "r1"}


def profile(dry_run=False):
    pairs = [{"url": BASE + f"cs/{i}", "target_url": BASE + f"en/{i}",
              "source_language": "cs", "target_language": "en"} for i in range(4)]
    fields = {
        "A": {"pairs": pairs},
        "B": {},
        "C": {},
        "D": {"fields": {"sku": {"selector": "#sku"}}},
        "E": {"fields": {"product": {"selector": "#product"}}, "batch_size": 1, "requires_data": True},
        "F": {"fields": {"terms": {"selector": "#terms"}}, "batch_size": 1},
    }
    scenarios = {f"UX-LANG-02{key}": {
        "applicable": {"C1": {"operator": "eq", "expected": True}},
        "language": {"dry_run": dry_run, **value},
    } for key, value in reversed(fields.items())}
    return {"scenarios": scenarios}


def collect(_scope, url, _profile, kinds):
    language, number = url.removeprefix(BASE).split("/")
    if language == "en" and number == "3":
        return {"http": b'{"status":404}'}
    if language == "en" and number == "2":
        return {}
    description = '' if language == "en" and number == "1" else '<meta name="description" content="Description">'
    sku = "bad" if language == "en" and number == "1" else "ABC"
    html = (f'<html lang="{language}"><head><title>Title</title>{description}'
            f'<link rel="alternate" hreflang="en" href="{BASE}en/{number}"></head>'
            f'<main><h1>Title</h1><p id="sku">{sku}</p><p id="product">Product {number}</p>'
            f'<p id="terms">Terms {number}</p></main></html>')
    return {"html": html.encode(), "http": b'{"status":200}'}


class SplitLanguageTests(TestCase):
    def test_batch_isolation_priority_resume_and_preview(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            queue.configure(3, resources={"browser": 1, "llm": 1, "verify_cpu": 1},
                            roles={"overovatel": 2}, reserve_verify_cpu=True)
            queue.enqueue(id="older-cpu", task="other", phase="verify_cpu", role="overovatel",
                          resource="verify_cpu", priority=50, payload={})
            plan = enqueue_profile(queue, SCOPE, profile())
            # The capture is ready in the browser slot. Claim it directly for the fixture.
            browsing = queue.claim("capture", domains=["web_tester"])
            self.assertEqual(browsing["id"], plan["capture_id"])
            self.assertTrue(handle_job(queue, browsing, artifact_root=root, collect=collect))
            calls = []

            def model(prompt):
                calls.append(prompt)
                return json.dumps({"status": "FAIL" if "Terms 1" in prompt else "PASS", "reason": "Fixture"})

            def run(job, generation=model):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=collect, model=generation))

            for key in ("A", "D", "F"):
                job = queue.claim("cpu")
                self.assertEqual(job["id"], plan["jobs"]["UX-LANG-02" + key])
                run(job, True)
            language = queue.claim("llm")
            self.assertEqual(language["phase"], "verify_content")
            cpu = queue.claim("cpu")
            self.assertEqual(cpu["id"], plan["jobs"]["UX-LANG-02E"])
            queue.enqueue(id="other-browser", task="other-browser", role="tester_webu",
                          resource="browser", phase="specialist", payload={})
            browser = queue.claim("browser")
            self.assertEqual(browser["id"], "other-browser")
            self.assertEqual({language["resource"], cpu["resource"], browser["resource"]},
                             {"llm", "verify_cpu", "browser"})
            self.assertTrue(queue.finish(browser["id"], browser["token"], {}, verdict="SPLNĚNO"))
            run(cpu, True)
            run(language)
            self.assertEqual(queue.get_job(language["id"])["state"], "pending")
            after = queue.claim("llm")
            self.assertEqual(after["attempt"], language["attempt"])
            run(after)
            while job := queue.claim("worker", domains=["web_tester"]):
                run(job, True if job["phase"] == "verify_cpu" else model)

            report = catalogue_results(queue, plan["jobs"])
            self.assertEqual(len(calls), 4)
            self.assertEqual(queue.get_job("older-cpu")["state"], "pending")
            expected = {"A": "NESPLNĚNO", "B": "NESPLNĚNO", "C": "NEOVĚŘENO",
                        "D": "NESPLNĚNO", "E": "NEOVĚŘENO", "F": "NESPLNĚNO"}
            for suffix, verdict in expected.items():
                status = report[f"UX-LANG-02{suffix}"]
                self.assertEqual(status["verdict"], verdict, suffix)
                digest = status["result"]["report_ref"].split("/")[-1]
                raw = (Path(root) / "artifacts" / digest).read_bytes()
                self.assertEqual(sha256(raw).hexdigest(), digest)
                rows = [json.loads(line) for line in raw.splitlines()]
                self.assertEqual(len(rows), 4)
                if suffix != "A":
                    self.assertEqual(rows[3]["depends_on"]["job_id"], plan["jobs"]["UX-LANG-02A"])
                    self.assertEqual(rows[3]["state"], "skipped")

            preview = enqueue_profile(queue, {**SCOPE, "run_id": "preview"}, profile(True),
                                      snapshot_job_id=plan["capture_id"])
            self.assertEqual(preview["capture_id"], plan["capture_id"])
            while job := queue.claim("preview", domains=["web_tester"]):
                self.assertEqual(job["phase"], "verify_cpu")
                run(job, True)
            dry = catalogue_results(queue, preview["jobs"])["UX-LANG-02F"]["result"]
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["planned_model_calls"], 2)
            self.assertEqual(len(calls), 4)

    def test_no_shadow_legacy_or_unpinned_preview(self):
        with Coordinator() as queue:
            config = profile()
            config["scenarios"]["UX-LANG-02"] = {}
            with self.assertRaisesRegex(ValueError, "legacy"):
                enqueue_profile(queue, SCOPE, config)
            self.assertIsNone(queue.claim("fixture"))
