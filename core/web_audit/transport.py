"""Bounded, read-only HTTP and browser adapters for the capture planner."""

from email.message import Message
from http.cookies import SimpleCookie, CookieError
import json
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .capture import scoped_url


HEADERS = frozenset(("content-type", "content-length", "content-language", "strict-transport-security",
                     "content-security-policy", "x-frame-options", "x-content-type-options",
                     "referrer-policy", "x-robots-tag", "permissions-policy"))


def _metadata(url, status, headers, redirects):
    cookies = []
    values = headers.get_all("set-cookie", []) if isinstance(headers, Message) else []
    for value in values:
        parsed = SimpleCookie()
        try:
            parsed.load(value)
        except CookieError:
            continue
        for name, cookie in parsed.items():
            cookies.append({"name": name, "secure": bool(cookie["secure"]),
                            "http_only": bool(cookie["httponly"]), "same_site": cookie["samesite"]})
    return json.dumps({"final_url": url, "status": status, "redirects": redirects,
                       "headers": {k.lower(): v for k, v in headers.items() if k.lower() in HEADERS},
                       "cookies": cookies}).encode("utf-8")


def http_collect(scope, url, kinds, *, timeout=8, max_bytes=2_000_000, locale=None, follow_redirects=True):
    if set(kinds) - {"http", "html", "file"}:
        raise ValueError("Browser artifacts require a browser profile")
    if timeout <= 0 or max_bytes < 1:
        raise ValueError("Invalid HTTP capture limits")
    redirects = []
    deadline = time.monotonic() + timeout

    class ScopedRedirect(HTTPRedirectHandler):
        max_redirections = 5

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not follow_redirects:
                return None
            scoped_url(newurl, scope)
            redirects.append({"url": req.full_url, "status": code, "location": newurl})
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTP redirect deadline exceeded")
                req.timeout = remaining
            return redirected

    opener = build_opener(ProxyHandler({}), ScopedRedirect())
    headers = {"User-Agent": "CodexWebAudit/1"}
    if locale is not None:
        headers["Accept-Language"] = locale
    request = Request(scoped_url(url, scope), headers=headers)
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as exc:
        response = exc
    with response:
        scoped_url(response.geturl(), scope)
        result = {}
        if "http" in kinds:
            result["http"] = _metadata(response.geturl(), response.code, response.headers, redirects)
        if ({"html", "file"} & set(kinds)) and 200 <= response.code < 300:
            body = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, max_bytes + 1 - len(body)))
                if not chunk:
                    for kind in {"html", "file"} & set(kinds):
                        result[kind] = bytes(body)
                    break
                body.extend(chunk)
                if len(body) > max_bytes:
                    break
        return result


def browser_collect(scope, url, kinds, *, engine="chromium", viewport=None,
                    timeout=8, max_bytes=2_000_000, max_requests=80, observe=None,
                    observe_error_pages=False, local_post_url=None, on_error=None, locale=None, local_post_guard=None):
    from playwright.sync_api import Error, sync_playwright

    if engine not in ("chromium", "firefox", "webkit") or timeout <= 0 or max_requests < 1:
        raise ValueError("Invalid browser capture profile")
    if local_post_url is not None:
        from urllib.parse import urlsplit

        target = urlsplit(scoped_url(local_post_url, scope))
        if target.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError("Test form submissions require a local isolated receiver")
    result = {}
    try:
        with sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch(headless=True, timeout=timeout * 1000)
            try:
                with browser.new_context(viewport=viewport, locale=locale, service_workers="block",
                                         accept_downloads=False) as context:
                    count = 0
                    posted = False
                    deadline = time.monotonic() + timeout

                    def allow(route):
                        nonlocal count, posted
                        count += 1
                        try:
                            scoped_url(route.request.url, scope)
                        except ValueError:
                            route.abort()
                            return
                        method = route.request.method
                        isolated_post = method == "POST" and route.request.url == local_post_url and not posted
                        if (count > max_requests or time.monotonic() >= deadline
                                or (method not in ("GET", "HEAD") and not isolated_post)):
                            route.abort()
                            return
                        if isolated_post:
                            try:
                                permitted = local_post_guard is None or local_post_guard(route.request)
                            except ValueError:
                                permitted = False
                            if not permitted:
                                route.abort()
                                return
                            posted = True
                        try:
                            response = route.fetch(max_redirects=0, timeout=max(1, (deadline - time.monotonic()) * 1000))
                            if 300 <= response.status < 400:
                                # A browser redirect can bypass routing of the next hop.
                                route.abort()
                            else:
                                route.fulfill(response=response)
                        except Error:
                            route.abort()

                    context.route("**/*", allow)
                    context.route_web_socket("**/*", lambda socket: socket.close())
                    page = context.new_page()
                    page.set_default_timeout(timeout * 1000)
                    network = {"responses": [], "mixed_content_messages": []}
                    if "network" in kinds:
                        page.on("response", lambda item: network["responses"].append(
                            {"url": item.url, "status": item.status}
                        ))
                        page.on("console", lambda item: network["mixed_content_messages"].append(item.text)
                                if "mixed content" in item.text.casefold() else None)
                    response = page.goto(scoped_url(url, scope), wait_until="domcontentloaded")
                    if response is None:
                        return {}
                    scoped_url(page.url, scope)
                    if observe is not None and (response.ok or (observe_error_pages and response.status in {404, 410})):
                        result.update(observe(page, context))
                    if "network" in kinds:
                        page.wait_for_load_state("load")
                        result["network"] = json.dumps(network).encode()
                    if "http" in kinds:
                        headers = Message()
                        for header in response.headers_array():
                            headers[header["name"]] = header["value"]
                        result["http"] = _metadata(page.url, response.status, headers, [])
                    if "html" in kinds and response.ok:
                        length = response.headers.get("content-length")
                        if length is None or (length.isdigit() and int(length) <= max_bytes):
                            result["html"] = response.body()
                    if "rendered_dom" in kinds and response.ok:
                        result["rendered_dom"] = page.content().encode("utf-8")
                    if "screenshot" in kinds and response.ok:
                        result["screenshot"] = page.screenshot()
            finally:
                browser.close()
    except Error as error:
        if on_error is not None:
            on_error(error)
    return {kind: data for kind, data in result.items() if len(data) <= max_bytes}
