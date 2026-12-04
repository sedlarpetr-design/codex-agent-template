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


    def test_applicability_and_skips_are_visible_in_language_report(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            config = profile()
            config["scenarios"] = {key: config["scenarios"][key] for key in ("UX-LANG-02A", "UX-LANG-02D")}
            config["scenarios"]["UX-LANG-02D"]["language"]["applies_to"] = "#product-specification"
            plan = enqueue_profile(queue, SCOPE, config)
            while job := queue.claim("fixture"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=collect))
            report = catalogue_results(queue, plan["jobs"])["UX-LANG-02D"]["result"]
            self.assertEqual(report["item_states"], {"not_applicable": 2, "skipped": 2})
            self.assertEqual(report["reason_counts"], {"not_applicable": 2, "pairing_not_verified": 2})
            self.assertEqual(report["counts"], {"NEOVĚŘENO": 2})
            data = (Path(root) / "artifacts" / report["report_ref"].split("/")[-1]).read_bytes()
            rows = [json.loads(line) for line in data.splitlines()]
            self.assertIsNone(rows[0]["verdict"])
            self.assertEqual(rows[2]["depends_on"]["job_id"], plan["jobs"]["UX-LANG-02A"])

    def test_distinguishes_missing_config_from_missing_evidence(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        original = BeautifulSoup('<main id="product">Product</main>', "html.parser")
        plain = BeautifulSoup("<main>Contact</main>", "html.parser")
        settings = {"applies_to": "#product"}
        for suffix in "DEF":
            identity = "UX-LANG-02" + suffix
            result, _ = _plan(identity, settings, original, original)
            self.assertEqual(result["reason_code"], "missing_profile_fields")
            result, _ = _plan(identity, settings, original, plain)
            self.assertEqual(result["reason_code"], "applicability_mismatch")
            result, _ = _plan(identity, {**settings, "fields": {
                "marker": {"selector": "#missing", "required": False},
            }}, original, original)
            self.assertEqual(result["reason_code"], "missing_field_evidence")


    def test_shared_model_verdict_keeps_both_urls_and_uses_one_call(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            config = profile()
            config["scenarios"] = {key: config["scenarios"][key] for key in ("UX-LANG-02A", "UX-LANG-02B")}
            pairing = config["scenarios"]["UX-LANG-02A"]["language"]
            pairing["pairs"] = pairing["pairs"][:2]
            config["scenarios"]["UX-LANG-02B"]["language"] = {
                "batch_size": 1, "fields": {"title": {"selector": "title", "review": True}},
            }

            calls = []
            def model(prompt):
                calls.append(prompt)
                return '{"status":"FAIL","reason":"Fixture"}'

            plan = enqueue_profile(queue, SCOPE, config)
            while job := queue.claim("fixture"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=collect, model=model))

            item = catalogue_results(queue, plan["jobs"])["UX-LANG-02B"]["result"]
            self.assertEqual(len(calls), 1)
            self.assertEqual(item["planned_model_calls"], 1)
            self.assertEqual(item["planned_review_items"], 2)
            self.assertEqual(item["reused_review_items"], 1)
            self.assertEqual(item["counts"], {"NESPLNĚNO": 2})
            path = Path(root) / "artifacts" / item["report_ref"].split("/")[-1]
            rows = [json.loads(line) for line in path.read_bytes().splitlines()]
            self.assertNotEqual(rows[0]["url"], rows[1]["url"])
            self.assertEqual(rows[1]["reused_from_item"], rows[0]["item_id"])

    def test_programmatic_text_checks_gate_content_review(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        def outcome(a, b, **rules):
            return _plan("UX-LANG-02E", {"fields": {"product": {"selector": "p", **rules}}},
                         BeautifulSoup(f"<p>{a}</p>", "html.parser"),
                         BeautifulSoup(f"<p>{b}</p>", "html.parser"))

        result, review = outcome("Popis", "  LOREM   IPSUM ", forbidden_text=["lorem ipsum"])
        self.assertEqual((result["reason_code"], review), ("forbidden_text", []))
        result, review = outcome("Nepřeložený popis", "Nepřeložený popis", identical_min_chars=10)
        self.assertEqual((result["reason_code"], review), ("identical_text", []))
        result, review = outcome("Stainless Steel", "Stainless Steel", identical_min_chars=10,
                                 identical_allow=["Stainless Steel"])
        self.assertIsNone(result)
        self.assertTrue(review)
        result, review = outcome("Produkt SKU-345", "Product SKU-346", preserve_tokens_pattern=r"SKU-\d+")
        self.assertEqual((result["reason_code"], review), ("protected_token_mismatch", []))


    def test_verified_translation_cache_requires_same_content_rules_and_model(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            calls = []

            def model(prompt):
                calls.append(prompt)
                return '{"status":"PASS","reason":"Fixture"}'

            def run(name, *, criterion=True, changed=False):
                config = profile()
                ids = ("UX-LANG-02A", "UX-LANG-02B")
                config["scenarios"] = {key: config["scenarios"][key] for key in ids}
                pairing = config["scenarios"][ids[0]]["language"]
                pairing["pairs"] = pairing["pairs"][:1]
                config["scenarios"][ids[1]] = {
                    "language": {"reuse_verified": True,
                                 "fields": {"title": {"selector": "title", "review": True}}},
                    "applicable": {"C1": {"operator": "eq", "expected": criterion}},
                }

                def capture(scope, url, browser_profile, kinds):
                    observed = collect(scope, url, browser_profile, kinds)
                    if changed:
                        observed["html"] = observed["html"].replace(b"<title>Title", b"<title>Updated title")
                    return observed

                plan = enqueue_profile(queue, {**SCOPE, "run_id": name}, config)
                while job := queue.claim("fixture"):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=capture, model=model))
                return catalogue_results(queue, plan["jobs"])[ids[1]]["result"]

            model.review_identity = {"digest": "a" * 64}
            initial = run("first")
            from core.web_audit.review_cache import import_idle_batch

            spool = Path(root) / "language-review-cache"
            self.assertEqual(len(list(spool.glob("*.json"))), 1)
            self.assertEqual(import_idle_batch(queue, root), 1)
            self.assertEqual(list(spool.glob("*.json")), [])
            self.assertTrue((Path(root) / "language-review-cache.sqlite").is_file())
            reused = run("second")
            self.assertEqual(len(calls), 1)
            self.assertEqual(initial["reused_from_previous_run"], 0)
            self.assertEqual(reused["reused_from_previous_run"], 1)
            path = Path(root) / "artifacts" / reused["report_ref"].split("/")[-1]
            row = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(row["reused_from_job"], "first-UX-LANG-02B")
            self.assertEqual(row["reused_from_snapshot"], initial["snapshot_ref"])
            self.assertEqual(len(row["text_sha256"]["source"]), 64)

            model.review_identity = {"digest": "b" * 64}
            self.assertEqual(run("new-model")["reused_from_previous_run"], 0)
            self.assertEqual(run("new-criterion", criterion="New requirements")["reused_from_previous_run"], 0)
            self.assertEqual(run("new-text", changed=True)["reused_from_previous_run"], 0)
            self.assertEqual(len(calls), 4)

    def test_quantity_comparison_uses_only_configured_units(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        fields = {"pressure": {"selector": "p", "normalize": "quantity",
                               "source_separators": {"decimal": ","},
                               "units": {"bar": {"factor": 1}, "MPa": {"factor": 10}}}}
        def outcome(left, right):
            first = BeautifulSoup(f"<p>{left}</p>", "html.parser")
            second = BeautifulSoup(f"<p>{right}</p>", "html.parser")
            return _plan("UX-LANG-02D", {"fields": fields}, first, second)[0]

        result = outcome("1,5 MPa", "15 bar")
        self.assertEqual(result["verdict"], "SPLNĚNO")
        self.assertEqual(outcome("1,5 MPa", "16 bar")["verdict"], "NESPLNĚNO")
        unknown = outcome("1,5 MPa", "150 unknown")
        self.assertEqual((unknown["verdict"], unknown["reason_code"]),
                         ("NEOVĚŘENO", "unrecognized_field_format"))

    def test_identical_text_can_be_limited_to_project_language_directions(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        markup = BeautifulSoup("<p>Souvislý zkopírovaný text</p>", "html.parser")
        settings = {"fields": {"description": {
            "selector": "p", "review": True, "identical_min_chars": 12,
            "identical_language_pairs": [["cs", "en"]],
        }}}
        result, review = _plan("UX-LANG-02B", settings, markup, markup, languages=("cs", "en-GB"))
        self.assertEqual((result["reason_code"], review), ("identical_text", []))
        self.assertEqual(result["observed"]["source_sha256"], result["observed"]["target_sha256"])
        result, review = _plan("UX-LANG-02B", settings, markup, markup, languages=("cs", "sk"))
        self.assertIsNone(result)
        self.assertTrue(review)


    def test_heading_scan_reports_all_empty_headings_and_level_jumps_without_model(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        source = BeautifulSoup("""
            <main><h1>Titul</h1><h3>Skok</h3><h3></h3><h3>Vyplněný</h3>
            <h4>&nbsp;</h4><h6>Další skok</h6></main>
            <aside><h5></h5></aside>
        """, "html.parser")
        target = BeautifulSoup("<main><h1>Title</h1><h2></h2><h3>Details</h3></main>", "html.parser")
        result, review = _plan("UX-LANG-02C", {}, source, target)
        self.assertEqual(result["verdict"], "NESPLNĚNO")
        self.assertEqual(result["reason_code"], "heading_structure_findings")
        self.assertEqual(review, [])
        self.assertEqual([(x["kind"], x["level"], x["position"]) for x in result["observed"]["source"]],
                         [("skipped_heading_level", 3, 2), ("empty_heading", 3, 3),
                          ("empty_heading", 4, 5), ("skipped_heading_level", 6, 6)])
        self.assertEqual(result["observed"]["source"][0]["missing_levels"], [2])
        self.assertEqual(result["observed"]["target"],
                         [{"kind": "empty_heading", "level": 2, "position": 2}])

    def test_heading_hierarchy_allows_return_to_higher_level(self):
        from bs4 import BeautifulSoup
        from core.web_audit.language_checks import _plan

        markup = BeautifulSoup("<main><h1>Titul</h1><h2>A</h2><h3>B</h3><h2>C</h2></main>", "html.parser")
        result, _ = _plan("UX-LANG-02C", {}, markup, markup)
        self.assertEqual(result["verdict"], "SPLNĚNO")


    def test_version_import_waits_for_idle_and_imports_bounded_batches(self):
        from contextlib import closing
        import sqlite3
        from core.web_audit.review_cache import import_idle_batch

        with TemporaryDirectory() as root, Coordinator() as queue:
            spool = Path(root) / "language-review-cache"
            spool.mkdir()
            for letter in "ab":
                key = letter * 64
                (spool / (key + ".json")).write_text(json.dumps({
                    "key": key, "snapshot_ref": "snapshot-" + letter, "job_id": letter,
                    "item_id": "1", "result": {"verdict": "SPLNĚNO", "reason": "Fixture"},
                    "detail": {"comparison_key": "same-comparison", "source_sha256": key},
                }), encoding="utf-8")
            queue.enqueue(id="future", task="future", role="test", resource="cpu", phase="specialist", payload={})
            self.assertEqual(import_idle_batch(queue, root, limit=1), 0)
            job = queue.claim("test")
            self.assertEqual(import_idle_batch(queue, root, limit=1), 0)
            self.assertTrue(queue.finish(job["id"], job["token"], {}, "SPLNĚNO"))
            self.assertEqual(import_idle_batch(queue, root, limit=1), 1)
            self.assertEqual(len(list(spool.glob("*.json"))), 1)
            self.assertEqual(import_idle_batch(queue, root, limit=1), 1)
            self.assertEqual(import_idle_batch(queue, root, limit=1), 0)
            with closing(sqlite3.connect(Path(root) / "language-review-cache.sqlite")) as db:
                rows = db.execute("SELECT comparison_key, source_sha256 FROM review_version ORDER BY source_sha256").fetchall()
            self.assertEqual(rows, [("same-comparison", "a" * 64), ("same-comparison", "b" * 64)])


    def test_field_reviews_batch_distinct_fields_and_only_repeat_changed_field(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            requests = []

            def model(prompt):
                request = json.loads(prompt.split("\n", 1)[1])
                requests.append(request["fields"])
                return json.dumps({"results": [
                    {"id": field["id"], "status": "PASS", "reason": "Fixture"}
                    for field in reversed(request["fields"])
                ]})

            model.review_identity = {"digest": "a" * 64}
            config = profile()
            ids = ("UX-LANG-02A", "UX-LANG-02B")
            config["scenarios"] = {key: config["scenarios"][key] for key in ids}
            pairing = config["scenarios"][ids[0]]["language"]
            pairing["pairs"] = pairing["pairs"][:1]
            config["scenarios"][ids[1]]["language"] = {
                "review_mode": "fields", "review_batch_size": 4, "reuse_verified": True,
                "fields": {"title": {"selector": "title", "review": True},
                           "description": {"selector": "meta[name=description]", "attribute": "content",
                                           "review": True}},
            }

            def run(name, *, changed=False):
                def capture(scope, url, browser_profile, kinds):
                    data = collect(scope, url, browser_profile, kinds)
                    if changed and "/en/" in url:
                        data["html"] = data["html"].replace(b'content="Description"', b'content="Changed"')
                    return data
                plan = enqueue_profile(queue, {**SCOPE, "run_id": name}, config)
                while job := queue.claim("fixture"):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=capture, model=model))
                return catalogue_results(queue, plan["jobs"])[ids[1]]["result"]

            first = run("fields-first")
            changed = run("fields-changed", changed=True)
            stable = run("fields-stable", changed=True)
            self.assertEqual([sorted(field["field"] for field in request) for request in requests],
                             [["description", "title"], ["description"]])
            self.assertEqual(first["completed_field_model_requests"], 1)
            self.assertEqual(changed["field_cache_hits"], 1)
            self.assertEqual(stable["field_cache_hits"], 2)
            self.assertEqual(stable["completed_field_model_requests"], 0)
            outcome = queue.task_item_result("fields-stable-UX-LANG-02B", "000000000")
            self.assertIn("field_result_ref", outcome)
            self.assertNotIn("field_results", outcome)
            report = Path(root) / "artifacts" / stable["report_ref"].split("/")[-1]
            self.assertEqual(set(json.loads(report.read_text(encoding="utf-8"))["field_results"]),
                             {"title", "description"})

    def test_batched_response_rejects_missing_duplicate_and_unknown_ids(self):
        from core.web_audit.language_checks import _read_field_response

        batch = [{"id": "1"}, {"id": "2"}]
        make = lambda identity: {"id": identity, "status": "PASS", "reason": "Fixture"}
        for ids in (["1"], ["1", "1"], ["1", "3"], ["1", "2", "3"]):
            self.assertIsNone(_read_field_response(json.dumps({"results": list(map(make, ids))}), batch))
        self.assertEqual(set(_read_field_response(json.dumps({"results": [make("2"), make("1")]}), batch)),
                         {"1", "2"})
