"""Build and submit a project web audit using explicit catalogue IDs."""

from core.llm_routing import resolve_model_route

from .capture import scoped_url
from .language_checks import CHECKS
from .reporting import enqueue_report
from .scenarios import load_catalog
from .workflow import SNAPSHOT_MEASUREMENTS, _completed_artifact, _validate_catalogue, enqueue_capture, enqueue_catalogue, enqueue_interaction, read_snapshot


def enqueue_profile(queue, scope, profile, *, map_job_id=None, snapshot_job_id=None):
    """Construct one shared capture and bind the observations for selected tests."""
    content_route = resolve_model_route(profile, "verifier_content")
    finalize_report = profile.get("finalize_report", False)
    if type(finalize_report) is not bool:
        raise ValueError("finalize_report must be a boolean")
    selections = profile.get("scenarios")
    _validate_catalogue(selections, capture_available=True)
    catalogue = load_catalog()
    requests = list(profile.get("capture_requests", ()))
    if CHECKS.keys() & selections.keys():
        for pair in selections["UX-LANG-02A"]["language"]["pairs"]:
            requests.extend({"url": scoped_url(pair[field], scope), "kinds": ["html", "http"]}
                            for field in ("url", "target_url"))
    prepared, actions = {}, {}
    for identity, settings in selections.items():
        settings = dict(settings)
        binding_profile = settings.get("browser_profile", "default")
        needed = set(catalogue[identity].get("capture", ()))
        if catalogue[identity].get("source") == "translation":
            if map_job_id is None:
                raise ValueError("Translation comparison requires a pinned site map")
            requests.extend({"url": url, "kinds": ["html"]}
                            for url in _completed_artifact(queue, map_job_id)["urls"])
        if needed:
            requests.append({"url": settings.get("url") or scope.get("primary_url"),
                             "profile": binding_profile, "kinds": sorted(needed)})
        for binding in (settings.get("measurements") or {}).values():
            if "each_mapped_page" in binding:
                spec = binding["each_mapped_page"]
                measurement = spec.get("measurement")
                if map_job_id is None or measurement not in SNAPSHOT_MEASUREMENTS or "equals" not in spec:
                    raise ValueError(f"Mapped measurements require a map, measurement and expectation for {identity}")
                kind = measurement.partition(".")[0]
                kinds = {"html", kind}
                if measurement == "file.sitemap_urls":
                    kinds.add("http")
                requests.extend({"url": url, "profile": spec.get("profile", "default"), "kinds": sorted(kinds)}
                                for url in _completed_artifact(queue, map_job_id)["urls"])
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
            if (map_job_id is None or not isinstance(languages, list)
                    or len(set(languages)) < 2 or settings.get("interaction_id")):
                raise ValueError("Mapped language switching requires a pinned map and explicit languages")
            if action is not None and (not isinstance(action, dict) or action.get("action") != "mapped_language_switch"):
                raise ValueError("Mapped language switching cannot use a single-page interaction")
            action = action or {"action": "mapped_language_switch", "expected": {}}
            requests.extend({"url": url, "kinds": ["html"]}
                            for url in _completed_artifact(queue, map_job_id)["urls"])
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
        capture_id = snapshot_job_id
    else:
        capture_id = enqueue_capture(queue, scope, requests, map_job_id=map_job_id) if requests else None
    for identity, action in actions.items():
        prepared[identity]["interaction_id"] = enqueue_interaction(queue, action, capture_id=capture_id)
    jobs = enqueue_catalogue(queue, scope["run_id"], prepared, capture_id=capture_id, content_route=content_route)
    plan = {"capture_id": capture_id, "jobs": jobs}
    if finalize_report:
        plan["report_job_id"] = enqueue_report(queue, scope["run_id"], jobs)
    return plan
