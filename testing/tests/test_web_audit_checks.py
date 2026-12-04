from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
from urllib.parse import urlsplit
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch

from core.web_audit.transport import browser_collect, http_collect


HOST = "https://example.invalid"
SHORT = "<main>Short</main>"


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.visited.append(self.path)
        if self.path in {"/docs/redirect", "/docs/out"}:
            self.send_response(302)
            self.send_header("Location", "/docs/page" if self.path.endswith("redirect") else "/elsewhere")
            self.end_headers()
            return
        body = (b"<html><body><h1>Source</h1>"
                b"<script>document.querySelector('h1').textContent='Rendered'</script>"
                b"<img src='/elsewhere'><a href='/docs/child'>Child</a></body></html>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "sample=never-record-this; Secure; HttpOnly; SameSite=Lax")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return


@contextmanager
def fixture():
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler) as server:
        server.visited = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class CaptureTransportTests(TestCase):
    def test_http_scope_redirect_and_cookie_redaction(self):
        with fixture() as (server, url):
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port], "path_prefixes": ["/docs"]}
            captured = http_collect(scope, url + "/docs/redirect", ("http", "html"))
            data = json.loads(captured["http"])
            self.assertEqual(data["final_url"], url + "/docs/page")
            self.assertEqual(data["redirects"][0]["status"], 302)
            self.assertTrue(data["cookies"][0]["http_only"])
            self.assertNotIn(b"never-record-this", captured["http"])
            self.assertIn(b"<h1>Source</h1>", captured["html"])
            with self.assertRaises(ValueError):
                http_collect(scope, url + "/docs/out", ("http", "html"))
            self.assertNotIn("/elsewhere", server.visited)

    def test_default_queue_worker_publishes_local_http_evidence(self):
        from core.coordinator import Coordinator
        from core.web_audit.worker import handle
        from core.web_audit.workflow import enqueue_capture, read_snapshot, resolve_artifact

        with fixture() as (_, url), TemporaryDirectory() as directory, Coordinator() as queue:
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port],
                     "site_id": "fixture", "environment": "test", "run_id": "r1"}
            target = url + "/docs/page"
            identity = enqueue_capture(queue, scope, [{"url": target, "kinds": ["http", "html"]}])
            with patch.dict("os.environ", {"CODEX_WEB_AUDIT_ARTIFACTS": directory}):
                self.assertTrue(handle(queue, queue.claim("capture")))
            manifest = read_snapshot(queue, identity)
            self.assertIn(b"<h1>Source</h1>", resolve_artifact(directory, manifest, target, "default", "html"))

    def test_http_body_limit_retains_only_metadata(self):
        with fixture() as (_, url):
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port]}
            self.assertEqual(set(http_collect(scope, url + "/docs/page", ("http", "html"), max_bytes=16)),
                             {"http"})

    @skipUnless(find_spec("bs4"), "install the web-audit extra")
    def test_local_discovery_is_bounded_and_preserves_observed_html(self):
        from core.web_audit.capture import read_blob
        from core.web_audit.discovery import discover_map

        with fixture() as (server, url), TemporaryDirectory() as directory:
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port], "path_prefixes": ["/docs"],
                     "site_id": "fixture", "environment": "test", "run_id": "r1"}
            result = discover_map(directory, scope, [url + "/docs/page"], http_collect, max_pages=2)
            self.assertEqual([row["url"] for row in result["inventory"]],
                             [url + "/docs/page", url + "/docs/child"])
            self.assertTrue(result["coverage"]["limit_reached"])
            self.assertIn(b"<h1>Source</h1>", read_blob(directory, result["artifacts"][0]["sha256"]))
            self.assertNotIn("/elsewhere", server.visited)

    @skipUnless(find_spec("bs4"), "install the web-audit extra")
    def test_discovery_continues_after_non_html_and_rejected_markup(self):
        from bs4 import BeautifulSoup
        from bs4.exceptions import ParserRejectedMarkup
        from core.web_audit.discovery import MappingErrorLimit, discover_map

        urls = [HOST + path for path in ("/binary", "/invalid", "/page")]
        scope = {"allowed_hosts": ["example.invalid"], "site_id": "fixture",
                 "environment": "test", "run_id": "r1"}

        def fetch(_scope, url, _kinds):
            headers = {"content-type": "application/pdf"} if url == urls[0] else {}
            raw = b"invalid" if url != urls[2] else b'<html lang="cs"></html>'
            return {"http": json.dumps({"final_url": url, "status": 200, "headers": headers}),
                    "html": raw}

        with TemporaryDirectory() as directory, patch(
            "core.web_audit.discovery.BeautifulSoup",
            side_effect=[ParserRejectedMarkup("fixture"), BeautifulSoup(b'<html lang="cs"></html>', "html.parser")],
        ) as parser:
            result = discover_map(directory, scope, urls, fetch, error_limit=2)
        self.assertEqual(parser.call_count, 2)
        self.assertEqual(result["coverage"]["unavailable"], urls[:2])
        self.assertEqual([row["html_gap"] for row in result["inventory"][:2]],
                         ["non_html_content_type", "html_parser_rejected"])
        self.assertEqual(result["inventory"][2]["html_lang"], "cs")
        self.assertEqual([row["url"] for row in result["artifacts"]], urls[2:])

        def broken_fetch(_scope, _url, _kinds):
            raise OSError("fixture")

        with TemporaryDirectory() as directory:
            with self.assertRaises(MappingErrorLimit) as failure:
                discover_map(directory, scope, urls, broken_fetch, error_limit=2)
        self.assertEqual(failure.exception.details,
                         {"error_count": 2, "error_limit": 2, "last_reason": "fetch_failed"})

    @skipUnless(find_spec("playwright"), "install browser support")
    def test_browser_source_and_dom_share_a_navigation(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            from pathlib import Path
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("install Chromium with python -m playwright install chromium")
        with fixture() as (server, url):
            scope = {"allowed_hosts": ["127.0.0.1"], "allowed_ports": [urlsplit(url).port], "path_prefixes": ["/docs"]}
            result = browser_collect(scope, url + "/docs/page", ("html", "rendered_dom"))
            self.assertIn(b"<h1>Source</h1>", result["html"])
            self.assertIn(b"<h1>Rendered</h1>", result["rendered_dom"])
            self.assertEqual(server.visited.count("/docs/page"), 1)
            self.assertNotIn("/elsewhere", server.visited)


@skipUnless(find_spec("bs4"), "install the web-audit extra")
class DiagnosticBlockTests(TestCase):
    def test_base_and_extended_blocks_with_local_fixtures(self):
        from core.web_audit.suite import BLOCKS, evaluate_block

        map_inputs = {"urls": [HOST], "run_id": "fixture", "entity_key": "fixture",
                      "robots": {"status": 200, "body": "User-agent: *\nAllow: /\nSitemap: /sitemap.xml"},
                      "sitemap": {"status": 200, "body": "<urlset><url><loc>https://example.invalid</loc></url></urlset>"}}
        sample_headers = {key: "fixture" for key in
                          ("strict-transport-security", "content-security-policy", "x-content-type-options")}
        headers = {"final_url": HOST, "html_text": SHORT, "headers": sample_headers, "cookies": []}
        cookie = {"banner_visible": True, "has_reject_control": True, "cookies_before": [],
                  "cookies_after_reject": [], "cookies_after_reload": []}
        seo = {"status_code": 200, "html_text": '<html lang="cs"><title>Example product page title</title>'
               '<meta name="description" content="Description with a suitable length for the shared audit fixture.">',
               "current_url": HOST, "canonical_url": HOST, "locale": "cs"}
        form = {"html_text": '<form action="/contact" method="post"><label for="message">Question</label>'
                            '<textarea id="message" maxlength="400"></textarea><button type="submit">Send</button></form>'}
        link = {"base_url": HOST, "html_text": '<a href="/docs">Docs</a>',
                "known_statuses": {HOST + "/docs": 200}, "probe_results": {}}
        graph = {"root_url": HOST, "all_urls": [HOST], "internal_edges": {}, "nav_item_counts_by_url": {HOST: 3}}
        browser = {"url": HOST, "rendered": True, "h1": "Example", "clickable_ok": True}
        cases = {
            "A1": (map_inputs, map_inputs | {"robots": {"status": 404, "body": ""}}),
            "A2": (headers, headers | {"final_url": "http://example.invalid"}),
            "A3": (cookie, cookie | {"cookies_after_reload": [{"name": "_ga_fixture"}]}),
            "B1": (seo, seo | {"response_headers": {"X-Robots-Tag": "noindex"}}),
            "B2": ({"html_text": "<h1>Title</h1>"}, {"html_text": "<h1>Title</h1><img>"}),
            "B3": ({"html_text": '<script type="application/ld+json">{"@type":"Article"}</script>'},
                   {"html_text": '<script type="application/ld+json">invalid</script>'}),
            "B4": ({"html_text": "<main>" + "Fixture " * 90 + "</main>"}, {"html_text": SHORT}),
            "C1": ({"viewport_results": [{"viewport": "mobile", "scroll_width": 390, "client_width": 390}]},
                   {"viewport_results": [{"viewport": "mobile", "scroll_width": 450, "client_width": 390}]}),
            "C2": ({"html_text": "<main>Produkt funguje.</main>", "locale": "cs"},
                   {"html_text": "<main>Lorem ipsum</main>", "locale": "cs"}),
            "C3": (form, {"html_text": '<form action="/contact"><input name="message"></form>'}),
            "D1": (link, link | {"known_statuses": {HOST + "/docs": 404}}),
            "D2": ({"html_text": '<form method="get"></form>'},
                   {"html_text": '<form method="post"></form>'}),
            "E1": ({"interactive_elements_mobile": [{"width": 40, "height": 40}],
                    "not_found_status": 404, "has_not_found_nav": True},
                   {"interactive_elements_mobile": [{"width": 40, "height": 40}],
                    "not_found_status": 200, "has_not_found_nav": True}),
            "E2": (graph, graph | {"nav_item_counts_by_url": {HOST: 0}}),
            "E3": ({"chromium_runs": [browser], "other_browser_runs": [browser]},
                   {"chromium_runs": [browser], "other_browser_runs": [browser | {"rendered": False}]}),
        }
        self.assertEqual(cases.keys(), BLOCKS.keys())
        for block, (good, bad) in cases.items():
            with self.subTest(block=block):
                self.assertEqual(evaluate_block(block, inputs=good, complete=True, evidence=["fixture"])["verdict"],
                                 "SPLNĚNO")
                self.assertEqual(evaluate_block(block, inputs=bad, complete=True, evidence=["fixture"])["verdict"],
                                 "NESPLNĚNO")
                self.assertEqual(evaluate_block(block, inputs=good)["verdict"], "NEOVĚŘENO")
        self.assertEqual(evaluate_block("D1", inputs=link | {"known_statuses": {}}, complete=True,
                                        evidence=["fixture"])["verdict"], "NEOVĚŘENO")
