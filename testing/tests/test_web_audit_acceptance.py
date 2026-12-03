"""Exercise catalogue profiles against a local site and the shared queue."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from core.coordinator import Coordinator
from core.web_audit.profile import enqueue_profile
from core.web_audit.worker import handle
from core.web_audit.workflow import catalogue_results, enqueue_map


class Site(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/receive/":
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        correlation = parse_qs(body)["correlation_id"][0]
        self.server.receipts[correlation] = self.server.receipts.get(correlation, 0) + 1
        self.respond(b'<h1 id="confirmation">Received</h1>', "text/html")

    def respond(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path in {"/switch/cs/", "/switch/en/", "/switch/sk/"}:
            language = path.path.split("/")[2]
            targets = self.server.language_switch_targets
            alternatives = "".join(f'<link rel="alternate" hreflang="{code}" href="{url}">'
                                   for code, url in targets.items())
            controls = "".join(f'<a href="{url}">{code}</a>' for code, url in targets.items()
                               if code != language and (language, code) != self.server.missing_switch)
            self.respond(f'<html lang="{language}"><head>{alternatives}</head>'
                         f'<body><nav>{controls}</nav><main><h1>Fixture</h1></main></body></html>'.encode(),
                         "text/html")
            return
        if path.path == "/receipt/":
            correlation = parse_qs(path.query)["correlation_id"][0]
            self.respond(json.dumps({"correlation_id": correlation,
                                     "count": self.server.receipts.get(correlation, 0)}).encode(),
                         "application/json")
            return
        if self.path == "/old/":
            self.send_response(301)
            self.send_header("Location", "/en/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        origin = f"http://127.0.0.1:{self.server.server_port}"
        sitemap = (f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                   f'<url><loc>{origin}/en/</loc></url></urlset>').encode()
        if self.path == "/transient/":
            count = getattr(self.server, "transient_visits", 0)
            self.server.transient_visits = count + 1
            if count == 0:
                sleep(.08)
            html = b'<h1 id="failure">Unavailable</h1>' if count == 0 else b'<h1 id="recovered">Ready</h1>'
            self.send_response(503 if count == 0 else 200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        pages = {
            "/consent/": (
                b'<html><body><span id="saved">Rejected</span></body></html>'
                if "choice=rejected" in (self.headers.get("Cookie") or "") else
                b'<html><body><button id="reject" onclick="document.cookie=&quot;choice=rejected; path=/&quot;">Reject</button></body></html>'
            ),
            "/schema/": b'<html><main>Fixture</main><script type="application/ld+json">{"@type":"Organization","name":"Fixture"}</script></html>',
            "/secure/": b'<html><script src="http://mixed.fixture.invalid/app.js"></script><h1>Secure</h1></html>',
            "/isolated/": b'<form method="post" action="/receive/"><input id="correlation" name="correlation_id"><button id="submit-local">Send</button></form>',
            "/shop/": (
                b'<html><body><label>Search <input id="query"></label><label>Filter <input id="filter"></label>'
                b'<button id="submit" onclick="document.getElementById(&quot;result&quot;).hidden=false">Search</button>'
                b'<a id="result" hidden href="/product/">Product</a></body></html>'
            ),
            "/product/": (
                b'<html><body><h1>Product</h1><button id="small" onclick="'
                b'document.getElementById(&quot;variant&quot;).textContent=&quot;Small&quot;;'
                b'document.getElementById(&quot;price&quot;).textContent=&quot;100 in stock&quot;"'
                b'>Small</button><span id="variant">Standard</span><span id="price">200</span>'
                b'<button id="order" aria-label="Order product">Order</button><img id="photo" alt="Product front view"></body></html>'
            ),
            "/sitemap.xml": sitemap,
            "/": (
                b'<html lang="cs"><head><title>Fixture</title>'
                b'<meta name="description" content="Local catalogue fixture">'
               b'<link rel="canonical" href="/"><meta name="robots" content="index,follow">'
               b'<link rel="alternate" hreflang="en" href="/en/"></head>'
                b'<body><style>a:focus-visible {outline:3px solid black}</style>'
                b'<a id="language" href="/en/">English</a>'
                b'<a id="contact" href="/form/">Contact</a><main id="main"></main>'
                b'<script>document.getElementById("main").textContent="Rendered content";</script></body></html>'
            ),
            "/en/": b'<html lang="en"><body><main><h1 id="identity">Fixture</h1></main><nav><p id="localized">Contact us</p></nav></body></html>',
            "/asset.txt": b"Fixture document revision 1",
            "/accessibility/": (
                b'<html lang="en"><style>body{color:rgb(0,0,0);background:rgb(255,255,255)}</style>'
                b'<body><button id="update" onclick="document.getElementById(&quot;status&quot;).textContent=&quot;Updated&quot;">Update</button>'
                b'<div id="status" role="status">Ready</div>'
                b'<form id="form"><label>Required <input id="required" required aria-describedby="error"></label>'
                b'<label>Retained <input id="retained" maxlength="60"></label></form>'
                b'<button id="validate" onclick="document.getElementById(&quot;error&quot;).textContent='
                b'document.getElementById(&quot;required&quot;).validity.valueMissing?&quot;Required field&quot;:&quot;Valid&quot;">Validate</button>'
                b'<p id="error">Unchecked</p></body></html>'
            ),
            "/form/": b'<html lang="cs"><body><form id="contact-form"><input name="name"></form></body></html>',
        }
        html = pages.get(self.path, b'<html><body><h1>Missing</h1><a id="back-home" href="/">Home</a></body></html>')
        self.send_response(200 if self.path in pages else 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def log_message(self, *_):
        pass


def eq(expected):
    return {"operator": "eq", "expected": expected}


class CatalogueAcceptanceTests(TestCase):
    def test_selected_checks_from_collection_to_catalogue_report(self):
        try:
            from playwright.sync_api import sync_playwright
        except ModuleNotFoundError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium is not installed")

        with ThreadingHTTPServer(("127.0.0.1", 0), Site) as site, TemporaryDirectory() as root, Coordinator() as queue:
            site.receipts = {}
            thread = Thread(target=site.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{site.server_port}/"
                scope = {"site_id": "fixture", "run_id": "acceptance", "environment": "test",
                         "allowed_hosts": ["127.0.0.1"], "allowed_ports": [site.server_port], "primary_url": url}
                def probe(measurement, expected, location=None, **settings):
                    return {"measurement": measurement, "equals": expected, "url": location or url, **settings}

                scope["browser_profiles"] = {"mobile": {"engine": "chromium", "viewport": {"width": 320, "height": 640}}}
                def journey(url_path, criteria, *checkpoints, **options):
                    return {"url": url + url_path, "applicable": criteria, "interaction": {
                        "action": "criterion_journey",
                        "expected": {"checkpoints": list(checkpoints), **options},
                    }}

                scenarios = {
                    "WEB-FORM-03": {
                        "url": url + "isolated/",
                        "profile_context": {"authorized_test_form": True, "isolated_recipient": True,
                                            "correlation_id": "fixture-only"},
                        "applicable": {"C1": eq(True), "C2": eq(True)},
                        "interaction": {"action": "isolated_form_submission", "expected": {
                            "post_url": url + "receive/", "receipt_url": url + "receipt/",
                            "correlation_selector": "#correlation", "submit_selector": "#submit-local",
                            "confirmation_selector": "#confirmation", "confirmation_text": "Received",
                        }},
                    },
                    "WEB-UX-02": journey("", {"C1": eq(True), "C2": eq(True)},
                        {"criterion": "C1", "action": "navigate", "url": url + "transient/", "selector": "#failure"},
                        {"criterion": "C2", "action": "reload", "selector": "#recovered"}),
                    "UX-WIKI-01": journey("shop/", {"C1": eq("Product"), "C2": eq(url + "product/")},
                        {"criterion": "C1", "action": "fill", "action_selector": "#query", "value": "Product",
                         "selector": "#query"},
                        {"criterion": "C1", "action": "click", "action_selector": "#submit",
                         "selector": "#result", "measurement": "text"},
                        {"criterion": "C2", "action": "click", "action_selector": "#result",
                         "selector": "h1", "measurement": "url"}),
                    "SEO-CONTENT-01": {
                        "url": url + "en/",
                        "applicable": {"C1": eq("Fixture"), "C2": eq("Contact us")},
                        "measurements": {
                            "C1": {"measurement": "html.main_text", "url": url + "en/"},
                            "C2": {"measurement": "html.selector_text", "url": url + "en/", "selector": "#localized"},
                        },
                    },
                    "WEB-PERF-01": journey("", {"C1": eq(True), "C2": {"operator": "max", "expected": 5000}},
                        {"criterion": "C1", "selector": "#main", "measurement": "navigation_provenance"},
                        {"criterion": "C2", "selector": "#main", "measurement": "load_ms"}),
                    "UX-WIKI-02": journey("product/", {"C1": eq("Small"), "C2": eq("100 in stock"), "C3": eq(True)},
                        {"criterion": "C1", "action": "click", "action_selector": "#small",
                         "selector": "#variant", "measurement": "text"},
                        {"criterion": "C2", "selector": "#price", "measurement": "text"},
                        {"criterion": "C3", "selector": "#order:enabled"}),
                    "UX-A11Y-01": journey("accessibility/", {"C1": eq("Required field"), "C2": eq(True)},
                        {"criterion": "C1", "action": "click", "action_selector": "#validate",
                         "selector": "#error", "measurement": "text"},
                        {"criterion": "C2", "selector": "#required", "measurement": "field_has_error_description",
                         "error_id": "error"}),
                    "WEB-ERR-01": {
                        **journey("missing/", {"C1": eq(404), "C2": eq(url)},
                            {"criterion": "C2", "action": "click", "action_selector": "#back-home",
                             "selector": "#main", "measurement": "url"}, observe_error_pages=True),
                        "measurements": {"C1": {"measurement": "http.status", "url": url + "missing/"}},
                    },
                    "UX-A11Y-05": journey("product/", {
                            "C1": eq('- heading "Product" [level=1]'), "C2": eq('- button "Order product": Order'),
                            "C3": eq('- img "Product front view"')},
                        {"criterion": "C1", "selector": "h1", "measurement": "accessible_snapshot"},
                        {"criterion": "C2", "selector": "#order", "measurement": "accessible_snapshot"},
                        {"criterion": "C3", "selector": "#photo", "measurement": "accessible_snapshot"}),
                    "UX-L10N-03": {
                        "url": url + "en/",
                        "applicable": {"C1": eq(True)},
                        "measurements": {"C1": {"all": [
                            probe("html.lang", "en", url + "en/"),
                            probe("html.selector_text", "Contact us", url + "en/", selector="#localized"),
                        ]}},
                    },
                    "WEB-FORM-04": {
                        "url": url + "accessibility/",
                        "applicable": {"C1": eq(True)},
                        "measurements": {"C1": {"all": [
                            probe("html.selector_count", 1, url + "accessibility/", selector="#form input[required]"),
                            probe("html.selector_attribute", "60", url + "accessibility/",
                                  selector="#retained", attribute="maxlength"),
                        ]}},
                    },
                    "UX-A11Y-02": {
                        "browser_profile": "mobile",
                        "applicable": {"C1": eq("Rendered content"), "C2": eq(True), "C3": eq(False)},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "selector": "#main", "measurement": "text"},
                            {"criterion": "C3", "selector": "body", "measurement": "horizontal_overflow"},
                            {"criterion": "C2", "action": "click", "action_selector": "#contact",
                             "selector": "#contact-form"},
                        ]}},
                    },
                    "UX-WIKI-06": {
                        "browser_profile": "mobile",
                        "applicable": {"C1": eq(True), "C2": eq(url + "form/"), "C3": eq(True)},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "action": "click", "action_selector": "#contact",
                             "selector": "#contact-form"},
                            {"criterion": "C2", "selector": "#contact-form", "measurement": "url"},
                            {"criterion": "C3", "selector": "#contact-form input[name=name]"},
                        ]}},
                    },
                    "SEO-TECH-01": {
                        "applicable": {"C1": eq(True), "C2": eq(True), "C3": eq(True)},
                        "measurements": {
                            "C1": {"all": [probe("http.status", 200), probe("http.final_url", url)]},
                            "C2": {"all": [probe("html.canonical_href", "/"),
                                           probe("html.robots_directives", ["follow", "index"])]},
                            "C3": {"all": [probe("file.sitemap_urls", [url + "en/"], url + "sitemap.xml"),
                                           probe("html.hreflang_targets", {"en": url + "en/"}),
                                           probe("html.link_target_present", True, target=url + "en/")]},
                        },
                    },
                    "SEO-MIG-01": {
                        "url": url + "old/",
                        "applicable": {"C1": eq(url + "en/"), "C2": eq(1), "C3": eq(True)},
                        "measurements": {
                            "C1": {"measurement": "http.final_url", "url": url + "old/"},
                            "C2": {"measurement": "http.redirect_count", "url": url + "old/"},
                            "C3": {"all": [probe("file.sitemap_urls", [url + "en/"], url + "sitemap.xml"),
                                           probe("html.link_target_present", True, target=url + "en/")]},
                        },
                    },
                    "SEO-LINK-01": {
                        "applicable": {"C1": eq(True)},
                        "measurements": {"C1": {"all": [
                            probe("html.link_target_present", True, target=url + "en/"),
                            probe("http.status", 200, url + "en/"),
                            probe("html.anchor_present", True, url + "en/", anchor="identity"),
                        ]}},
                    },
                    "SEO-TECH-06": {
                        "applicable": {"C1": eq(True)},
                        "measurements": {"C1": {"all": [
                            probe("html.link_target_present", True, target=url + "form/"),
                            probe("html.selector_count", 1, url + "form/", selector="#contact-form"),
                        ]}},
                    },
                    "UX-WIKI-09": {
                        "applicable": {"C1": eq(True), "C2": eq(True), "C3": eq(True)},
                        "interaction": {"action": "keyboard_journey", "expected": {"checkpoints": [
                            {"key": "Tab", "selector": "#language", "focused": True, "focus_outline": True,
                             "goal": "destination"},
                            {"key": "Tab", "selector": "#contact", "focused": True, "goal": "exit"},
                        ]}},
                    },
                    "UX-LANG-01": {
                        "applicable": {"C1": eq(True), "C2": eq(True)},
                        "interaction": {"action": "language_switch", "expected": {
                            "switch_selector": "#language", "target_url": url + "en/",
                            "target_lang": "en", "identity_selector": "#identity",
                        }},
                    },
                    "SEO-TECH-04": {
                        "applicable": {"C1": eq("Fixture"), "C2": eq("Local catalogue fixture")},
                        "measurements": {"C1": {"measurement": "html.title"}, "C2": {
                            "measurement": "html.selector_attribute", "selector": "meta[name=description]",
                            "attribute": "content",
                        }},
                    },
                    "WEB-FORM-01": {
                        "applicable": {"C1": eq(True)},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "action": "click", "action_selector": "#contact",
                             "selector": "#contact-form"},
                        ]}},
                    },
                    "SEO-CONTENT-02": {
                        "url": url + "en/",
                        "applicable": {"C1": eq("Fixture")},
                        "measurements": {"C1": {"measurement": "html.main_text", "url": url + "en/"}},
                    },
                    "WEB-ASSET-01": {
                        "url": url + "asset.txt",
                        "applicable": {"C1": eq(sha256(b"Fixture document revision 1").hexdigest())},
                        "measurements": {"C1": {"measurement": "file.sha256", "url": url + "asset.txt"}},
                    },
                    "WEB-UX-03": {
                        "url": url + "form/",
                        "applicable": {"C1": eq(True), "C2": eq(True)},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "selector": "#contact-form"},
                            {"criterion": "C2", "action": "navigate", "url": url, "selector": "#contact"},
                            {"criterion": "C2", "action": "back", "selector": "#contact-form"},
                            {"criterion": "C2", "action": "reload", "selector": "#contact-form"},
                        ]}},
                    },
                    "UX-A11Y-03": {
                        "url": url + "accessibility/",
                        "applicable": {"C1": eq("Updated"), "C2": eq(True)},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "action": "click", "action_selector": "#update",
                             "selector": "#status", "measurement": "text"},
                            {"criterion": "C2", "selector": "#status", "measurement": "live_region"},
                        ]}},
                    },
                    "UX-A11Y-04": {
                        "url": url + "accessibility/",
                        "applicable": {"C1": {"operator": "min", "expected": 4.5}},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "selector": "#status", "measurement": "visible_text_contrast"},
                        ]}},
                    },
                    "WEB-FORM-02": {
                        "url": url + "accessibility/",
                        "applicable": {"C1": eq("Required field"), "C2": eq("Keep this")},
                        "interaction": {"action": "criterion_journey", "expected": {"checkpoints": [
                            {"criterion": "C1", "action": "fill", "action_selector": "#retained",
                             "value": "Keep this", "selector": "#retained"},
                            {"criterion": "C1", "action": "click", "action_selector": "#validate",
                             "selector": "#error", "measurement": "text"},
                            {"criterion": "C2", "action": "fill", "action_selector": "#required",
                             "value": "Corrected", "selector": "#retained", "measurement": "input_value"},
                        ]}},
                    },
                    "SEO-TECH-03": {
                        "applicable": {"C1": eq("Rendered content"), "C2": eq("/form/")},
                        "measurements": {
                            "C1": {"measurement": "rendered_dom.selector_text", "selector": "#main"},
                            "C2": {"measurement": "rendered_dom.selector_attribute", "selector": "#contact",
                                   "attribute": "href"},
                        },
                    },
                }
                scenarios.update({
                    "WEB-NAV-01": journey("", {"C1": eq(True), "C2": eq(url + "form/")},
                        {"criterion": "C1", "action": "click", "action_selector": "#contact",
                         "selector": "#contact-form"},
                        {"criterion": "C2", "selector": "#contact-form", "measurement": "url"}),
                    "WEB-CONSENT-01": {
                        "url": url + "consent/",
                        "applicable": {"C1": eq(True), "C2": eq(True)},
                        "interaction": {"action": "reject_consent", "expected": {
                            "reject_selector": "#reject", "rejected_state_selector": "#saved",
                            "measurement_cookie_prefixes": ["tracker_"],
                        }},
                    },
                    "SEO-TECH-02": {
                        "url": url + "schema/",
                        "applicable": {"C1": eq(True), "C2": eq(True)},
                        "measurements": {
                            "C1": {"measurement": "html.json_ld_properties_match", "url": url + "schema/",
                                   "properties": {"@type": "Organization", "name": "Fixture"}},
                            "C2": {"all": [probe("html.selector_text", "Fixture", url + "schema/", selector="main"),
                                           probe("html.json_ld_properties_match", True, url + "schema/",
                                                 properties={"@type": "Organization", "name": "Fixture"})]},
                        },
                    },
                })
                with sync_playwright() as playwright:
                    firefox_installed = Path(playwright.firefox.executable_path).exists()
                if firefox_installed:
                    scope["browser_profiles"]["firefox"] = {"engine": "firefox"}
                    scenarios["WEB-UX-01"] = {
                        "applicable": {"C1": eq(True)},
                        "interaction": {"action": "cross_browser_journey", "expected": {
                            "browser_profiles": ["default", "firefox"],
                            "checkpoints": [
                                {"action": "click", "action_selector": "#contact", "selector": "#contact-form"},
                            ],
                        }},
                    }
                from core.web_audit.scenarios import load_catalog
                excluded = {"WEB-HTTP-01", "UX-LANG-02"} | (set() if firefox_installed else {"WEB-UX-01"})
                existing = {key for key, entry in load_catalog().items() if not entry.get("implementation_batch")}
                self.assertEqual(set(scenarios), existing - excluded)
                with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                    plan = enqueue_profile(queue, scope, {
                        "scenarios": scenarios, "preflight": {"website_type": "fixture", "max_pages": 50},
                        "finalize_report": True,
                    })
                    while job := queue.claim("acceptance"):
                        self.assertTrue(handle(queue, job))
                setup = queue.get_job(plan["setup_job_id"])
                self.assertEqual(setup["verdict"], "SPLNĚNO")
                report_job = queue.get_job(json.loads(setup["artifact"])["report_job_id"])
                self.assertEqual(report_job["verdict"], "SPLNĚNO")
                report = catalogue_results(queue, plan["jobs"])
                for identity in scenarios:
                    with self.subTest(scenario=identity):
                        self.assertEqual(report[identity]["verdict"], "SPLNĚNO")
                        self.assertTrue(all(c["evidence"] for c in report[identity]["result"]["criteria"]))
                self.assertEqual(site.receipts, {"fixture-only": 1})
                self.assertEqual(sum(row["state"] == "NESPUŠTĚNO" for row in report.values()), 58 - len(scenarios))
            finally:
                site.shutdown()


    def test_https_with_browser_blocked_mixed_content(self):
        try:
            from playwright.sync_api import sync_playwright
        except ModuleNotFoundError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium is not installed")
        openssl = shutil.which("openssl")
        git_ssl = Path("C:/Program Files/Git/usr/bin/openssl.exe")
        if not openssl and git_ssl.exists():
            openssl = str(git_ssl)
        if not openssl:
            self.skipTest("OpenSSL is needed for the loopback TLS fixture")
        with TemporaryDirectory() as root, ThreadingHTTPServer(("127.0.0.1", 0), Site) as site, Coordinator() as queue:
            certificate, key = Path(root) / "cert.pem", Path(root) / "key.pem"
            subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(certificate)], check=True, capture_output=True)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate, key)
            site.socket = tls.wrap_socket(site.socket, server_side=True)
            Thread(target=site.serve_forever, daemon=True).start()
            try:
                url = f"https://127.0.0.1:{site.server_port}/secure/"
                scope = {"site_id": "tls-fixture", "run_id": "tls", "environment": "test",
                         "allowed_hosts": ["127.0.0.1"], "allowed_ports": [site.server_port], "primary_url": url}
                blocked = "http://mixed.fixture.invalid/app.js"
                criteria = {"C1": eq(True), "C2": eq({"declared_active": [blocked], "declared_passive": [],
                                                      "browser_blocked": [blocked]})}
                profile = {"scenarios": {"WEB-HTTP-01": {"applicable": criteria, "interaction": {
                    "action": "secure_navigation", "expected": {"target_url": url},
                }}}}
                with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root,
                                              "NODE_EXTRA_CA_CERTS": str(certificate), "SSL_CERT_FILE": str(certificate)}):
                    plan = enqueue_profile(queue, scope, profile)
                    for _ in range(3):
                        self.assertTrue(handle(queue, queue.claim("tls")))
                row = catalogue_results(queue, plan["jobs"])["WEB-HTTP-01"]
                self.assertEqual(row["verdict"], "SPLNĚNO", row)
                self.assertTrue(all(item["evidence"] for item in row["result"]["criteria"]))
            finally:
                site.shutdown()


    def test_translation_uses_project_route_and_all_linked_languages(self):
        base = "https://fixture.invalid/"
        urls = {lang: base + lang + "/" for lang in ("cs", "en", "sk")}
        texts = {"cs": "Otevřeno v pondělí", "en": "Open on Monday", "sk": "V pondelok je zatvorené"}
        links = "".join(f'<link rel="alternate" hreflang="{lang}" href="{url}">'
                        for lang, url in urls.items())
        pages = {url: {"html": f'<html lang="{lang}"><head>{links}</head><main>{texts[lang]}</main></html>'.encode()}
                 for lang, url in urls.items()}
        scope = {"site_id": "translations", "environment": "test", "run_id": "translations",
                 "allowed_hosts": ["fixture.invalid"], "primary_url": urls["cs"], "content_languages": list(urls)}
        route = {"provider": "local", "model": "qwen3.5:4b", "max_tokens": 70}
        profile = {"llm_routing": {"defaults": route}, "scenarios": {
            "UX-LANG-02": {"applicable": {"C1": eq(True), "C2": {
                "operator": "content", "expected": "Opening hours must agree in all versions",
            }}},
        }}

        def generate(prompt):
            contradictory = "zatvorené" in prompt
            status = "FAIL" if contradictory else "PASS"
            return json.dumps({"status": status, "reason": "Fixture verdict"})

        with TemporaryDirectory() as root, Coordinator() as queue:
            with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.worker.collect", side_effect=lambda _scope, url, *_args: pages[url]
            ), patch("core.web_audit.content_review.local_generator", return_value=generate) as provider:
                enqueue_map(queue, "map", scope, [{"url": url, "source": "fixture", "status": 200}
                                                    for url in urls.values()], coverage={"observed": 3})
                self.assertTrue(handle(queue, queue.claim("fixture")))
                plan = enqueue_profile(queue, scope, profile, map_job_id="map")
                for _ in range(3):
                    self.assertTrue(handle(queue, queue.claim("fixture")))
            provider.assert_called_once_with(route)
            row = catalogue_results(queue, plan["jobs"])["UX-LANG-02"]
            result = row["result"]
            self.assertEqual(row["verdict"], "NESPLNĚNO")
            self.assertEqual(result["language_comparison"]["compared_pairs"], 3)
            self.assertEqual(result["criteria"][1]["review_details"]["confirmed_fields"], 1)
            self.assertEqual(len(result["criteria"][1]["review_details"]["findings"]), 2)


    def test_translation_reuses_finished_item_after_worker_restart(self):
        base = "https://fixture.invalid/"
        urls = [base + "cs", base + "en"]
        links = "".join(f'<link rel="alternate" hreflang="{lang}" href="{url}">'
                        for lang, url in zip(("cs", "en"), urls))
        pages = {url: {"html": (f'<html lang="{lang}"><head>{links}<title>Title</title>'
                               f'</head><main>Body</main></html>').encode()}
                 for lang, url in zip(("cs", "en"), urls)}
        scope = {"site_id": "translations", "environment": "test", "run_id": "restart",
                 "allowed_hosts": ["fixture.invalid"], "primary_url": urls[0]}
        route = {"provider": "local", "model": "fixture", "max_tokens": 70}
        profile = {"llm_routing": {"defaults": route}, "scenarios": {
            "UX-LANG-02": {"applicable": {"C1": eq(True), "C2": {
                "operator": "content", "expected": "Same meaning",
            }}},
        }}
        with TemporaryDirectory() as root:
            database = os.path.join(root, "hot.db")
            with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.worker.collect", side_effect=lambda _scope, url, *_args: pages[url]
            ), patch("core.web_audit.content_review.local_generator") as provider:
                success = json.dumps({"status": "PASS", "reason": "Fixture verdict"})
                calls = []

                def interrupted(prompt):
                    calls.append(prompt)
                    if len(calls) == 2:
                        raise InterruptedError("worker stopped")
                    return success

                provider.return_value = interrupted
                with Coordinator(database) as queue:
                    enqueue_map(queue, "map", scope, [{"url": url, "source": "fixture", "status": 200}
                                                        for url in urls], coverage={"observed": 2})
                    self.assertTrue(handle(queue, queue.claim("fixture")))
                    plan = enqueue_profile(queue, scope, profile, map_job_id="map")
                    identity = plan["jobs"]["UX-LANG-02"]
                    for _ in range(2):
                        self.assertTrue(handle(queue, queue.claim("fixture")))
                    first = queue.claim("first-worker")
                    with self.assertRaises(InterruptedError):
                        handle(queue, first)
                    live = catalogue_results(queue, plan["jobs"])["UX-LANG-02"]
                    self.assertEqual(live["state"], "running")
                    self.assertEqual(live["items"], {"total": 2, "completed": 1, "pending": 1})

                with Coordinator(database) as queue:
                    queue.db.execute("UPDATE job SET lease_until=0 WHERE id=?", (identity,))
                    self.assertTrue(queue.recover(identity, first["token"],
                                                               stopped=True, safe_to_retry=True))
                    queue.db.execute("UPDATE job SET ready_at=0 WHERE id=?", (identity,))
                    resumed = queue.claim("replacement-worker")
                    pending, *_ = next(queue.task_items(identity, pending_only=True))
                    self.assertFalse(queue.finish_task_item(identity, first["token"], pending, {"status": "PASS"}))
                    provider.return_value = lambda prompt: calls.append(prompt) or success
                    self.assertTrue(handle(queue, resumed))
                    self.assertEqual(calls, [calls[0], calls[1], calls[1]])
                    result = catalogue_results(queue, plan["jobs"])["UX-LANG-02"]
                    self.assertEqual(result["verdict"], "SPLNĚNO")
                    self.assertEqual(result["result"]["language_comparison"]["items"],
                                     {"total": 2, "completed": 2, "pending": 0})


    def test_mapped_measurement_reports_failure_on_second_content_url(self):
        base = "https://fixture.invalid/"
        pages = {
            base + "first/": {"html": b"<main><h1>First</h1><h2>Section</h2></main>"},
            base + "second/": {"html": b"<main><h1>Second</h1><h3>Skipped level</h3></main>"},
        }
        scope = {"site_id": "headings", "environment": "test", "run_id": "headings",
                 "allowed_hosts": ["fixture.invalid"], "primary_url": base + "first/"}
        config = {"scenarios": {"UX-A11Y-05": {"applicable": {"C1": eq(True), "C2": eq(True), "C3": eq(True)},
                   "measurements": {"C1": {"each_mapped_page": {
                       "measurement": "html.heading_sequence_valid", "equals": True,
                   }}}}}}
        with TemporaryDirectory() as root, Coordinator() as queue:
            with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root}), patch(
                "core.web_audit.worker.collect", side_effect=lambda _scope, url, *_args: pages[url]
            ):
                enqueue_map(queue, "map", scope, [{"url": url, "source": "fixture", "status": 200}
                                                    for url in pages], coverage={"observed": 2})
                self.assertTrue(handle(queue, queue.claim("fixture")))
                plan = enqueue_profile(queue, scope, config, map_job_id="map")
                for _ in range(2):
                    self.assertTrue(handle(queue, queue.claim("fixture")))
            row = catalogue_results(queue, plan["jobs"])["UX-A11Y-05"]
            criterion = row["result"]["criteria"][0]
            self.assertEqual(criterion["coverage"]["examined_captured_pages"], 2)
            self.assertEqual(criterion["coverage"]["failures"][0]["url"], base + "second/")
            self.assertEqual(criterion["verdict"], "NESPLNĚNO")


    def test_mapped_language_switch_checks_all_six_directions(self):
        try:
            from playwright.sync_api import sync_playwright
        except ModuleNotFoundError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium is not installed")
        with ThreadingHTTPServer(("127.0.0.1", 0), Site) as site, TemporaryDirectory() as root, Coordinator() as queue:
            base = f"http://127.0.0.1:{site.server_port}/"
            urls = {code: f"{base}switch/{code}/" for code in ("cs", "en", "sk")}
            site.language_switch_targets = urls
            site.missing_switch = ("sk", "cs")
            Thread(target=site.serve_forever, daemon=True).start()
            try:
                scope = {"site_id": "language-switch", "environment": "test", "run_id": "switch",
                         "allowed_hosts": ["127.0.0.1"], "allowed_ports": [site.server_port],
                         "primary_url": urls["cs"], "content_languages": list(urls)}
                config = {"scenarios": {"UX-LANG-01": {
                    "variant": "mapped", "applicable": {"C1": eq(True), "C2": eq(True)},
                }}}
                with patch.dict(os.environ, {"CODEX_WEB_AUDIT_ARTIFACTS": root}):
                    enqueue_map(queue, "map", scope, [{"url": url, "source": "fixture", "status": 200}
                                                        for url in urls.values()], coverage={"observed": 3})
                    self.assertTrue(handle(queue, queue.claim("fixture")))
                    plan = enqueue_profile(queue, scope, config, map_job_id="map")
                    for _ in range(3):
                        self.assertTrue(handle(queue, queue.claim("fixture")))
                row = catalogue_results(queue, plan["jobs"])["UX-LANG-01"]
                switches = row["result"]["criteria"][0]["coverage"]["directions"]
                self.assertEqual(len(switches), 6)
                self.assertEqual(sum(item["state"] == "SPLNĚNO" for item in switches), 5)
                failure = next(item for item in switches if item["state"] == "NESPLNĚNO")
                self.assertEqual((failure["source_language"], failure["target_language"]), ("sk", "cs"))
                self.assertEqual(failure["reason"], "switch_control_missing")
            finally:
                site.shutdown()
