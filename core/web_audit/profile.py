"""Build and submit a project web audit using explicit catalogue IDs."""

from copy import deepcopy
import json
import os
import sqlite3

from core.llm_routing import resolve_model_route

from .capture import plan as capture_plan, read_blob, scoped_url
from .language_checks import CHECKS
from .preflight import prepare, save_setup, validate_preflight
from .reporting import enqueue_notification, enqueue_report
from .scenarios import load_catalog
from .transport import http_collect
from .workflow import SNAPSHOT_MEASUREMENTS, _completed_artifact, _validate_catalogue, enqueue_capture, enqueue_catalogue, enqueue_interaction, read_snapshot, keep_lease


def enqueue_profile(queue, scope, profile, *, map_job_id=None, snapshot_job_id=None, artifact_root=None):
    """Submit a configured setup or enqueue the existing explicitly mapped profile."""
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
               "map_job_id": map_job_id}
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="cpu", phase="specialist",
                      domain="web_tester", payload=payload, depends_on=[(start, False)] if start else ())
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        if not row or json.loads(row["payload"]) != payload:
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


def _validate_interaction(identity, settings, action):
    if settings.get("interaction_id") or not isinstance(action, dict):
        raise ValueError(f"Invalid interaction settings for {identity}")
    if action.get("action") not in {"criterion_journey", "keyboard_journey",
                                    "language_switch", "cross_browser_journey", "reject_consent", "isolated_form_submission", "secure_navigation", "mapped_language_switch"}:
        raise ValueError(f"Unknown browser interaction for {identity}")
    if not isinstance(action.get("expected"), dict):
        raise ValueError(f"Missing browser expectations for {identity}")

def _check_setup_scenarios(scope, profile):
    selections = deepcopy(profile["scenarios"])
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
            _validate_interaction(identity, settings, interaction)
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
                               checkpoint=stage_checkpoint(queue, job))
            map_ref = save_setup(root, observed)
            identity = f"{scope['run_id']}-web-plan"
            _enqueue_stage(queue, identity, "web_capture_plan", configuration_ref, job["id"],
                           notify=profile.get("notify", False), map_id=job["id"])
            result = {"observed_map_ref": map_ref, "configuration_ref": configuration_ref,
                      "coverage": observed["coverage"], "plan_job_id": identity}
        else:
            mapping_result = _completed_artifact(queue, payload["map_id"])
            if mapping_result["configuration_ref"] != configuration_ref:
                raise ValueError("Map and plan refer to different configurations")
            observed = json.loads(read_blob(root, mapping_result["observed_map_ref"]))
            scope = {**scope, "configuration_ref": configuration_ref,
                     "observed_map_ref": mapping_result["observed_map_ref"]}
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
            if identity not in CHECKS and (missing or settings.get("preflight_urls") == []):
                setup["scenario_evidence"][identity] = {
                    "state": "not_applicable", "requests": [],
                    "reason": f"feature_disabled:{missing}" if missing else "empty_scenario_scope",
                }
                settings["preflight_not_applicable"] = True
    _validate_catalogue(selections, capture_available=True)
    mapped_urls = (
        _completed_artifact(queue, map_job_id)["urls"] if map_job_id else
        [row["url"] for row in setup["inventory"]] if setup is not None else None
    )
    requests = list(profile.get("capture_requests", ()))
    if CHECKS.keys() & selections.keys():
        language = selections["UX-LANG-02A"]["language"]
        if language.get("mapping_unavailable"):
            requests.append({"url": scope["primary_url"], "kinds": ["html", "http"]})
        for pair in language["pairs"]:
            requests.extend({"url": scoped_url(pair[field], scope), "kinds": ["html", "http"]}
                            for field in ("url", "target_url") if pair[field] is not None)
    prepared, actions = {}, {}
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
            languages = scope.get("content_languages")
            if (mapped_urls is None or not isinstance(languages, list)
                    or len(set(languages)) < 2 or settings.get("interaction_id")):
                raise ValueError("Mapped language switching requires a pinned map and explicit languages")
            if action is not None and (not isinstance(action, dict) or action.get("action") != "mapped_language_switch"):
                raise ValueError("Mapped language switching cannot use a single-page interaction")
            action = action or {"action": "mapped_language_switch", "expected": {}}
            requests.extend({"url": url, "kinds": ["html"]}
                            for url in mapped_urls)
        if action is not None:
            _validate_interaction(identity, settings, action)
            action = {**action, "environment": scope["environment"], "run_id": scope["run_id"]}
            action["url"] = scoped_url(action.get("url") or settings.get("url") or scope["primary_url"], scope)
            if action["action"] == "isolated_form_submission":
                if identity != "WEB-FORM-03":
                    raise ValueError("Isolated submission is reserved for WEB-FORM-03")
                action["profile_context"] = settings.get("profile_context")
            action.setdefault("profile", binding_profile)
            requests.append({"url": action["url"], "profile": action["profile"], "kinds": ["html"]})
            actions[identity] = action
        prepared[identity] = settings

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
        capture_id = enqueue_capture(queue, scope, requests, map_job_id=map_job_id,
                                     start_id=None if setup_id else notification_start, setup_id=setup_id) if requests else None
    for identity, action in actions.items():
        prepared[identity]["interaction_id"] = enqueue_interaction(queue, action, capture_id=capture_id, start_id=None if setup_id else notification_start, setup_id=setup_id)
    jobs = enqueue_catalogue(queue, scope["run_id"], prepared, capture_id=capture_id, content_route=content_route,
                             setup_ref=setup_ref, start_id=None if setup_id else notification_start, setup_id=setup_id)
    plan = {"capture_id": capture_id, "jobs": jobs}
    if setup_ref is not None:
        plan["setup_ref"] = setup_ref
    if finalize_report:
        plan["report_job_id"] = enqueue_report(queue, scope["run_id"], jobs, setup_ref=setup_ref, capture_id=capture_id)
    if notify:
        plan["notification_jobs"] = {
            "start": notification_start,
            "end": enqueue_notification(queue, scope["run_id"], "end", jobs=jobs,
                                        report_id=plan.get("report_job_id"), setup_id=setup_id,
                                        capture_id=capture_id if scope.get("configuration_ref") else None),
        }
    return plan
