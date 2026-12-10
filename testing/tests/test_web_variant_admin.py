from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from wsgiref.simple_server import make_server

from core.coordinator import Coordinator
from core.storage import StorageConfig
from core.web_audit.capture import read_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.variant_admin import make_app
from core.web_audit.variants import read_confirmation_file
from core.web_audit.worker import handle


BASE = "https://fixture-shop.example/"
SCOPE = {"site_id": "shop", "environment": "test", "primary_url": BASE,
         "allowed_hosts": ["fixture-shop.example"]}
PROFILE = {
    "preflight": {"website_type": "shop", "sitemaps": [], "max_pages": 1},
    "scenarios": {
        "UX-LANG-02A": {"applicable": {"C1": {"operator": "eq", "expected": True}}},
        "SHOP-CURRENCY-01": {"pricing": {"cases": {"primary": {
            "sku": "lamp", "market": "CZ", "currency": "CZK", "payment_currency": "CZK",
            "quantity": 1, "stages": ["product", "cart", "checkout"],
        }}}},
    },
}


def fetch(_scope, url, kinds, *, locale=None):
    values = {"http": json.dumps({"final_url": url, "status": 200}).encode(),
              "html": (b'<html lang="cs"><script type="application/ld+json">'
                       b'{"offers":{"priceCurrency":"CZK"}}</script><a href="/detail/">Detail</a></html>')}
    return {key: values[key] for key in kinds if key in values}


class VariantAdminTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.root = Path(root)
        self.database = self.root / "queue.sqlite"
        self.test_file = self.root / "config" / "test.variants.yaml"
        self.production_file = self.root / "config" / "production.variants.yaml"
        self.run_profile("survey")
        self.app = make_app(self.database, root, [("shop", "test", self.test_file),
                                                ("shop", "production", self.production_file)],
                            "tester", "fixture-password")
        self.auth = "Basic " + b64encode(b"tester:fixture-password").decode()

    def run_profile(self, run_id, *, environment="test", drain=True, max_pages=1):
        scope = {**SCOPE, "run_id": run_id, "environment": environment}
        with Coordinator(self.database) as queue, patch("core.web_audit.profile.http_collect", side_effect=fetch), patch(
            "core.web_audit.worker.http_collect", side_effect=fetch,
        ), patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": str(self.root)}):
            variant_path = self.test_file if environment == "test" else self.production_file
            profile = {**PROFILE, "preflight": {**PROFILE["preflight"], "max_pages": max_pages}}
            run = enqueue_profile(queue, scope, profile, artifact_root=self.root, variant_config_path=variant_path)
            if drain:
                while job := queue.claim("fixture"):
                    self.assertTrue(handle(queue, job))
                result = json.loads(queue.get_job(run["plan_job_id"])["artifact"])
                return json.loads(read_blob(self.root, result["setup_ref"]))
            return json.loads(queue.get_job(run["setup_job_id"])["payload"])["profile"]

    def request(self, method="GET", url="/", fields=None, *, auth=True):
        parts = urlsplit(url)
        data = urlencode(fields or {}).encode()
        response = {}

        def start(status, headers):
            response.update(status=status, headers=dict(headers))

        body = b"".join(self.app({
            "REQUEST_METHOD": method, "PATH_INFO": parts.path, "QUERY_STRING": parts.query,
            "HTTP_AUTHORIZATION": self.auth if auth else "", "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "CONTENT_LENGTH": str(len(data)), "wsgi.input": BytesIO(data),
        }, start)).decode()
        return int(response["status"].split()[0]), body, response["headers"]

    def form(self, dimension, codes, *, url="/"):
        status, page, _ = self.request(url=url)
        self.assertEqual(status, 200, page)
        hidden = {key: re.search(rf'name="{key}" value="([^"]*)"', page).group(1)
                  for key in ("target", "run", "revision", "token")}
        return {**hidden, "dimension": dimension, "codes": codes}

    def test_scoped_form_saves_independent_values_and_next_run_uses_them(self):
        status, page, _ = self.request()
        self.assertEqual(status, 200, page)
        self.assertIn("Potvrďte všechny jazyky tohoto webu.", page)
        self.assertIn("Potvrďte všechny měny tohoto webu.", page)
        self.assertIn(BASE, page)
        status, _, headers = self.request("POST", fields=self.form("languages", "CS"))
        self.assertEqual(status, 303)
        self.assertIn("saved=languages", headers["Location"])
        partial = self.run_profile("partial")
        self.assertEqual(partial["required_variant_confirmations"], ["currencies"])
        with Coordinator(self.database) as queue:
            plan = json.loads(queue.get_job("partial-web-plan")["artifact"])
            self.assertEqual(plan["status"], "configuration_required")
            self.assertEqual(plan["jobs"], {})
        status, _, _ = self.request("POST", fields=self.form("currencies", "czk"))
        self.assertEqual(status, 303)
        existing, _, _ = self.request(url="/?target=1&run=survey")
        self.assertEqual(existing, 404)
        data, revision = read_confirmation_file(self.test_file, "shop", "test")
        self.assertEqual(data["preflight"]["confirmed_variants"], {"languages": ["cs"], "currencies": ["CZK"]})
        self.assertEqual(len(revision), 64)
        self.assertFalse(self.production_file.exists())
        audit = data["history"]
        self.assertEqual([(item["operator"], item["run_id"]) for item in audit],
                         [("tester", "survey"), ("tester", "partial")])
        with Coordinator(self.database) as queue:
            original = json.loads(queue.get_job("survey-web-setup")["payload"])["profile"]
            self.assertNotIn("confirmed_variants", original["preflight"])
        setup = self.run_profile("next")
        for kind in ("languages", "currencies"):
            self.assertEqual(setup["site_variants"][kind]["source"], "manual")
        self.assertEqual(setup["scenario_evidence"]["UX-LANG-02A"]["reason"], "single_language")
        self.assertEqual(setup["scenario_evidence"]["SHOP-CURRENCY-01"]["reason"], "single_currency")
        self.assertNotIn("confirmed_variants", self.run_profile("production", environment="production", drain=False)["preflight"])
        production = self.run_profile("production", environment="production")
        self.assertEqual(production["required_variant_confirmations"], ["languages", "currencies"])

    def test_an_unambiguous_survey_still_requires_first_confirmation(self):
        setup = self.run_profile("single", max_pages=5)
        self.assertEqual([setup["site_variants"][kind]["detected_state"] for kind in ("languages", "currencies")],
                         ["single", "single"])
        self.assertEqual(setup["required_variant_confirmations"], ["languages", "currencies"])
        self.assertEqual([item["reason"] for item in setup["configuration_questions"]],
                         ["confirmation_required", "confirmation_required"])
        with Coordinator(self.database) as queue:
            plan = json.loads(queue.get_job("single-web-plan")["artifact"])
            self.assertCountEqual(plan["pending_scenarios"], PROFILE["scenarios"].keys())
            self.assertIsNone(queue.get_job("single-UX-LANG-02A"))

    def test_auth_csrf_conflict_and_stale_confirmation(self):
        self.assertEqual(self.request(auth=False)[0], 401)
        self.assertEqual(self.request(url="/?target=2")[0], 403)
        self.assertEqual(self.request("POST", fields={**self.form("languages", "cs"), "token": "invalid"})[0], 403)
        self.assertEqual(self.request("POST", fields=self.form("languages", "sk"))[0], 422)
        self.assertEqual(self.request("POST", fields=self.form("currencies", "invalid"))[0], 422)
        first = self.form("languages", "cs")
        stale = self.form("currencies", "CZK")
        self.assertEqual(self.request("POST", fields=first)[0], 303)
        self.assertEqual(self.request("POST", fields=stale)[0], 409)
        data, _ = read_confirmation_file(self.test_file, "shop", "test")
        self.assertEqual(data["preflight"]["confirmed_variants"], {"languages": ["cs"]})

    def test_archived_evidence_and_file_scope_binding(self):
        archive = self.root / "archive.sqlite"
        with Coordinator(self.database, archive_path=archive, storage_config=StorageConfig(archive_enabled=True)) as queue:
            self.assertGreater(queue.archive_expired(retention_days=0, now_ts=time.time() + 1)["jobs_moved"], 0)
            self.assertIsNone(queue.get_job("survey-web-setup"))
        self.app = make_app(self.database, self.root, [("shop", "test", self.test_file)], "tester",
                            "fixture-password", archive=archive)
        status, _, _ = self.request("POST", fields=self.form("currencies", "CZK"))
        self.assertEqual(status, 303)
        with self.assertRaisesRegex(ValueError, "must match the project and environment"):
            read_confirmation_file(self.test_file, "shop", "production")

    def test_browser_can_confirm_language_with_keyboard_accessible_form(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(timeout=8000)
            except Error as error:
                if "Executable doesn't exist" in str(error) or "error while loading shared libraries" in str(error):
                    self.skipTest("Chromium or its runtime libraries are unavailable")
                raise
            with make_server("127.0.0.1", 0, self.app) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    page = browser.new_page(http_credentials={"username": "tester", "password": "fixture-password"},
                                            viewport={"width": 390, "height": 850})
                    page.goto(f"http://127.0.0.1:{server.server_port}/")
                    form = page.get_by_role("button", name="Potvrdit jazyky")
                    page.locator("#languages").fill("cs, sk")
                    form.press("Enter")
                    self.assertIn("Jazyky byly potvrzeny", page.get_by_role("status").inner_text())
                    self.assertIn("cs, sk", page.get_by_role("table").inner_text())
                    rendered = page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    self.assertTrue(rendered)
                finally:
                    browser.close()
                    server.shutdown()
                    thread.join()
