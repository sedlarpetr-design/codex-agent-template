"""Build and submit a project web audit using explicit catalogue IDs."""

from copy import deepcopy
import json
import os
import sqlite3

from core.llm_routing import resolve_model_route

from .capture import plan as capture_plan, read_blob, scoped_url
from .language_checks import CHECKS
from .preflight import prepare, save_setup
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
    run_id = scope["run_id"]
    start = enqueue_notification(queue, run_id, "start") if profile.get("notify") else None
    identity = f"{run_id}-web-setup"
    payload = {"kind": "web_setup", "scope": scope, "profile": profile,
               "map_job_id": map_job_id}
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="cpu", phase="specialist",
                      domain="web_tester", payload=payload, depends_on=[(start, False)] if start else ())
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        if not row or json.loads(row["payload"]) != payload:
            raise
    return {"setup_job_id": identity, "jobs": {key: f"{run_id}-{key}" for key in selections}}


def run_setup(queue, job, payload, artifact_root):
    scope, profile = payload["scope"], payload["profile"]
    checkpoint = next(iter(queue.task_items(job["id"])), None)
    if checkpoint:
        setup = json.loads(read_blob(artifact_root, checkpoint[1]["setup_ref"]))
    else:
        try:
            setup = prepare(artifact_root, scope, profile["preflight"],
                            fetch=keep_lease(queue, job, http_collect))
        except (OSError, ValueError, TypeError, KeyError) as error:
            if profile.get("notify"):
                enqueue_notification(queue, scope["run_id"], "end",
                                     setup_id=job["id"])
            return queue.finish(job["id"], job["token"], {"status": "setup_failed",
                                "reason": type(error).__name__, "retry_class": "none"}, verdict="NEOVĚŘENO")
        ref = save_setup(artifact_root, setup)
        if not queue.seed_task_items(job["id"], job["token"], [("setup", {"setup_ref": ref})]):
            return False
    try:
        result = _enqueue_profile(queue, scope, profile, map_job_id=payload["map_job_id"],
                                  setup=setup, root=artifact_root, setup_id=job["id"])
    except (OSError, ValueError, TypeError, KeyError) as error:
        if profile.get("notify"):
            enqueue_notification(queue, scope["run_id"], "end", setup_id=job["id"])
        return queue.finish(job["id"], job["token"], {"status": "setup_failed",
                            "reason": type(error).__name__, "retry_class": "none"}, verdict="NEOVĚŘENO")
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
            if settings.get("interaction_id") or not isinstance(action, dict):
                raise ValueError(f"Invalid interaction settings for {identity}")
            if action.get("action") not in {"criterion_journey", "keyboard_journey",
                                            "language_switch", "cross_browser_journey", "reject_consent", "isolated_form_submission", "secure_navigation", "mapped_language_switch"}:
                raise ValueError(f"Unknown browser interaction for {identity}")
            if not isinstance(action.get("expected"), dict):
                raise ValueError(f"Missing browser expectations for {identity}")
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
                                        report_id=plan.get("report_job_id"), setup_id=setup_id),
        }
    return plan
