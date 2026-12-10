"""Read-only browser journeys for catalogue criteria."""

import json
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from .capture import put_blob, scoped_url
from .transport import browser_collect, http_collect


CONTACT_FORM_COMBINED = "WEB-FORM-03"
CONTACT_FORM_WEB = "WEB-FORM-05"
CONTACT_FORM_RECEIPT = "WEB-FORM-06"
CONTACT_FORM_ACTION = "isolated_form_submission"
SPLIT_CONTACT_FORM = {CONTACT_FORM_WEB, CONTACT_FORM_RECEIPT}


def _journey(descriptor, scope, profile):
    from playwright.sync_api import TimeoutError

    settings = descriptor["expected"]
    checkpoints = settings["checkpoints"]
    if not isinstance(checkpoints, list) or not 1 <= len(checkpoints) <= 30:
        raise ValueError("A browser journey requires 1 to 30 checkpoints")
    profiles = scope.get("browser_profiles", {})
    if profile != "default" and profile not in profiles:
        raise ValueError("Unknown browser profile")
    options = profiles.get(profile, {})
    engine = options.get("engine", "chromium")

    def observe(page, context):
        observed, images = [], {}
        for step in checkpoints:
            key = step.get("key")
            action = step.get("action")
            action_error = False
            if action is not None:
                try:
                    _apply_action(page, step, scope)
                except TimeoutError:
                    action_error = True
            if key is not None and not action_error:
                if key not in {"Tab", "Shift+Tab", "Enter", "Escape", "Space", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"}:
                    raise ValueError("Unsupported journey key")
                page.keyboard.press(key)
            target = page.locator(step["selector"])
            state = "focused" if step.get("focused") else "visible"
            try:
                target.wait_for(state="visible", timeout=2500)
                matched = state == "visible" or target.evaluate("(el) => el === el.ownerDocument.activeElement")
            except TimeoutError:
                matched = False
            matched = matched and not action_error
            item = {"key": key, "action": action, "selector": step["selector"], "state": state,
                    "url": page.url, "matched": matched}
            if "measurement" in step and matched:
                item["value"] = _measure(page, target, step)
            if step.get("focus_outline"):
                item["focus_outline"] = bool(matched and target.evaluate(r"""el => {
                    const css = getComputedStyle(el);
                    return el === document.activeElement && el.matches(':focus-visible')
                        && !['none', 'hidden'].includes(css.outlineStyle)
                        && parseFloat(css.outlineWidth) >= 1
                        && css.outlineColor !== 'transparent'
                        && !/rgba\(.*[, /]\s*0(?:\.0+)?\)$/.test(css.outlineColor);
                }"""))
                images[f"focus-{len(observed)}"] = page.screenshot()
            observed.append(item)
        data = {"engine": engine, "browser_version": context.browser.version,
                "profile": profile, "viewport": page.viewport_size, "checkpoints": observed}
        return {"journey": json.dumps(data).encode(), "screenshot": page.screenshot(), **images}

    return browser_collect(scope, descriptor["url"], (), engine=engine,
                           viewport=options.get("viewport"), timeout=30, observe=observe,
                           observe_error_pages=settings.get("observe_error_pages") is True)


def _apply_action(page, step, scope):
    action = step["action"]
    if action == "navigate":
        page.goto(scoped_url(step["url"], scope), wait_until="domcontentloaded")
    elif action == "reload":
        page.reload(wait_until="domcontentloaded")
    elif action == "back":
        page.go_back(wait_until="domcontentloaded")
    elif action == "click":
        page.locator(step["action_selector"]).click(timeout=2500)
    elif action == "fill":
        page.locator(step["action_selector"]).fill(step["value"], timeout=2500)
    else:
        raise ValueError(f"Unknown browser journey action: {action}")


def _measure(page, target, step):
    measurement = step["measurement"]
    if measurement == "text":
        return target.inner_text(timeout=2500)
    if measurement == "attribute":
        return target.get_attribute(step["attribute"], timeout=2500)
    if measurement == "count":
        return target.count()
    if measurement == "input_value":
        return target.input_value(timeout=2500)
    if measurement == "accessible_snapshot":
        return target.aria_snapshot(timeout=2500)
    if measurement == "validation_message":
        return target.evaluate("(el) => el.validationMessage || ''")
    if measurement == "live_region":
        return target.evaluate("""el => {
            const role = el.getAttribute('role');
            return el.getAttribute('aria-live') === 'polite' || el.getAttribute('aria-live') === 'assertive'
                || (!el.hasAttribute('aria-live') && ['status', 'alert', 'log'].includes(role));
        }""")
    if measurement == "field_has_error_description":
        return target.evaluate(r"""(el, expectedId) => {
            const references = ['aria-describedby', 'aria-errormessage'].flatMap(
                name => (el.getAttribute(name) || '').split(/\s+/)
            );
            const message = document.getElementById(expectedId);
            return references.includes(expectedId) && Boolean(message && message.innerText.trim())
                && (el.getAttribute('aria-invalid') === 'true' || el.matches(':invalid'));
        }""", step["error_id"])
    if measurement == "visible_text_contrast":
        return target.evaluate(r"""el => {
            const rgb = color => {
                const match = color.match(/^rgb\(\s*(\d+)[, ]+\s*(\d+)[, ]+\s*(\d+)\s*\)$/);
                return match ? match.slice(1).map(Number) : null;
            };
            const text = rgb(getComputedStyle(el).color);
            if (!text || !el.innerText.trim()) return null;
            let background = null;
            for (let ancestor = el; ancestor; ancestor = ancestor.parentElement) {
                const style = getComputedStyle(ancestor);
                if (style.opacity !== '1' || style.backgroundImage !== 'none'
                        || style.filter !== 'none' || style.mixBlendMode !== 'normal') return null;
                if (background) continue;
                background = rgb(style.backgroundColor);
                if (!background && !['transparent', 'rgba(0, 0, 0, 0)'].includes(style.backgroundColor)) return null;
            }
            if (!background) return null;
            const luminance = channels => channels.map(value => value / 255)
                .map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
                .reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0);
            const first = luminance(text), second = luminance(background);
            return (Math.max(first, second) + .05) / (Math.min(first, second) + .05);
        }""")
    if measurement == "url":
        return page.url
    if measurement == "horizontal_overflow":
        return page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    if measurement == "navigation_provenance":
        return page.evaluate("""() => {
            const entry = performance.getEntriesByType('navigation')[0];
            return Boolean(entry && entry.name === location.href && entry.loadEventEnd > 0);
        }""")
    if measurement == "load_ms":
        return page.evaluate("""() => {
            const entry = performance.getEntriesByType('navigation')[0];
            return entry && entry.loadEventEnd > 0 ? entry.loadEventEnd : null;
        }""")
    raise ValueError(f"Unknown browser journey measurement: {measurement}")


def criterion_journey(descriptor, scope, root):
    """Run project-configured checkpoints and bind each result to a criterion."""
    declared = descriptor["expected"]["checkpoints"]
    criterion_ids = [step["criterion"] for step in declared]
    result, evidence = _record(_journey(descriptor, scope, descriptor["profile"]), root)
    if result is None:
        return {}
    observations = {}
    for criterion in dict.fromkeys(criterion_ids):
        checks = [item for key, item in zip(criterion_ids, result["checkpoints"]) if key == criterion]
        values = [item["value"] for item in checks if "value" in item]
        if len(values) == 1 and all(item["matched"] for item in checks):
            actual = values[0]
            if actual is None:
                continue
        elif any("measurement" in step for step in declared if step["criterion"] == criterion):
            continue
        else:
            actual = all(item["matched"] for item in checks)
        observations[criterion] = {"complete": True, "actual": actual, "evidence": evidence}
    return observations


def _record(result, root):
    if not result.get("journey"):
        return None, []
    evidence = [f"artifact://sha256/{put_blob(root, raw)}" for raw in result.values()]
    return json.loads(result["journey"]), evidence


def keyboard_journey(descriptor, scope, root):
    result, evidence = _record(_journey(descriptor, scope, descriptor["profile"]), root)
    if result is None:
        return {}
    checkpoints = result["checkpoints"]
    declared = descriptor["expected"]["checkpoints"]
    observations = {}
    for criterion, goal in (("C1", "destination"), ("C3", "exit")):
        matching = [item["matched"] for plan, item in zip(declared, checkpoints)
                    if plan.get("goal") == goal and plan.get("key")]
        if matching:
            observations[criterion] = {"complete": True, "actual": all(matching), "evidence": evidence}
    outlines = [item["focus_outline"] for item in checkpoints if "focus_outline" in item]
    if outlines:
        observations["C2"] = {"complete": True, "actual": all(outlines), "evidence": evidence}
    return observations


def cross_browser_journey(descriptor, scope, root):
    names = descriptor["expected"]["browser_profiles"]
    if not isinstance(names, list) or not 2 <= len(names) <= 5 or len(set(names)) != len(names):
        raise ValueError("Select 2 to 5 distinct browser profiles")
    evidence, engines, passed = [], set(), []
    for profile in names:
        result, refs = _record(_journey(descriptor, scope, profile), root)
        if result is None:
            return {}
        engines.add(result["engine"])
        evidence.extend(refs)
        passed.append(all(step["matched"] for step in result["checkpoints"]))
    if len(engines) < 2:
        return {}
    return {"C1": {"complete": True, "actual": all(passed), "evidence": evidence}}

def language_switch(descriptor, scope, root):
    """Observe a configured switch from a captured URL to its equivalent detail."""
    from playwright.sync_api import TimeoutError

    settings = descriptor["expected"]
    expected_url = scoped_url(settings["target_url"], scope)
    expected_lang = settings["target_lang"].casefold().split("-", 1)[0]
    profile = descriptor["profile"]
    options = scope.get("browser_profiles", {}).get(profile, {})
    locale = settings.get("auto_locale")
    capture_url = descriptor["url"]
    redirect_evidence = []
    if locale is not None:
        import re
        from .transport import http_collect

        if not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", locale):
            raise ValueError("An automatic language journey requires an explicit locale")
        response = http_collect(scope, capture_url, ("http",), locale=locale)["http"]
        capture_url = scoped_url(json.loads(response)["final_url"], scope)
        redirect_evidence.append("artifact://sha256/" + put_blob(root, response))

    def observe(page, context):
        before = {"url": page.url, "lang": page.locator("html").get_attribute("lang")}
        try:
            if locale is None:
                page.locator(settings["switch_selector"]).click(timeout=3000)
            page.wait_for_url(expected_url, wait_until="domcontentloaded", timeout=3500)
        except TimeoutError:
            pass
        after = {
            "url": page.url, "lang": page.locator("html").get_attribute("lang"),
            "identity": page.locator(settings["identity_selector"]).first.is_visible(),
        }
        direction = after["url"] == expected_url and (locale is not None or before["url"] != after["url"])
        equivalent = direction and (after["lang"] or "").casefold().split("-", 1)[0] == expected_lang and after["identity"]
        return {"journey": json.dumps({"before": before, "after": after,
                                      "locale": locale, "direction": direction, "equivalent": equivalent}).encode(),
                "screenshot": page.screenshot()}

    result, evidence = _record(browser_collect(
        scope, capture_url, (), engine=options.get("engine", "chromium"),
        viewport=options.get("viewport"), timeout=25, observe=observe, locale=locale,
    ), root)
    if result is None:
        return {}
    return {
        criterion: {"complete": True, "actual": result[field], "evidence": evidence + redirect_evidence}
        for criterion, field in (("C1", "direction"), ("C2", "equivalent"))
    }


def _correlated_form_receipt(receipt, correlation):
    if not isinstance(receipt, dict) or receipt.get("correlation_id") != correlation:
        return None
    count = receipt.get("count")
    if type(count) is not int or count < 0:
        return None
    return {"correlation_id": correlation, "count": count}


def _lookup_form_receipt(scope, url, correlation):
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "correlation_id"]
    query.append(("correlation_id", correlation))
    target = urlunsplit(parts._replace(query=urlencode(query)))
    try:
        data = http_collect(scope, target, ("file",), timeout=3, max_bytes=65_536, follow_redirects=False)
        return _correlated_form_receipt(json.loads(data["file"]), correlation)
    except (OSError, KeyError, ValueError):
        return None


def validate_contact_form_profile(identity, settings):
    criteria = ("C1", "C2") if identity == CONTACT_FORM_WEB else ("C1",)
    if (not isinstance(settings, dict)
            or settings.get("applicable") != {key: {"operator": "eq", "expected": True} for key in criteria}
            or any(rule["expected"] is not True for rule in settings["applicable"].values())
            or any(settings.get(key) for key in ("observations", "measurements", "evidence_bindings", "variant"))):
        raise ValueError(f"{identity} requires fixed criteria and original contact form evidence")
    if identity == CONTACT_FORM_RECEIPT and any(
        settings.get(key) is not None for key in ("interaction", "interaction_id")
    ):
        raise ValueError(f"{identity} uses the receiver from {CONTACT_FORM_WEB}")


def validate_contact_form_selection(selections):
    if CONTACT_FORM_RECEIPT in selections and CONTACT_FORM_WEB not in selections:
        raise ValueError(f"{CONTACT_FORM_RECEIPT} requires {CONTACT_FORM_WEB} in the same run")
    if {CONTACT_FORM_WEB, CONTACT_FORM_COMBINED} <= selections.keys():
        forms = [selections[identity] for identity in (CONTACT_FORM_WEB, CONTACT_FORM_COMBINED)]
        if not all(isinstance(form, dict) for form in forms):
            raise ValueError("Contact form submission requires project settings")
        contexts = [form.get("profile_context") or {} for form in forms]
        if all(isinstance(item, dict) for item in contexts):
            first, second = (item.get("correlation_id") for item in contexts)
            if first and first == second:
                raise ValueError("Choose one contact form submission scenario for this correlation ID")


def _form_receipt_observation(root, receipt, *, require_receipt, criterion="C2"):
    if receipt is None or require_receipt and receipt["count"] == 0:
        return {}
    digest = put_blob(root, json.dumps(receipt, sort_keys=True).encode())
    return {criterion: {"complete": True, "actual": receipt["count"] == 1,
                        "evidence": [f"artifact://sha256/{digest}"]}}


def contact_form_target(descriptor, scope):
    settings = descriptor["expected"]
    provenance = descriptor.get("profile_context") or {}
    correlation = provenance.get("correlation_id") if isinstance(provenance, dict) else None
    if (scope.get("environment") != "test" or not isinstance(provenance, dict)
            or provenance.get("authorized_test_form") is not True
            or provenance.get("isolated_recipient") is not True
            or not isinstance(correlation, str) or not correlation.strip()):
        raise ValueError("Submission requires an authorized isolated local fixture")
    form_url = scoped_url(descriptor["url"], scope)
    post_url = scoped_url(settings["post_url"], scope)
    receipt_url = scoped_url(settings["receipt_url"], scope)
    addresses = [urlsplit(item) for item in (form_url, post_url, receipt_url)]
    if (addresses[0].hostname not in {"127.0.0.1", "::1"}
            or len({(item.scheme, item.netloc) for item in addresses}) != 1):
        raise ValueError("The form and its receiver must share one loopback origin")
    return form_url, post_url, receipt_url, correlation


def contact_form_receipt(descriptor, scope, root, *, confirmed_post):
    _, _, url, correlation = contact_form_target(descriptor, scope)
    receipt = _lookup_form_receipt(scope, url, correlation)
    return _form_receipt_observation(root, receipt, require_receipt=not confirmed_post, criterion="C1")


def _contact_form_web(settings, scope, root, form_url, post_url, correlation):
    def correlated_post(request):
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return False
        try:
            fields = parse_qs(request.post_data or "", keep_blank_values=True, max_num_fields=100)
        except ValueError:
            return False
        return fields.get("correlation_id") == [correlation]

    def observe(page, _context):
        from playwright.sync_api import TimeoutError

        page.locator(settings["correlation_selector"]).fill(correlation)
        with page.expect_response(lambda response: response.url == post_url and response.request.method == "POST") as sent:
            page.locator(settings["submit_selector"]).click()
        confirmation = page.locator(settings["confirmation_selector"])
        visible = None
        try:
            confirmation.wait_for(state="visible", timeout=2500)
            visible = confirmation.inner_text(timeout=2500) == settings["confirmation_text"]
        except TimeoutError:
            pass
        return {"journey": json.dumps({"post_status": sent.value.status, "confirmation_matches": visible}).encode()}

    result, evidence = _record(browser_collect(scope, form_url, (), timeout=25, observe=observe,
                                               local_post_url=post_url, local_post_guard=correlated_post), root)
    if result is None:
        return {}
    status = result["post_status"]
    checks = {"C1": result["confirmation_matches"], "C2": 200 <= status < 300 or status in (302, 303)}
    return {key: {"complete": True, "actual": actual, "evidence": evidence}
            for key, actual in checks.items() if actual is not None}


def isolated_form_submission(descriptor, scope, root):
    """Submit once to a loopback receiver or read its correlated receipt."""
    settings = descriptor["expected"]
    form_url, post_url, receipt_url, correlation = contact_form_target(descriptor, scope)
    if descriptor.get("contact_form_web") is True:
        if descriptor.get("receipt_only") is True:
            return {}
        prior = _lookup_form_receipt(scope, receipt_url, correlation)
        # An independently submitted correlation can already exist at the receiver.
        if prior and prior["count"] > 0:
            return {}
        return _contact_form_web(settings, scope, root, form_url, post_url, correlation)

    prior = _lookup_form_receipt(scope, receipt_url, correlation)
    if descriptor.get("receipt_only") is True or (prior and prior["count"] > 0):
        return _form_receipt_observation(root, prior, require_receipt=True)

    def observe(page, context):
        from playwright.sync_api import Error

        page.locator(settings["correlation_selector"]).fill(correlation)
        with page.expect_response(lambda response: response.url == post_url and response.request.method == "POST"):
            page.locator(settings["submit_selector"]).click()
        confirmed = page.locator(settings["confirmation_selector"])
        confirmed.wait_for(state="visible", timeout=2500)
        details = None
        try:
            response = context.request.get(receipt_url, params={"correlation_id": correlation},
                                           timeout=2500, max_redirects=0)
            if response.ok:
                details = _correlated_form_receipt(response.json(), correlation)
        except (Error, ValueError):
            pass
        return {"journey": json.dumps({"correlation_id": correlation,
                                      "confirmation": confirmed.inner_text(timeout=2500),
                                      "receipt": details}).encode(), "screenshot": page.screenshot()}

    result, evidence = _record(browser_collect(scope, form_url, (), timeout=25, observe=observe,
                                               local_post_url=post_url), root)
    if result is None:
        receipt = _lookup_form_receipt(scope, receipt_url, correlation)
        return _form_receipt_observation(root, receipt, require_receipt=True)
    receipt = result["receipt"]
    if receipt is None:
        receipt = _lookup_form_receipt(scope, receipt_url, correlation)
    return {
        "C1": {"complete": True, "actual": result["confirmation"] == settings["confirmation_text"],
               "evidence": evidence},
        **_form_receipt_observation(root, receipt, require_receipt=False),
    }


def secure_navigation(descriptor, scope, root):
    """Distinguish declared insecure resources from browser-observed blocking."""
    from .base import check_a2_html_security

    settings = descriptor["expected"]
    expected_url = scoped_url(settings["target_url"], scope)
    data = browser_collect(scope, descriptor["url"], ("http", "rendered_dom", "network"))
    if not {"http", "rendered_dom", "network"} <= data.keys():
        return {}
    http = json.loads(data["http"])
    network = json.loads(data["network"])
    final_url = http["final_url"]
    declared = check_a2_html_security(final_url, data["rendered_dom"].decode("utf-8"))
    active = sorted({item["url"] for item in declared["active_mixed_content"]})
    passive = sorted({item["url"] for item in declared["passive_mixed_content"]})
    actual_blocked = sorted({url for url in active
                             if any(url in message and "blocked" in message.casefold()
                                    for message in network["mixed_content_messages"])})
    evidence = [f"artifact://sha256/{put_blob(root, blob)}" for blob in data.values()]
    return {
        "C1": {"complete": True, "actual": final_url.startswith("https://") and final_url == expected_url,
               "evidence": evidence},
        "C2": {"complete": all(url in actual_blocked for url in active) and not passive,
               "actual": {"declared_active": active, "declared_passive": passive, "browser_blocked": actual_blocked},
               "evidence": evidence},
    }
