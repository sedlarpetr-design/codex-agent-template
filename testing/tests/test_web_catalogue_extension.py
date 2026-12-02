from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.profile import enqueue_profile
from core.web_audit.scenarios import load_catalog
from core.web_audit.workflow import catalogue_results, handle_job


SCENARIOS = {
    "UX-WIKI-03", "UX-WIKI-04", "UX-WIKI-05", "UX-WIKI-07", "UX-L10N-01", "UX-L10N-02",
    "AI-SEARCH-01", "AI-SEARCH-02", "SEO-VIS-01", "AI-SEARCH-03", "SEO-TECH-05",
    "SEO-LOCAL-01", "SHOP-PRICE-01", "SHOP-PROMO-01", "SHOP-FEED-01", "WEB-MEASURE-01",
    "AI-SEARCH-04", "AI-SEARCH-05",
}


def pinned(root, name, data, **options):
    payload = data.encode()
    (Path(root) / name).write_bytes(payload)
    return {"file": name, "sha256": sha256(payload).hexdigest(), **options}


def binding(spec):
    return {"scalar": True, "cases": {"primary": spec}}


def expected(value):
    return {"operator": "eq", "expected": value}


def run(root, selections, review=None):
    with Coordinator() as queue:
        plan = enqueue_profile(queue, {"run_id": "test-run"}, {"scenarios": selections})
        while job := queue.claim("local"):
            assert handle_job(queue, job, artifact_root=root, collect=None, review=review)
        return catalogue_results(queue, plan["jobs"])


class CatalogueExtensionTests(TestCase):
    def test_all_new_criteria_through_the_shared_queue(self):
        catalogue = load_catalog()
        self.assertEqual(SCENARIOS, {key for key, entry in catalogue.items() if entry.get("implementation_batch") == "catalogue_extension"})
        with TemporaryDirectory() as root:
            for status, value in (("SPLNĚNO", 12), ("NESPLNĚNO", 13), ("NEOVĚŘENO", None)):
                with self.subTest(status=status):
                    fixture = pinned(root, "fixture.json", json.dumps({"result": value}), path=["result"])
                    selections = {
                        identity: {
                            "applicable": {key: expected(12) for key in catalogue[identity]["criteria"]},
                            "evidence_bindings": {key: binding(fixture) for key in catalogue[identity]["criteria"]},
                        }
                        for identity in sorted(SCENARIOS)
                    }
                    report = run(root, selections)
                    for identity in SCENARIOS:
                        self.assertEqual(report[identity]["verdict"], status, identity)

    def test_decimal_total_and_csv_missing_row(self):
        with TemporaryDirectory() as root:
            price = pinned(root, "price.json", '[{"amount":"0.10","quantity":2},{"amount":"0.20","quantity":1}]',
                           operation="decimal_total")
            fields = ["sku", "price", "currency"]
            row = pinned(root, "feed.csv", "sku,price,currency\nA,0.40,CZK\n",
                         operation="csv_row", fields=fields, match={"sku": "A"})
            facts = pinned(root, "market.json", '{"market":"CZ"}')
            feed = {"applicable": {"C1": expected({"market": "CZ"}),
                                   "C2": expected({"sku": "A", "price": "0.40", "currency": "CZK"})},
                    "evidence_bindings": {"C1": binding(facts), "C2": binding(row)}}
            shop = {"applicable": {"C1": expected({"market": "CZ"}), "C2": expected({"market": "CZ"}),
                                   "C3": expected("0.4")},
                    "evidence_bindings": {"C1": binding(facts), "C2": binding(facts), "C3": binding(price)}}
            result = run(root, {"SHOP-PRICE-01": shop, "SHOP-FEED-01": feed})
            self.assertEqual(result["SHOP-PRICE-01"]["verdict"], "SPLNĚNO")
            self.assertEqual(result["SHOP-FEED-01"]["verdict"], "SPLNĚNO")
            row["match"] = {"sku": "MISSING"}
            self.assertEqual(run(root, {"SHOP-FEED-01": feed})["SHOP-FEED-01"]["verdict"], "NEOVĚŘENO")
            (Path(root) / "price.json").write_text("[]")
            self.assertEqual(run(root, {"SHOP-PRICE-01": shop})["SHOP-PRICE-01"]["verdict"], "NEOVĚŘENO")

    def test_canonical_and_indexability_use_only_the_selected_snapshot(self):
        url = "https://example.invalid/catalogue"
        scope = {"site_id": "fixture", "run_id": "seo-run", "environment": "test",
                 "allowed_hosts": ["example.invalid"], "primary_url": url}
        config = {
            "applicable": {"C1": expected(url), "C2": expected(True)},
            "measurements": {
                "C1": {"measurement": "html.canonical_href"},
                "C2": {"all": [
                    {"measurement": "html.robots_directives", "equals": ["noindex"]},
                    {"measurement": "http.status", "equals": 200},
                ]},
            },
        }
        for canonical, verdict in ((url, "SPLNĚNO"), ("/catalogue", "NESPLNĚNO"), (None, "NEOVĚŘENO")):
            with self.subTest(canonical=canonical), TemporaryDirectory() as root, Coordinator() as queue:
                plan = enqueue_profile(queue, scope, {"scenarios": {"SEO-TECH-05": config}})
                captured = []

                def collect(_scope, target, profile, kinds):
                    captured.append((target, profile, set(kinds)))
                    if canonical is None:
                        return {"http": b'{"status":200}'}
                    return {"http": b'{"status":200}', "html": (
                        f'<link rel="canonical" href="{canonical}"><meta name="robots" content="noindex">'
                    ).encode()}

                while job := queue.claim("local"):
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=collect))
                self.assertEqual(captured, [(url, "default", {"html", "http"})])
                result = catalogue_results(queue, plan["jobs"])["SEO-TECH-05"]
                self.assertEqual(result["verdict"], verdict)

    def test_missing_evidence_never_dispatches_content_review(self):
        with TemporaryDirectory() as root:
            fixture = pinned(root, "citation.json", '"Excerpt supporting the saved claim"')
            settings = {"applicable": {"C1": {"operator": "content", "expected": "Claim supported"}},
                        "evidence_bindings": {"C1": binding(fixture)}}
            calls = []

            def review(items):
                calls.extend(items)
                item, = items
                return {"C1": {**item, "verdict": "SPLNĚNO"}}

            self.assertEqual(run(root, {"AI-SEARCH-02": settings}, review)["AI-SEARCH-02"]["verdict"], "SPLNĚNO")
            self.assertEqual(len(calls), 1)
            (Path(root) / "citation.json").unlink()
            self.assertEqual(run(root, {"AI-SEARCH-02": settings}, review)["AI-SEARCH-02"]["verdict"], "NEOVĚŘENO")
            self.assertEqual(len(calls), 1)
