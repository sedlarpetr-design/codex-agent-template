from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, skipUnless

from core.coordinator import Coordinator
from core.web_audit.capture import collect_snapshot, plan, scoped_url
from core.web_audit.scenarios import evaluate, load_catalog
from core.web_audit.workflow import (
    enqueue_block, enqueue_capture, enqueue_interaction, enqueue_map, enqueue_scenario, handle_job, read_snapshot,
    resolve_artifact,
)


URL = "https://example.invalid/page"
SCOPE = {"site_id": "fixture", "environment": "test", "run_id": "run-1",
         "allowed_hosts": ["example.invalid"], "revision": "r1"}
NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)


def request(*kinds):
    return {"url": URL, "profile": "default", "kinds": list(kinds)}


class WebAuditWorkflowTests(TestCase):
    @skipUnless(find_spec("bs4"), "install the web-audit extra")
    def test_capture_deduplicates_and_map_flows_to_both_suites_and_scenarios(self):
        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "hot.db")
            with Coordinator(database) as q:
                map_id = enqueue_map(q, "map", SCOPE, [{"url": URL, "source": "sitemap", "status": 200}],
                                     coverage={"complete": True})
                job = q.claim("map-worker")
                self.assertEqual(job["id"], map_id)
                self.assertTrue(handle_job(q, job, artifact_root=directory, collect=None))

                barrier = Barrier(2)
                def enqueue(_):
                    with Coordinator(database) as worker:
                        barrier.wait(timeout=5)
                        return enqueue_capture(worker, SCOPE, [request("html"), request("file")],
                                               map_job_id=map_id)

                with ThreadPoolExecutor(2) as workers:
                    left, right = workers.map(enqueue, range(2))
                self.assertEqual(left, right)
                enqueue_block(q, "base", "B2", capture_id=left, observation={})
                enqueue_block(q, "extended", "C3", capture_id=left, observation={})
                enqueue_scenario(q, "scenario", "WEB-ASSET-01", {"C1": {"operator": "eq", "expected": True}},
                                 {}, capture_id=left)
                capture_job = q.claim("collector")
                self.assertEqual(capture_job["id"], left)

                runs = []
                def collect(scope, url, profile, kinds):
                    runs.append((url, tuple(kinds)))
                    return {"html": b"<main><h1>Fixture</h1></main>", "file": b"example"}

                self.assertTrue(handle_job(q, capture_job, artifact_root=directory, collect=collect))
                self.assertEqual(runs, [(URL, ("file", "html"))])
                snapshot = read_snapshot(q, left)
                self.assertTrue(snapshot["scope"]["map_ref"])

                def observe(payload, manifest):
                    if payload["kind"] == "web_block":
                        value = resolve_artifact(directory, manifest, URL, "default", "html")
                        return {"inputs": {"html_text": value.decode()}, "complete": True,
                                "evidence": [manifest["artifacts"][1]["sha256"]]}
                    actual = resolve_artifact(directory, manifest, URL, "default", "file") == b"example"
                    return {"C1": {"actual": actual, "complete": True,
                                   "evidence": [manifest["artifacts"][0]["sha256"]]}}

                for name in ("base", "extended", "scenario"):
                    job = q.claim("verifier")
                    self.assertEqual(job["id"], name)
                    self.assertTrue(handle_job(q, job, artifact_root=directory, collect=collect, observe=observe))
                    result = json.loads(q.get_job(name)["artifact"])
                    self.assertEqual(result["snapshot_ref"], snapshot["snapshot_ref"])
                    self.assertEqual(result["verdict"], "SPLNĚNO")

    def test_map_html_is_reused_and_corruption_triggers_a_fresh_capture(self):
        with TemporaryDirectory() as directory, Coordinator() as q:
            seed = collect_snapshot(directory, SCOPE, [request("html")],
                                    lambda *_: {"html": b"map HTML"})
            map_id = enqueue_map(q, "map", SCOPE, [{"url": URL, "source": "seed", "status": 200}],
                                 coverage={"complete": True}, artifacts=seed["artifacts"])
            self.assertTrue(handle_job(q, q.claim("worker"), artifact_root=directory, collect=None))
            identity = enqueue_capture(q, SCOPE, [request("html")], map_job_id=map_id)

            def duplicate(*_):
                self.fail("valid map HTML was captured twice")

            self.assertTrue(handle_job(q, q.claim("worker"), artifact_root=directory, collect=duplicate))
            manifest = read_snapshot(q, identity)
            self.assertEqual(resolve_artifact(directory, manifest, URL, "default", "html"), b"map HTML")
            path = Path(directory) / "artifacts" / manifest["artifacts"][0]["sha256"]
            path.write_bytes(b"tampered")
            repaired = collect_snapshot(directory, SCOPE, [request("html")],
                                        lambda *_: {"html": b"map HTML"}, manifest["artifacts"])
            self.assertEqual(resolve_artifact(directory, repaired, URL, "default", "html"), b"map HTML")

    def test_expired_capture_cannot_publish_an_authoritative_snapshot(self):
        with TemporaryDirectory() as directory, Coordinator() as q:
            identity = enqueue_capture(q, SCOPE, [request("html")])
            job = q.claim("old")
            q.db.execute("UPDATE job SET lease_until=0")
            self.assertFalse(handle_job(q, job, artifact_root=directory,
                                        collect=lambda *_: {"html": b"stale"}))
            with self.assertRaisesRegex(ValueError, "committed"):
                read_snapshot(q, identity)

    def test_capture_reuses_valid_evidence_and_preserves_prior_snapshot(self):
        with TemporaryDirectory() as directory:
            old = collect_snapshot(directory, SCOPE, [request("html")], lambda *_: {"html": b"map HTML"}, now=NOW)
            calls = []
            def collect(url, profile, kinds):
                calls.append(kinds)
                return {"file": b"attachment", "html": b"navigation source", "rendered_dom": b"DOM"}

            newer = collect_snapshot(directory, SCOPE, [request("html", "file", "http")],
                                     collect, old["artifacts"], now=NOW)
            self.assertEqual(calls, [["file", "http"]])
            self.assertEqual(newer["gaps"][0]["kind"], "http")
            linked = collect_snapshot(directory, SCOPE, [request("html", "rendered_dom")],
                                      collect, old["artifacts"], now=NOW)
            self.assertEqual(calls[-1], ["html", "rendered_dom"])
            self.assertEqual(resolve_artifact(directory, linked, URL, "default", "html"), b"navigation source")
            self.assertEqual(resolve_artifact(directory, old, URL, "default", "html"), b"map HTML")
            changed = {**SCOPE, "revision": "r2"}
            collect_snapshot(directory, changed, [request("html")], collect, old["artifacts"], now=NOW)
            self.assertEqual(calls[-1], ["html"])
            self.assertNotEqual(old["snapshot_ref"], newer["snapshot_ref"])

    def test_url_scope_and_mapping_are_enforced(self):
        strict = {**SCOPE, "path_prefixes": ["/docs"]}
        self.assertEqual(scoped_url("https://example.invalid/docs/page", strict),
                         "https://example.invalid/docs/page")
        for url in ("https://elsewhere.invalid/docs/page", "https://example.invalid/docs-other",
                    "https://example.invalid/docs/../other", "https://example.invalid/docs/page#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                plan([{"url": url, "kinds": ["http"]}], strict)

    def test_registered_scenarios_have_three_evidence_outcomes(self):
        catalog = load_catalog()
        self.assertIn("WEB-CONSENT-01", catalog)
        for identity, definition in catalog.items():
            with self.subTest(scenario=identity):
                criteria = {code: {"operator": "eq", "expected": True} for code in definition["criteria"]}
                proved = {code: {"complete": True, "actual": True, "evidence": [f"fixture:{code}"]}
                          for code in criteria}
                disputed = {**proved, next(iter(criteria)): {"complete": True, "actual": False,
                                                             "evidence": ["fixture:failure"]}}
                self.assertEqual(evaluate(identity, definition, criteria, proved)["verdict"], "SPLNĚNO")
                self.assertEqual(evaluate(identity, definition, criteria, disputed)["verdict"], "NESPLNĚNO")
                self.assertEqual(evaluate(identity, definition, criteria, {})["verdict"], "NEOVĚŘENO")

    def test_two_scenarios_reuse_one_compatible_interaction_record(self):
        descriptor = {"run_id": "run", "environment": "test", "profile": "desktop",
                      "action": "activate navigation", "expected": "destination"}
        with TemporaryDirectory() as directory, Coordinator() as q:
            with self.assertRaises(ValueError):
                enqueue_interaction(q, descriptor | {"action": "submit"})
            first = enqueue_interaction(q, descriptor)
            self.assertEqual(first, enqueue_interaction(q, descriptor))
            criteria = {code: {"operator": "eq", "expected": True} for code in ("C1", "C2")}
            for name, scenario in (("nav", "WEB-NAV-01"), ("reload", "WEB-UX-03")):
                enqueue_scenario(q, name, scenario, criteria, {}, interaction_id=first)
            calls = []
            def interact(action, snapshot):
                calls.append(action)
                return {code: {"complete": True, "actual": True, "evidence": [f"record:{code}"]}
                        for code in criteria}

            for _ in range(3):
                job = q.claim("worker")
                self.assertTrue(handle_job(q, job, artifact_root=directory, collect=None, interact=interact))
            self.assertEqual(calls, [descriptor])
            self.assertEqual(q.get_job("nav")["verdict"], "SPLNĚNO")
            self.assertEqual(q.get_job("reload")["verdict"], "SPLNĚNO")

    def test_content_review_is_bound_to_the_same_criterion_and_evidence(self):
        identity = "UX-WIKI-09"
        definition = load_catalog()[identity]
        criteria = {code: {"operator": "content" if code == "C2" else "eq", "expected": True}
                    for code in definition["criteria"]}
        observations = {code: {"complete": True, "actual": True, "evidence": [f"fixture:{code}"]}
                        for code in criteria}
        with TemporaryDirectory() as directory, Coordinator() as q:
            enqueue_scenario(q, "review", identity, criteria, observations)
            reviewer = lambda requests: {"C2": {**requests[0], "verdict": "SPLNĚNO"}}
            for phase in ("verify_cpu", "verify_content"):
                job = q.claim("verifier")
                self.assertEqual(job["phase"], phase)
                self.assertTrue(handle_job(q, job, artifact_root=directory, collect=None, review=reviewer))
            self.assertEqual(q.get_job("review")["verdict"], "SPLNĚNO")
        bad = {"C2": {"scenario_id": identity, "criterion_id": "C2",
                      "evidence": ["fixture:wrong"], "verdict": "SPLNĚNO"}}
        self.assertEqual(evaluate(identity, definition, criteria, observations, reviewed=bad)["verdict"], "NEOVĚŘENO")
