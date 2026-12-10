"""Build and submit a project web audit using explicit catalogue IDs."""

from copy import deepcopy
import json
import os
import sqlite3
from urllib.parse import urlsplit

from core.llm_routing import resolve_model_route

from . import consent, journeys, registration, shop_search
from .capture import plan as capture_plan, read_blob, scoped_url
from .language_checks import CHECKS
from .preflight import prepare, save_setup, validate_preflight
from .reporting import enqueue_notification, enqueue_report
from .scenarios import load_catalog
from .transport import http_collect
from .variants import profile_with_confirmations
from .workflow import SNAPSHOT_MEASUREMENTS, _completed_artifact, _validate_catalogue, enqueue_capture, enqueue_catalogue, enqueue_interaction, read_snapshot, keep_lease, project_journey_contexts, validate_web_prerequisites


def _origin(url):
    if not isinstance(url, str):
        raise ValueError("The audit environment requires an HTTP(S) URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("The audit environment requires an HTTP(S) URL without credentials")
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    return parsed.scheme, parsed.hostname, port


def _validate_profile_environment(scope, profile):
    selections = profile.get("scenarios")
    if isinstance(selections, dict) and scope.get("environment") != "test":
        for identity in (journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB, journeys.CONTACT_FORM_RECEIPT):
            if identity in selections:
                raise ValueError(f"{identity} requires environment test")

    if "environment" not in profile:
        return
    environment = profile["environment"]
    if not isinstance(environment, dict) or set(environment) != {"name", "origin"}:
        raise ValueError("Profile environment requires name and origin")
    name, url = environment["name"], environment["origin"]
    if not isinstance(name, str) or not name.strip() or name != scope.get("environment"):
        raise ValueError("Profile environment name does not match the audit scope")
    origin = _origin(url)
    parsed = urlsplit(url)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or "?" in url or "#" in url:
        raise ValueError("Profile environment origin must contain only scheme, host and optional port")
    if _origin(scope.get("primary_url")) != origin:
        raise ValueError("Primary URL does not match the profile environment origin")

    if not isinstance(selections, dict):
        return
    for identity in (journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB, "SHOP-REG-03", registration.SUBMISSION):
        settings = selections.get(identity)
        action = settings.get("interaction") if isinstance(settings, dict) else None
        if not isinstance(action, dict):
            continue
        expected = action.get("expected")
        if not isinstance(expected, dict):
            raise ValueError("Test submission requires a configured destination and receipt")
        urls = [action.get("url") or settings.get("url") or scope["primary_url"], expected.get("post_url")]
        if identity != registration.SUBMISSION:
            urls.append(expected.get("receipt_url"))
        if any(_origin(candidate) != origin for candidate in urls):
            raise ValueError(f"{identity} destinations must match the profile environment origin")


def enqueue_profile(queue, scope, profile, *, map_job_id=None, snapshot_job_id=None, artifact_root=None,
                    variant_config_path=None):
    """Submit a configured setup or enqueue the existing explicitly mapped profile."""
    if variant_config_path is not None and profile.get("preflight") is None:
        raise ValueError("Variant configuration requires a preflight profile")
    profile = profile_with_confirmations(scope, profile, variant_config_path)
    profile = consent.with_precheck(profile)
    _validate_profile_environment(scope, profile)
    selections = profile.get("scenarios")
    if isinstance(selections, dict):
        shop_search.validate_selection(selections)
        project_journey_contexts(scope, selections)
        validate_web_prerequisites(selections)
        for identity in journeys.SPLIT_CONTACT_FORM & selections.keys():
            settings = selections[identity]
            journeys.validate_contact_form_profile(identity, settings)
            if identity == journeys.CONTACT_FORM_WEB:
                _validate_interaction(identity, settings, settings.get("interaction"), scope)
        journeys.validate_contact_form_selection(selections)
        for identity in registration.SCENARIOS & selections.keys():
            settings = selections[identity]
            registration.validate_profile(identity, settings)
            if settings.get("interaction"):
                _validate_interaction(identity, settings, settings["interaction"], scope)
            if identity in registration.FOLLOWUPS:
                registration.receipt_options(identity, settings.get("registration_receipt"), scope)
            if identity == registration.ACTIVATION:
                registration.activation_options(settings.get("registration_activation"), scope)
        registration.validate_selection(selections)
    if profile.get("preflight") is None:
        return _enqueue_profile(queue, scope, profile, map_job_id=map_job_id, snapshot_job_id=snapshot_job_id)
    if snapshot_job_id is not None:
        raise ValueError("A replay uses the preflight data pinned to its snapshot")
    selections = profile.get("scenarios")
    if not isinstance(profile["preflight"], dict) or not isinstance(selections, dict) or not selections:
        raise ValueError("Preflight requires settings and selected catalogue IDs")
    if any(type(profile.get(field, False)) is not bool for field in ("notify", "finalize_report")):
        raise ValueError("notify and finalize_report must be boolean")
    root = artifact_root or os.environ.get("CODEX_WEB_AUDIT_ARTIFACTS")
    if not root:
        raise ValueError("Preflight requires a shared audit artifact directory")
    _reject_inline_credentials(scope)
    _reject_inline_credentials(profile)
    run_id = scope["run_id"]
    start = enqueue_notification(queue, run_id, "start") if profile.get("notify") else None
    identity = f"{run_id}-web-setup"
    payload = {"kind": "web_setup", "staged": True, "scope": scope, "profile": profile,
               "map_job_id": map_job_id, "require_variant_confirmation": True}
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="cpu", phase="specialist",
                      domain="web_tester", payload=payload, depends_on=[(start, False)] if start else ())
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        legacy = {key: value for key, value in payload.items() if key != "require_variant_confirmation"}
        if not row or json.loads(row["payload"]) not in (payload, legacy):
            raise
    return {"setup_job_id": identity, "map_job_id": f"{run_id}-web-map",
            "plan_job_id": f"{run_id}-web-plan", "jobs": {key: f"{run_id}-{key}" for key in selections}}


def _reject_inline_credentials(value):
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).casefold().replace("-", "_")
            if name in {"token", "api_key", "password", "secret", "authorization", "bot_token", "headers"}:
                raise ValueError("Keep credentials in the runtime environment")
            _reject_inline_credentials(item)
    elif isinstance(value, list):
        for item in value:
            _reject_inline_credentials(item)


def _enqueue_stage(queue, identity, kind, configuration_ref, predecessor, *, notify, map_id=None):
    payload = {"kind": kind, "configuration_ref": configuration_ref, "map_id": map_id, "notify": notify}
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="cpu", phase="specialist",
                      domain="web_tester", payload=payload, depends_on=[(predecessor, True)])
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        if not row or json.loads(row["payload"]) != payload:
            raise


def _stage_error(queue, job, scope, profile, stage, error):
    from core.job_errors import RecoverableJobError
    from .discovery import MappingErrorLimit

    if profile.get("notify"):
        enqueue_notification(queue, scope["run_id"], "end", setup_id=job["id"],
                             failure_stage=None if stage == "setup" else stage)
    details = error.details if isinstance(error, MappingErrorLimit) else {}
    code = "mapping_error_limit" if isinstance(error, MappingErrorLimit) else f"{stage}_failed"
    return queue.record_job_error(
        job["id"], job["token"], RecoverableJobError(code, severity="critical"),
        notify=False, artifact_status=f"{stage}_failed",
        details={"reason": type(error).__name__, **details},
    )


def _setup_step(checkpoint, key, inspect):
    def validate():
        try:
            inspect()
        except (ValueError, KeyError, TypeError) as error:
            return {"status": "invalid", "reason": type(error).__name__}
        return {"status": "validated", "reason": "configuration_checked"}

    result = checkpoint("setup", key, validate)
    if result["status"] != "validated":
        raise ValueError(f"Invalid preflight configuration: {key}")


def _validate_interaction(identity, settings, action, scope):
    if settings.get("interaction_id") or not isinstance(action, dict):
        raise ValueError(f"Invalid interaction settings for {identity}")
    if identity == journeys.CONTACT_FORM_WEB:
        expected = action.get("expected")
        if (action.get("action") != journeys.CONTACT_FORM_ACTION or not isinstance(expected, dict)
                or not all(isinstance(expected.get(field), str) and expected[field].strip() for field in (
                    "post_url", "receipt_url", "correlation_selector", "submit_selector",
                    "confirmation_selector", "confirmation_text",
                ))):
            raise ValueError(f"{identity} requires its own isolated form submission settings")
        journeys.contact_form_target({
            **action, "url": action.get("url") or settings.get("url") or scope.get("primary_url"),
            "profile_context": settings.get("profile_context"),
        }, scope)
        return
    if action.get("action") in registration.ACTIONS.values():
        if registration.ACTIONS.get(identity) != action["action"]:
            raise ValueError("Registration interaction belongs to a different catalogue scenario")
        descriptor = _registration_descriptor(identity, settings, action, scope)
        registration.validate_descriptor(descriptor)
        scoped_url(descriptor["url"], scope)
        if action["action"] == registration.ACTIONS["SHOP-REG-03"]:
            fields = ("post_url",) if identity == registration.SUBMISSION else ("post_url", "receipt_url")
            for field in fields:
                scoped_url(action["expected"][field], scope)
        return
    if action.get("action") == consent.PRECHECK_ACTION:
        if identity != consent.PRECHECK:
            raise ValueError(f"Consent precheck belongs to {consent.PRECHECK}")
        consent.validate_precheck_options(action.get("expected"))
        return
    if action.get("action") == shop_search.ACTION:
        if identity != shop_search.SCENARIO:
            raise ValueError("Shop search interaction belongs to SHOP-SEARCH-01")
        shop_search.validate_expected(action.get("expected"))
        shop_search.saved_product_requests(action["expected"], scope, action.get("profile", "default"))
        return
    if action.get("action") not in {"criterion_journey", "keyboard_journey",
                                    "language_switch", "cross_browser_journey", "reject_consent", "isolated_form_submission", "secure_navigation", "mapped_language_switch"}:
        raise ValueError(f"Unknown browser interaction for {identity}")
    if not isinstance(action.get("expected"), dict):
        raise ValueError(f"Missing browser expectations for {identity}")

def _registration_descriptor(identity, settings, action, scope):
    descriptor = {**action, "url": action.get("url") or settings.get("url") or scope.get("primary_url"),
            "environment": scope.get("environment"), "site_id": scope.get("site_id"),
            "run_id": scope.get("run_id"), "profile_context": settings.get("profile_context")}
    descriptor.pop("submission_only", None)
    if identity == registration.SUBMISSION:
        descriptor["submission_only"] = True
    return descriptor


def _check_setup_scenarios(scope, profile):
    selections = deepcopy(profile["scenarios"])
    shop_search.validate_selection(selections)
    if "UX-LANG-02A" in selections:
        pairing = selections["UX-LANG-02A"].setdefault("language", {})
        if "pairs" not in pairing:
            pairing.update(pairs=[], mapping_unavailable=True)
        for pair in pairing["pairs"]:
            for key in ("url", "target_url"):
                if pair.get(key) is not None:
                    scoped_url(pair[key], scope)
    _validate_catalogue(selections, capture_available=True)
    for identity, settings in selections.items():
        if "url" in settings:
            scoped_url(settings["url"], scope)
        for url in settings.get("preflight_urls", []):
            scoped_url(url, scope)
        interaction = settings.get("interaction")
        if interaction is not None:
            _validate_interaction(identity, settings, interaction, scope)
            if "url" in interaction:
                scoped_url(interaction["url"], scope)
        for binding in (settings.get("measurements") or {}).values():
            probes = binding.get("all", [binding])
            for probe in probes:
                spec = probe.get("each_mapped_page", probe)
                if spec.get("measurement") not in SNAPSHOT_MEASUREMENTS:
                    raise ValueError("Unsupported snapshot measurement")
                if "url" in spec:
                    scoped_url(spec["url"], scope)


def _run_local_setup(queue, job, payload, root):
    from .checkpoints import stage_checkpoint

    scope, profile = payload["scope"], payload["profile"]
    def check_scope():
        if any(not isinstance(scope.get(key), str) or not scope[key].strip()
               for key in ("site_id", "environment", "run_id")):
            raise ValueError("Missing Web Tester scope identifier")
        scoped_url(scope["primary_url"], scope)

    checks = {
        "scope_and_seed": check_scope,
        "website_languages_and_mapping_limits": lambda: validate_preflight(scope, profile["preflight"]),
        "scenarios": lambda: _check_setup_scenarios(scope, profile),
        "resources": lambda: (
            resolve_model_route(profile, "verifier_content"),
            capture_plan(profile["capture_requests"], scope) if profile.get("capture_requests") else [],
        ),
        "report_and_notification": lambda: check_output_settings(profile),
    }
    checkpoint = stage_checkpoint(queue, job, planned=[("setup", key) for key in checks])
    try:
        for key, inspect in checks.items():
            _setup_step(checkpoint, key, inspect)
        configuration_ref = save_setup(root, {
            "schema_version": 1, "scope": scope, "profile": profile,
            "map_job_id": payload["map_job_id"],
            **({"require_variant_confirmation": True} if payload.get("require_variant_confirmation") else {}),
        })
        map_job_id = f"{scope['run_id']}-web-map"
        _enqueue_stage(queue, map_job_id, "web_discovery", configuration_ref, job["id"],
                       notify=profile.get("notify", False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        return _stage_error(queue, job, scope, profile, "setup", error)
    return queue.finish(job["id"], job["token"], {
        "configuration_ref": configuration_ref, "map_job_id": map_job_id,
        "plan_job_id": f"{scope['run_id']}-web-plan",
    }, verdict="SPLNĚNO")


def check_output_settings(profile):
    if any(type(profile.get(field, False)) is not bool for field in ("notify", "finalize_report")):
        raise ValueError("notify and finalize_report must be boolean")


def _pending_variant_plan(queue, scope, profile, observed, job):
    run_id = scope["run_id"]
    pending = list(profile["scenarios"])
    questions = observed["configuration_questions"]
    plan = {"status": "configuration_required", "capture_id": None, "jobs": {},
            "setup_ref": scope["observed_map_ref"], "pending_scenarios": pending,
            "configuration_questions": questions}
    if profile.get("finalize_report"):
        plan["report_job_id"] = enqueue_report(
            queue, run_id, {}, setup_ref=plan["setup_ref"], configuration_questions=questions,
            pending_scenarios=pending, plan_id=job["id"],
        )
    if profile.get("notify"):
        plan["notification_jobs"] = {
            "start": f"{run_id}-web-notify-start",
            "end": enqueue_notification(queue, run_id, "end", setup_id=job["id"], report_id=plan.get("report_job_id")),
        }
    return plan


def run_preflight_stage(queue, job, payload, root):
    from .checkpoints import stage_checkpoint

    configuration_ref = payload["configuration_ref"]
    mapping = payload["kind"] == "web_discovery"
    stage = "map" if mapping else "plan"
    scope = {"run_id": job["id"].removesuffix(f"-web-{stage}")}
    profile = {"notify": payload.get("notify", False)}
    try:
        settings = json.loads(read_blob(root, configuration_ref))
        scope, profile = settings["scope"], settings["profile"]
        if mapping:
            observed = prepare(root, scope, profile["preflight"],
                               fetch=keep_lease(queue, job, http_collect),
                               checkpoint=stage_checkpoint(queue, job),
                               require_variant_confirmation=settings.get("require_variant_confirmation", False))
            map_ref = save_setup(root, observed)
            identity = f"{scope['run_id']}-web-plan"
            _enqueue_stage(queue, identity, "web_capture_plan", configuration_ref, job["id"],
                           notify=profile.get("notify", False), map_id=job["id"])
            result = {"observed_map_ref": map_ref, "configuration_ref": configuration_ref,
                      "coverage": observed["coverage"], "plan_job_id": identity}
            if observed.get("configuration_questions"):
                result["configuration_questions"] = observed["configuration_questions"]
        else:
            mapping_result = _completed_artifact(queue, payload["map_id"])
            if mapping_result["configuration_ref"] != configuration_ref:
                raise ValueError("Map and plan refer to different configurations")
            observed = json.loads(read_blob(root, mapping_result["observed_map_ref"]))
            scope = {**scope, "configuration_ref": configuration_ref,
                     "observed_map_ref": mapping_result["observed_map_ref"]}
            if observed.get("required_variant_confirmations"):
                result = _pending_variant_plan(queue, scope, profile, observed, job)
            else:
                result = _enqueue_profile(queue, scope, profile, map_job_id=settings["map_job_id"],
                                          setup=observed, root=root, setup_id=job["id"])
            result.update(configuration_ref=configuration_ref, map_job_id=payload["map_id"])
    except (OSError, ValueError, TypeError, KeyError) as error:
        return _stage_error(queue, job, scope, profile, stage, error)
    return queue.finish(job["id"], job["token"], result, verdict="SPLNĚNO")


def run_setup(queue, job, payload, artifact_root):
    if payload.get("staged"):
        return _run_local_setup(queue, job, payload, artifact_root)
    from core.job_errors import RecoverableJobError

    from .discovery import MappingErrorLimit

    scope, profile = payload["scope"], payload["profile"]
    try:
        checkpoint = next(iter(queue.task_items(job["id"])), None)
        if checkpoint:
            setup = json.loads(read_blob(artifact_root, checkpoint[1]["setup_ref"]))
        else:
            setup = prepare(artifact_root, scope, profile["preflight"],
                            fetch=keep_lease(queue, job, http_collect))
            ref = save_setup(artifact_root, setup)
            if not queue.seed_task_items(job["id"], job["token"], [("setup", {"setup_ref": ref})]):
                return False
        result = _enqueue_profile(queue, scope, profile, map_job_id=payload["map_job_id"],
                                  setup=setup, root=artifact_root, setup_id=job["id"])
    except (OSError, ValueError, TypeError, KeyError) as error:
        if profile.get("notify"):
            enqueue_notification(queue, scope["run_id"], "end", setup_id=job["id"])
        details = error.details if isinstance(error, MappingErrorLimit) else {}
        code = "mapping_error_limit" if isinstance(error, MappingErrorLimit) else "setup_failed"
        return queue.record_job_error(
            job["id"], job["token"], RecoverableJobError(code, severity="critical"),
            notify=False, artifact_status="setup_failed",
            details={"reason": type(error).__name__, **details},
        )
    return queue.finish(job["id"], job["token"], result, verdict="SPLNĚNO")


def _enqueue_profile(queue, scope, profile, *, map_job_id=None, snapshot_job_id=None,
                     setup=None, root=None, setup_id=None):
    """Construct one shared capture and bind the observations for selected tests."""
    content_route = resolve_model_route(profile, "verifier_content")
    finalize_report = profile.get("finalize_report", False)
    notify = profile.get("notify", False)
    if type(notify) is not bool:
        raise ValueError("notify must be a boolean")
    if type(finalize_report) is not bool:
        raise ValueError("finalize_report must be a boolean")
    selections = deepcopy(profile.get("scenarios"))
    if isinstance(selections, dict):
        shop_search.validate_selection(selections)
    if setup is not None and setup.get("effective_languages"):
        scope = {**scope, "content_languages": setup["effective_languages"]}
    if setup is not None and "UX-LANG-02A" in selections:
        pairing = selections["UX-LANG-02A"].setdefault("language", {})
        if "pairs" not in pairing:
            pairing["pairs"] = setup["pairs"]
            if not pairing["pairs"]:
                pairing["mapping_unavailable"] = True
        setup["pairs"] = pairing["pairs"]
    catalogue = load_catalog()
    if setup is not None:
        setup["scenario_evidence"] = {}
        for identity, settings in selections.items():
            settings.pop("preflight_not_applicable", None)
            metadata = catalogue.get(identity, {}).get("preflight", {})
            missing = next((name for name in metadata.get("required_features", [])
                            if setup["configured_features"].get(name) is False), None)
            dimension = metadata.get("requires_variants")
            variants = setup.get("site_variants", {}).get(dimension, {})
            reason, details = None, {}
            if variants.get("state") == "single":
                reason = "single_language" if dimension == "languages" else "single_currency"
                details = {"observed_variants": variants["observed"]}
                if variants.get("source") == "manual":
                    details.update(confirmed_variants=variants["confirmed"], source="manual")
            elif identity not in CHECKS and (missing or settings.get("preflight_urls") == []):
                reason = f"feature_disabled:{missing}" if missing else "empty_scenario_scope"
            if reason:
                setup["scenario_evidence"][identity] = {
                    "state": "not_applicable", "requests": [], "reason": reason, **details,
                }
                settings["preflight_not_applicable"] = True
    _validate_catalogue(selections, capture_available=True)
    mapped_urls = (
        _completed_artifact(queue, map_job_id)["urls"] if map_job_id else
        [row["url"] for row in setup["inventory"]] if setup is not None else None
    )
    requests = list(profile.get("capture_requests", ()))
    if any(not selections[key].get("preflight_not_applicable") for key in CHECKS.keys() & selections.keys()):
        language = selections["UX-LANG-02A"]["language"]
        if language.get("mapping_unavailable"):
            requests.append({"url": scope["primary_url"], "kinds": ["html", "http"]})
        for pair in language["pairs"]:
            requests.extend({"url": scoped_url(pair[field], scope), "kinds": ["html", "http"]}
                            for field in ("url", "target_url") if pair[field] is not None)
    prepared, actions = {}, {}
    product_requests = []
    for identity, settings in selections.items():
        settings = dict(settings)
        binding_profile = settings.get("browser_profile", "default")
        if setup is not None and settings.get("preflight_not_applicable"):
            prepared[identity] = settings
            continue
        needed = set(catalogue[identity].get("capture", ()))
        if catalogue[identity].get("source") == "translation":
            if mapped_urls is None:
                raise ValueError("Translation comparison requires a pinned site map")
            requests.extend({"url": url, "kinds": ["html"]}
                            for url in mapped_urls)
        if needed:
            requests.append({"url": settings.get("url") or scope.get("primary_url"),
                             "profile": binding_profile, "kinds": sorted(needed)})
        if setup is not None:
            metadata = catalogue[identity]["preflight"]
            evidence_urls = settings.get("preflight_urls")
            kinds = metadata["capture_kinds"]
            if catalogue[identity].get("source") == "split_translation":
                urls = sorted({pair[field] for pair in setup["pairs"] for field in ("url", "target_url")
                               if pair[field] is not None})
                binding_profile = "default"
            elif evidence_urls is not None:
                urls = evidence_urls
            elif "url" in settings:
                urls = [settings["url"]]
            elif metadata["url_scope"] == "mapped":
                urls = mapped_urls
            else:
                urls = [scope["primary_url"]]
            required = [{"url": url, "profile": binding_profile, "kinds": kinds} for url in urls if kinds]
            setup["scenario_evidence"][identity] = {"state": "selected", "requests": required}
            requests.extend(required)
        for binding in (settings.get("measurements") or {}).values():
            if "each_mapped_page" in binding:
                spec = binding["each_mapped_page"]
                measurement = spec.get("measurement")
                if mapped_urls is None or measurement not in SNAPSHOT_MEASUREMENTS or "equals" not in spec:
                    raise ValueError(f"Mapped measurements require a map, measurement and expectation for {identity}")
                kind = measurement.partition(".")[0]
                kinds = {"html", kind}
                if measurement == "file.sitemap_urls":
                    kinds.add("http")
                requests.extend({"url": url, "profile": spec.get("profile", "default"), "kinds": sorted(kinds)}
                                for url in mapped_urls)
                continue
            probes = binding.get("all", [binding])
            if not isinstance(probes, list) or not probes:
                raise ValueError(f"Missing snapshot measurements for {identity}")
            for probe in probes:
                name = probe.get("measurement")
                if name not in SNAPSHOT_MEASUREMENTS or ("all" in binding and "equals" not in probe):
                    raise ValueError(f"Invalid snapshot measurement for {identity}")
                kind = name.partition(".")[0]
                requests.append({"url": probe.get("url") or scope.get("primary_url"),
                                 "profile": probe.get("profile", "default"),
                                 "kinds": ["file", "http"] if name == "file.sitemap_urls" else [kind]})
        action = settings.pop("interaction", None)
        if identity == "UX-LANG-01" and settings.get("variant") == "mapped":
            languages = scope.get("content_languages", [])
            if mapped_urls is None or not isinstance(languages, list) or settings.get("interaction_id"):
                raise ValueError("Mapped language switching requires a pinned map and explicit languages")
            if len(set(languages)) < 2:
                awaiting_languages = setup is not None and any(
                    item["field"] == "preflight.confirmed_variants.languages"
                    for item in setup.get("configuration_questions", ())
                )
                if not awaiting_languages:
                    raise ValueError("Mapped language switching requires at least two languages")
                requests.append({"url": scope["primary_url"], "kinds": ["html"]})
                prepared[identity] = settings
                continue
            if action is not None and (not isinstance(action, dict) or action.get("action") != "mapped_language_switch"):
                raise ValueError("Mapped language switching cannot use a single-page interaction")
            action = action or {"action": "mapped_language_switch", "expected": {}}
            requests.extend({"url": url, "kinds": ["html"]}
                            for url in mapped_urls)
        if action is not None:
            _validate_interaction(identity, settings, action, scope)
            if identity in registration.ACTIONS:
                action = _registration_descriptor(identity, settings, action, scope)
            action = {**action, "environment": scope["environment"], "run_id": scope["run_id"]}
            action["url"] = scoped_url(action.get("url") or settings.get("url") or scope["primary_url"], scope)
            if action["action"] == journeys.CONTACT_FORM_ACTION:
                if identity not in {journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB}:
                    raise ValueError("Isolated submission belongs to a contact form submission scenario")
                action["profile_context"] = settings.get("profile_context")
                action["site_id"] = scope["site_id"]
                action.pop("contact_form_web", None)
                if identity == journeys.CONTACT_FORM_WEB:
                    action["contact_form_web"] = True
            action.setdefault("profile", binding_profile)
            requests.append({"url": action["url"], "profile": action["profile"], "kinds": ["html"]})
            if identity == shop_search.SCENARIO:
                product_requests = shop_search.saved_product_requests(action["expected"], scope, action["profile"])
            actions[identity] = action
        prepared[identity] = settings

    historical = None
    if product_requests:
        saved = actions[shop_search.SCENARIO]['expected']['saved_product_details']
        if saved.get('prior_capture_ids'):
            live_pages = {(request['url'], request.get('profile', 'default')) for request in requests}
            eligible = [request for request in product_requests
                        if (request['url'], request['profile']) not in live_pages]
            if eligible:
                historical = {'capture_ids': list(dict.fromkeys(saved['prior_capture_ids'])),
                              'requirements': eligible, 'max_age_seconds': saved.get('max_age_hours', 24) * 3600}
        requests.extend(product_requests)
    setup_ref = None
    if setup is not None:
        setup["capture_requirements"] = capture_plan(requests, scope) if requests else []
        setup["scenarios"] = list(selections)
        if "configuration_ref" in scope:
            setup["configuration_ref"] = scope["configuration_ref"]
            setup["observed_map_ref"] = scope["observed_map_ref"]
        setup["scope"] = {key: scope[key] for key in ("site_id", "environment", "primary_url", "allowed_hosts",
                                                    "allowed_ports", "path_prefixes", "revision")
                          if key in scope}
        setup_ref = save_setup(root, setup)
        scope = {**scope, "setup_ref": setup_ref}
    if snapshot_job_id is None and any(
        item.get("language", {}).get("dry_run") for identity, item in selections.items() if identity in CHECKS
    ):
        raise ValueError("Language preview requires an existing snapshot")
    if snapshot_job_id is not None:
        if not set(selections) <= CHECKS.keys() or not all(
            item.get("language", {}).get("dry_run") for item in selections.values()
        ):
            raise ValueError("Pinned snapshot replay supports split language previews only")
        manifest = read_snapshot(queue, snapshot_job_id)
        keys = ("site_id", "environment", "revision")
        if any(manifest["scope"].get(key) != scope.get(key) for key in keys):
            raise ValueError("Preview snapshot does not match the project scope")
    notification_start = enqueue_notification(queue, scope["run_id"], "start") if notify else None
    if snapshot_job_id is not None:
        capture_id = snapshot_job_id
    else:
        capture_id = enqueue_capture(queue, scope, requests, map_job_id=map_job_id, historical=historical,
                                     start_id=None if setup_id else notification_start, setup_id=setup_id) if requests else None
    depends_on_product = prepared.get(shop_search.SCENARIO, {}).get("requires_product_search") and shop_search.SCENARIO in actions
    deferred = prepared.pop(shop_search.SCENARIO) if depends_on_product else None
    deferred_action = actions.pop(shop_search.SCENARIO) if deferred is not None else None
    start_id = None if setup_id else notification_start
    catalogue_args = {"capture_id": capture_id, "content_route": content_route, "setup_ref": setup_ref,
                      "start_id": start_id, "setup_id": setup_id, "scope": scope}
    jobs = {}
    if consent.PRECHECK in prepared:
        settings = prepared.pop(consent.PRECHECK)
        action = actions.pop(consent.PRECHECK, None)
        if action is not None:
            settings["interaction_id"] = enqueue_interaction(
                queue, action, capture_id=capture_id, start_id=start_id, setup_id=setup_id,
            )
        jobs.update(enqueue_catalogue(queue, scope["run_id"], {consent.PRECHECK: settings}, **catalogue_args))
    gate = jobs.get(consent.PRECHECK)
    for identity, action in actions.items():
        prepared[identity]["interaction_id"] = enqueue_interaction(
            queue, action, capture_id=capture_id, start_id=start_id, setup_id=setup_id,
            consent_gate=gate if identity in consent.GATED_SCENARIOS else None,
        )
    if prepared:
        jobs.update(enqueue_catalogue(queue, scope["run_id"], prepared, consent_gate=gate, **catalogue_args))
    if deferred is not None:
        deferred["interaction_id"] = enqueue_interaction(
            queue, deferred_action, capture_id=capture_id, start_id=start_id, setup_id=setup_id,
            product_predecessor=jobs[shop_search.PREDECESSOR],
        )
        jobs.update(enqueue_catalogue(queue, scope["run_id"], {shop_search.SCENARIO: deferred}, **catalogue_args))
    plan = {"capture_id": capture_id, "jobs": jobs}
    if setup_ref is not None:
        plan["setup_ref"] = setup_ref
    questions = setup.get("configuration_questions", []) if setup else []
    if questions:
        plan["configuration_questions"] = questions
    if finalize_report:
        plan["report_job_id"] = enqueue_report(
            queue, scope["run_id"], jobs, setup_ref=setup_ref, capture_id=capture_id,
            configuration_questions=questions,
        )
    if notify:
        plan["notification_jobs"] = {
            "start": notification_start,
            "end": enqueue_notification(queue, scope["run_id"], "end", jobs=jobs,
                                        report_id=plan.get("report_job_id"), setup_id=setup_id,
                                        capture_id=capture_id if scope.get("configuration_ref") else None),
        }
    return plan
