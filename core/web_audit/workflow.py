"""Queue integration for WEB-MAP-00, WEB-CAPTURE-00 and catalogue scenarios."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time

from .capture import collect_snapshot, plan, read_blob, scoped_url, snapshot_ref
from .catalogue_evidence import read_observations, validate_bindings
from .language_checks import CHECKS, handle_language_check, validate_settings
from .preflight import scenario_evidence
from .reporting import notify_run, write_report
from .scenarios import evaluate, load_catalog, load_inventory


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _ref(value):
    return sha256(_canonical(value)).hexdigest()


def build_map(scope, inventory, *, coverage, previous=None, artifacts=()):
    if not isinstance(coverage, dict) or not coverage or not inventory:
        raise ValueError("A map requires observed coverage and a nonempty inventory")
    urls = {}
    for row in inventory:
        url = scoped_url(row["url"], scope)
        if url in urls or not row.get("source") or not row.get("status"):
            raise ValueError("A mapped URL must have a unique identity, source and observed status")
        urls[url] = row
    if previous and any(previous["scope"][key] != scope[key] for key in ("site_id", "environment")):
        raise ValueError("Baseline map belongs to a different site or environment")
    before = set(previous["urls"]) if previous else None
    after = set(urls)
    baseline = None if before is None else {
        "added": sorted(after - before), "removed": sorted(before - after), "common": sorted(after & before),
    }
    snapshot = "\n".join(sorted(urls)) + "\n"
    accepted = [row for row in artifacts if row.get("url") in urls
                and row.get("kind") == "html"
                and all(row.get(key) == scope[key] for key in ("site_id", "environment", "run_id"))]
    payload = {"schema_version": 1, "scope": scope, "urls": sorted(urls), "inventory": urls,
               "artifacts": accepted,
               "capture_coverage": coverage, "baseline": baseline, "snapshot_text": snapshot,
               "snapshot_sha256": sha256(snapshot.encode("utf-8")).hexdigest(),
               "captured_at": datetime.now(timezone.utc).isoformat()}
    return {**payload, "map_ref": _ref(payload)}


def enqueue_map(queue, identity, scope, inventory, *, coverage, previous=None, artifacts=()):
    return queue.enqueue(
        id=identity, task=identity, role="web_capture", resource="cpu", phase="specialist",
        domain="web_tester", payload={"kind": "WEB-MAP-00", "scope": scope,
            "inventory": inventory, "coverage": coverage, "previous": previous, "artifacts": list(artifacts)},
    )


def enqueue_capture(queue, scope, requests, *, map_job_id=None, prior_capture_ids=(), start_id=None, setup_id=None):
    merged = plan(requests, scope)
    required_scope = ("site_id", "environment", "run_id")
    if any(not isinstance(scope.get(key), str) or not scope[key] for key in required_scope):
        raise ValueError("Capture requires site, environment and run identifiers")
    scope = dict(scope)
    scope["allowed_hosts"] = sorted(set(scope["allowed_hosts"]))
    if map_job_id:
        site_map = _completed_artifact(queue, map_job_id)
        map_ref = site_map.get("map_ref")
        if map_ref != _ref({k: v for k, v in site_map.items() if k != "map_ref"}):
            raise ValueError("Map checksum mismatch")
        if any(site_map["scope"][key] != scope[key] for key in required_scope):
            raise ValueError("Map and capture scope do not match")
        if not {item["url"] for item in merged} <= set(site_map["urls"]):
            raise ValueError("Capture URL is not in the pinned map")
        scope["map_ref"] = site_map["map_ref"]
    elif scope.get("map_ref"):
        raise ValueError("Supply the pinned map together with its reference")
    payload = {"kind": "WEB-CAPTURE-00", "scope": scope, "requirements": merged,
               "prior_capture_ids": sorted(set(prior_capture_ids)), "map_job_id": map_job_id}
    identity = "capture-" + _ref({key: payload[key] for key in ("scope", "requirements")})
    try:
        queue.enqueue(id=identity, task=identity, role="web_capture",
                      resource="browser" if any(
                          {"rendered_dom", "screenshot"} & set(item["kinds"]) or item["profile"] != "default"
                          for item in merged
                      ) else "cpu",
                      phase="specialist", payload=payload, domain="web_tester", entity_key=identity,
                      depends_on=[(ref, ref != start_id) for ref in (map_job_id, start_id, setup_id) if ref])
    except sqlite3.IntegrityError:
        existing = queue.get_job(identity)
        if not existing:
            raise
        saved = json.loads(existing["payload"])
        if any(saved.get(key) != payload[key] for key in ("kind", "scope", "requirements")):
            raise
    return identity


def _check_test_submission(context):
    if (not all(context.get(key) is True for key in ("authorized_test_form", "isolated_recipient"))
            or not isinstance(context.get("correlation_id"), str) or not context["correlation_id"].strip()):
        raise ValueError("Test submission requires an isolated recipient and correlation identity")


def enqueue_interaction(queue, descriptor, *, capture_id=None, start_id=None, setup_id=None):
    required = ("environment", "run_id", "profile", "action", "expected")
    if any(key not in descriptor for key in required):
        raise ValueError("Interaction descriptor is missing its provenance")
    if descriptor["action"] == "submit":
        _check_test_submission(descriptor)
    payload = {"kind": "web_interaction", "descriptor": descriptor, "capture_id": capture_id}
    identity = "interaction-" + _ref(payload)
    try:
        queue.enqueue(id=identity, task=identity, role="web_capture", resource="browser",
                      phase="specialist", domain="web_tester", payload=payload,
                      max_attempts=1, depends_on=[(ref, ref != start_id) for ref in (capture_id, start_id, setup_id) if ref])
    except sqlite3.IntegrityError:
        existing = queue.get_job(identity)
        if not existing or json.loads(existing["payload"]) != payload:
            raise
    return identity


def enqueue_scenario(queue, identity, scenario_id, applicable, observations, *, capture_id=None,
                     variant=None, profile_context=None, priority=50, interaction_id=None, measurements=None, content_route=None, evidence_bindings=None, language=None, pairing_job=None, data_job=None, setup_ref=None, start_id=None, setup_id=None, preflight_not_applicable=False):
    definition = load_catalog()[scenario_id]
    if variant and variant not in definition.get("variants", ()):
        raise ValueError("Unknown scenario variant")
    if (definition.get("capture") or measurements) and not capture_id and not preflight_not_applicable:
        raise ValueError("Scenario requires a capture dependency")
    if scenario_id == "WEB-FORM-03" and not preflight_not_applicable:
        _check_test_submission(profile_context or {})
    payload = {"kind": "web_scenario", "scenario_id": scenario_id, "applicable": applicable,
               "observations": observations, "capture_id": capture_id, "variant": variant,
               "interaction_id": interaction_id, "measurements": measurements or {},
               "evidence_bindings": evidence_bindings or {},
               "language": language or {}, "pairing_job": pairing_job, "data_job": data_job,
               "content_route": content_route or {"provider": "none"},
               **({"setup_ref": setup_ref, "preflight_not_applicable": preflight_not_applicable}
                  if setup_ref else {})}
    dependencies = [(ref, True) for ref in dict.fromkeys((capture_id, interaction_id, setup_id)) if ref]
    dependencies.extend((ref, False) for ref in (pairing_job, data_job, start_id) if ref)
    try:
        return queue.enqueue(
            id=identity, task=identity, role="overovatel", resource="verify_cpu", phase="verify_cpu",
            priority=priority, domain="web_tester", depends_on=dependencies, payload=payload,
        )
    except sqlite3.IntegrityError:
        existing = queue.get_job(identity)
        if not setup_id or not existing or json.loads(existing["payload"]) != payload:
            raise
        return identity


def _validate_catalogue(selections, *, capture_available):
    if not isinstance(selections, dict) or not selections:
        raise ValueError("Select catalogue IDs explicitly with their project settings")
    validate_settings(selections)
    catalogue = load_catalog()
    inventory = load_inventory()
    for scenario_id, config in selections.items():
        if scenario_id not in inventory:
            raise ValueError(f"Unknown catalogue ID: {scenario_id}")
        if scenario_id not in catalogue:
            raise ValueError(f"No criterion evaluator is available for {scenario_id}")
        if not isinstance(config, dict) or not isinstance(config.get("applicable"), dict):
            raise ValueError(f"Missing project criteria for {scenario_id}")
        definition = catalogue[scenario_id]
        if type(config.get("priority", 50)) is not int:
            raise ValueError(f"Invalid priority for {scenario_id}")
        if scenario_id in CHECKS and not capture_available:
            raise ValueError("Split language checks require a shared snapshot")
        evaluate(scenario_id, definition, config["applicable"], {})
        variant = config.get("variant")
        if variant and variant not in definition.get("variants", ()):
            raise ValueError(f"Unknown scenario variant for {scenario_id}")
        measurements = config.get("measurements") or {}
        if not isinstance(measurements, dict) or not measurements.keys() <= config["applicable"].keys():
            raise ValueError(f"Unknown measurement criterion for {scenario_id}")
        bindings = config.get("evidence_bindings", {})
        validate_bindings(bindings, config["applicable"])
        if bindings.keys() & measurements.keys():
            raise ValueError(f"Evidence and snapshots overlap for {scenario_id}")
        if (definition.get("capture") or measurements) and not capture_available and not (
            config.get("preflight_not_applicable") is True
        ):
            raise ValueError(f"Capture dependency is required for {scenario_id}")
        if scenario_id == "WEB-FORM-03" and not config.get("preflight_not_applicable"):
            _check_test_submission(config.get("profile_context") or {})

def enqueue_catalogue(queue, run_id, selections, *, capture_id=None, content_route=None,
                      setup_ref=None, start_id=None, setup_id=None):
    """Enqueue explicit catalogue IDs after validating the entire selection."""
    _validate_catalogue(selections, capture_available=bool(capture_id))
    jobs = {}
    ordered = sorted(selections, key=lambda key: 0 if key == "UX-LANG-02A" else 1 if key == "UX-LANG-02D" else 2)
    for scenario_id in ordered:
        config = selections[scenario_id]
        language = config.get("language") or {}
        identity = f"{run_id}-{scenario_id}"
        enqueue_scenario(
            queue, identity, scenario_id, config["applicable"], config.get("observations") or {},
            capture_id=capture_id, variant=config.get("variant"),
            profile_context=config.get("profile_context"), interaction_id=config.get("interaction_id"),
            measurements=config.get("measurements"), content_route=content_route,
            evidence_bindings=config.get("evidence_bindings"),
            priority=config.get("priority", CHECKS.get(scenario_id, 50)), language=language,
            pairing_job=jobs.get("UX-LANG-02A") if scenario_id in CHECKS else None,
            data_job=jobs.get("UX-LANG-02D") if language.get("requires_data") else None,
            setup_ref=setup_ref, start_id=start_id, setup_id=setup_id,
            preflight_not_applicable=bool(setup_ref and config.get("preflight_not_applicable")),
        )
        jobs[scenario_id] = identity
    return jobs


def catalogue_results(queue, jobs):
    """Return one report row per test scenario, keyed by catalogue ID."""
    results = {}
    for scenario_id, entry in load_inventory().items():
        if entry.get("kind") == "support":
            continue
        identity = jobs.get(scenario_id)
        if identity is None:
            results[scenario_id] = {"state": "NESPUŠTĚNO", "verdict": None}
            continue
        row = queue.get_job(identity)
        if row is None:
            raise ValueError(f"Catalogue job is missing: {identity}")
        results[scenario_id] = {
            "state": row["state"], "verdict": row["verdict"],
            "result": json.loads(row["artifact"]) if row.get("artifact") else None,
        }
        artifact = results[scenario_id]["result"]
        if isinstance(artifact, dict) and (details := artifact.get("job_error")):
            results[scenario_id]["job_error"] = details
            results[scenario_id]["execution_status"] = artifact["execution_status"]
        elif isinstance(artifact, dict) and artifact.get("status") == "job_error":
            # Keep reports from the previous artifact format readable.
            results[scenario_id]["execution_status"] = (
                "CHYBA ÚLOHY" if row["state"] == "blocked" else "OPAKOVÁNÍ"
            )
        if scenario_id in CHECKS and results[scenario_id]["result"] is None:
            results[scenario_id]["result"] = json.loads(row["payload"]).get("verify_cpu")
        if scenario_id == "UX-LANG-02" or scenario_id in CHECKS:
            progress = queue.task_item_progress(identity)
            if progress["total"]:
                results[scenario_id]["items"] = progress
    return results


def _completed_artifact(queue, identity):
    row = queue.get_job(identity)
    if row is None or row["state"] != "done" or row["verdict"] != "SPLNĚNO":
        raise ValueError("Job has no committed artifact")
    return json.loads(row["artifact"])


def read_snapshot(queue, capture_id):
    manifest = _completed_artifact(queue, capture_id)
    ref = manifest.get("snapshot_ref")
    content = {k: v for k, v in manifest.items() if k != "snapshot_ref"}
    if snapshot_ref(content) != ref:
        raise ValueError("Snapshot checksum mismatch")
    return manifest


def resolve_artifact(root, manifest, url, profile, kind):
    for row in manifest["artifacts"]:
        if (row["url"], row["profile"], row["kind"]) == (url, profile, kind):
            return read_blob(root, row["sha256"])
    raise ValueError("Requested evidence is absent from snapshot")


SNAPSHOT_MEASUREMENTS = frozenset({
    "http.status", "http.final_url", "http.redirect_count", "http.header",
    "html.title", "html.lang", "html.selector_count", "html.selector_text",
    "html.selector_attribute", "html.json_ld_properties_match",
    "rendered_dom.selector_count", "rendered_dom.selector_text",
    "rendered_dom.selector_attribute", "file.sha256",
    "html.canonical_href", "html.robots_directives", "html.main_text",
    "html.missing_image_alt_count", "html.form_count", "html.link_targets",
    "html.active_mixed_content", "html.passive_mixed_content",
    "html.hreflang_targets", "html.link_target_present", "html.anchor_present",
    "html.heading_sequence_valid",
    "file.sitemap_urls", "http.cookie_attributes",
})


def _markup_measurement(page, field, binding, *, url):
    if field in {"active_mixed_content", "passive_mixed_content"}:
        from .base import check_a2_html_security

        return check_a2_html_security(url, str(page))[field]
    if field == "heading_sequence_valid":
        section = page.select_one(binding.get("selector", "main"))
        if section is None:
            raise ValueError("Content section was not captured")
        headings = [(int(node.name[1]), node.get_text(" ", strip=True))
                    for node in section.select("h1,h2,h3,h4,h5,h6")]
        return bool(headings and headings[0][0] == 1
                    and sum(level == 1 for level, _ in headings) == 1
                    and all(text for _, text in headings)
                    and all(second[0] <= first[0] + 1 for first, second in zip(headings, headings[1:])))
    if field == "canonical_href":
        canonical = page.select("link[rel~=canonical]")
        if len(canonical) > 1:
            raise ValueError("Multiple canonical declarations")
        return canonical[0].get("href", "") if canonical else ""
    if field == "robots_directives":
        return sorted({
            word.strip().lower()
            for item in page.select('meta[name="robots" i]')
            for word in item.get("content", "").split(",") if word.strip()
        })
    if field == "main_text":
        from .extended import strip_boilerplate_text

        return strip_boilerplate_text(str(page))
    if field == "missing_image_alt_count":
        return len(page.select('img:not([alt]):not([aria-hidden="true"]):not([role="presentation"])'))
    if field == "form_count":
        return len(page.find_all("form"))
    if field in {"hreflang_targets", "link_target_present"}:
        from urllib.parse import urljoin

        if field == "hreflang_targets":
            return {item["hreflang"]: urljoin(url, item["href"])
                    for item in page.select("link[hreflang][href]")}
        expected = urljoin(url, binding["target"])
        return any(urljoin(url, item["href"]) == expected for item in page.select("a[href]"))
    if field == "anchor_present":
        return page.find(id=binding["anchor"]) is not None
    if field == "link_targets":
        from urllib.parse import urljoin

        return sorted({urljoin(url, item["href"]) for item in page.select("a[href]")})
    if field == "title":
        return page.title.get_text(" ", strip=True) if page.title else ""
    if field == "lang":
        return page.html.get("lang", "") if page.html else ""
    if field == "json_ld_properties_match":
        expected = binding["properties"]
        if not isinstance(expected, dict) or not expected or "@type" not in expected:
            raise ValueError("Structured data requires expected properties and a type")
        records = []
        for script in page.find_all("script", type="application/ld+json"):
            try:
                records.append(json.loads(script.string or script.get_text()))
            except ValueError:
                return False
        while records:
            node = records.pop()
            if isinstance(node, list):
                records.extend(node)
            elif isinstance(node, dict):
                if all(key in node and node[key] == value for key, value in expected.items()):
                    return True
                records.extend(value for value in node.values() if isinstance(value, (dict, list)))
        return False

    items = page.select(binding["selector"])
    if field == "selector_count":
        return len(items)
    if len(items) != 1:
        raise ValueError("The markup selector must match exactly one element")
    if field == "selector_attribute":
        return items[0].get(binding["attribute"])
    return items[0].get_text(" ", strip=True)


def snapshot_observations(root, manifest, bindings):
    """Read configured observations and retain the evidence hash from the snapshot."""
    from bs4 import BeautifulSoup
    from bs4.exceptions import ParserRejectedMarkup
    from soupsieve.util import SelectorSyntaxError

    observations = {}
    for criterion, binding in bindings.items():
        try:
            if "each_mapped_page" in binding:
                spec = binding["each_mapped_page"]
                if not (manifest["scope"].get("map_ref") or manifest["scope"].get("setup_ref")) or spec.get("measurement") not in SNAPSHOT_MEASUREMENTS:
                    continue
                required = spec.get("content_selector", manifest["scope"].get("content_selector", "main"))
                profile = spec.get("profile", "default")
                candidates, failures = 0, []
                skipped = [gap["url"] for gap in manifest.get("gaps", ())
                           if gap["kind"] == "html" and gap["profile"] == profile]
                refs = []
                for item in manifest["artifacts"]:
                    if item["kind"] != "html" or item["profile"] != profile:
                        continue
                    url = item["url"]
                    try:
                        markup = BeautifulSoup(read_blob(root, item["sha256"]), "html.parser")
                        if not markup.select_one(required):
                            continue
                    except (OSError, ValueError, ParserRejectedMarkup):
                        skipped.append(url)
                        continue
                    candidates += 1
                    measured = snapshot_observations(root, manifest, {criterion: {**spec, "url": url}})
                    row = measured.get(criterion)
                    if row is None:
                        skipped.append(url)
                        continue
                    refs.extend(row["evidence"])
                    if type(row["actual"]) is not type(spec["equals"]) or row["actual"] != spec["equals"]:
                        failures.append({"url": url, "actual": row["actual"], "evidence": row["evidence"]})
                observations[criterion] = {
                    "complete": bool(refs and (failures or not skipped)), "actual": not failures,
                    "evidence": list(dict.fromkeys(refs)),
                    "coverage": {"examined_captured_pages": candidates, "unverified": skipped, "failures": failures},
                }
                continue
            if "all" in binding:
                probes = binding["all"]
                if not isinstance(probes, list) or not probes or any("all" in probe for probe in probes):
                    continue
                actual = snapshot_observations(root, manifest, dict(enumerate(probes)))
                if len(actual) != len(probes) or any(row["actual"] is None for row in actual.values()):
                    continue
                observations[criterion] = {
                    "complete": True,
                    "actual": all(actual[index]["actual"] == probe["equals"]
                                  for index, probe in enumerate(probes)),
                    "evidence": list(dict.fromkeys(ref for row in actual.values() for ref in row["evidence"])),
                }
                continue
            measurement = binding["measurement"]
            if measurement not in SNAPSHOT_MEASUREMENTS:
                continue
            kind, field = measurement.split(".")
            url = binding.get("url") or manifest["scope"].get("primary_url")
            profile = binding.get("profile", "default")
            raw = resolve_artifact(root, manifest, url, profile, kind)
            digest = sha256(raw).hexdigest()
            if kind == "http":
                metadata = json.loads(raw)
                if field == "redirect_count":
                    value = len(metadata["redirects"])
                elif field == "cookie_attributes":
                    value = metadata["cookies"]
                elif field == "header":
                    value = metadata["headers"].get(binding["header"].lower())
                else:
                    value = metadata[field]
            elif kind == "file":
                if field == "sitemap_urls":
                    from .base import evaluate_sitemap_xml

                    status = json.loads(resolve_artifact(root, manifest, url, profile, "http"))["status"]
                    sitemap_verdict, value = evaluate_sitemap_xml(status, raw)
                    if sitemap_verdict != "PASS":
                        raise ValueError("The captured sitemap cannot be parsed")
                else:
                    value = digest
            else:
                page = BeautifulSoup(raw, "html.parser")
                value = _markup_measurement(page, field, binding, url=url)
            evidence = [f"artifact://sha256/{digest}"]
            if measurement == "file.sitemap_urls":
                http = resolve_artifact(root, manifest, url, profile, "http")
                evidence.append(f"artifact://sha256/{sha256(http).hexdigest()}")
            observations[criterion] = {"complete": True, "actual": value, "evidence": evidence}
        except (KeyError, OSError, TypeError, ValueError, ParserRejectedMarkup, SelectorSyntaxError):
            continue
    return observations


def enqueue_block(queue, identity, block_id, *, capture_id, observation):
    return queue.enqueue(
        id=identity, task=identity, role="overovatel", resource="verify_cpu", phase="verify_cpu",
        domain="web_tester", depends_on=[(capture_id, True)],
        payload={"kind": "web_block", "block_id": block_id, "capture_id": capture_id,
                 "observation": observation},
    )


def keep_lease(queue, job, operation):
    renew_at = job["lease_until"] - 60

    def perform(*args):
        nonlocal renew_at
        if time() >= renew_at:
            if not queue.renew(job["id"], job["token"]):
                raise RuntimeError("Web audit worker lost its lease")
            renew_at = time() + 240
        return operation(*args)

    return perform


def handle_job(queue, job, *, artifact_root, collect, observe=None, review=None, interact=None, model=None, notify=None):
    payload = json.loads(job["payload"])
    if payload["kind"] == "web_setup":
        from .profile import run_setup

        return run_setup(queue, job, payload, artifact_root)
    if payload["kind"] in {"web_discovery", "web_capture_plan"}:
        from .profile import run_preflight_stage

        return run_preflight_stage(queue, job, payload, artifact_root)
    if payload["kind"] == "web_notification":
        return notify_run(queue, job, payload, notify)
    if payload["kind"] == "web_report":
        return write_report(queue, job, payload, artifact_root, catalogue_results)
    if payload["kind"] == "WEB-MAP-00":
        result = build_map(payload["scope"], payload["inventory"], coverage=payload["coverage"],
                           previous=payload["previous"], artifacts=payload["artifacts"])
        return queue.finish(job["id"], job["token"], result, verdict="SPLNĚNO")

    if payload["kind"] == "WEB-CAPTURE-00":
        prior = _completed_artifact(queue, payload["map_job_id"])["artifacts"] if payload["map_job_id"] else []
        for identity in payload["prior_capture_ids"]:
            try:
                prior.extend(read_snapshot(queue, identity)["artifacts"])
            except ValueError:
                continue
        scope = payload["scope"]
        checkpoint = None
        observed_map_ref = scope.get("observed_map_ref")
        try:
            if observed_map_ref:
                from .checkpoints import stage_checkpoint

                observed = json.loads(read_blob(artifact_root, observed_map_ref))
                prior.extend(observed["artifacts"])
                checkpoint = stage_checkpoint(queue, job)
            capture = keep_lease(queue, job, collect)
            manifest = collect_snapshot(
                Path(artifact_root), scope, payload["requirements"],
                lambda url, profile, kinds: capture(scope, url, profile, kinds), prior, checkpoint=checkpoint,
            )
        except (OSError, ValueError, KeyError) as error:
            if not observed_map_ref:
                raise
            from core.job_errors import RecoverableJobError

            return queue.record_job_error(
                job["id"], job["token"], RecoverableJobError("capture_failed", severity="critical"),
                notify=False, artifact_status="capture_failed", details={"reason": type(error).__name__},
            )
        # A snapshot is visible to dependents only through token-checked SQLite completion.
        return queue.finish(job["id"], job["token"], manifest, verdict="SPLNĚNO")

    manifest = read_snapshot(queue, payload["capture_id"]) if payload.get("capture_id") else None
    if manifest and payload.get("setup_ref") and manifest["scope"].get("setup_ref") != payload["setup_ref"]:
        raise ValueError("Scenario and capture refer to different setup versions")
    if payload.get("preflight_not_applicable"):
        return queue.finish(job["id"], job["token"], {
            "status": "not_applicable", "retry_class": "none", "setup_ref": payload["setup_ref"],
            "preflight": scenario_evidence(artifact_root, payload["setup_ref"], payload["scenario_id"], manifest),
        }, verdict="NEOVĚŘENO")
    if payload.get("scenario_id") in CHECKS:
        return handle_language_check(queue, job, payload, manifest, artifact_root, model)
    if payload["kind"] == "web_interaction":
        if interact is None:
            raise ValueError("No trusted interaction collector was configured")
        observed = interact(payload["descriptor"], manifest)
        if not isinstance(observed, dict):
            raise TypeError("The interaction collector must return named observations")
        result = {"descriptor": payload["descriptor"], "observations": observed,
                  "snapshot_ref": manifest["snapshot_ref"] if manifest else None}
        return queue.finish(job["id"], job["token"], result, verdict="SPLNĚNO")

    if payload["kind"] == "web_block":
        from .suite import evaluate_block

        observation = observe(payload, manifest) if observe else payload["observation"]
        result = evaluate_block(payload["block_id"], **observation)
    elif payload["kind"] == "web_scenario":
        definition = load_catalog()[payload["scenario_id"]]
        if payload["variant"] in definition.get("map_when", ()) and not (
            manifest and (manifest["scope"].get("map_ref") or manifest["scope"].get("setup_ref"))
        ):
            raise ValueError("Mapped scenario requires a pinned map in its capture")
        if payload.get("interaction_id"):
            record = _completed_artifact(queue, payload["interaction_id"])
            if record["snapshot_ref"] != (manifest["snapshot_ref"] if manifest else None):
                raise ValueError("Interaction record belongs to a different snapshot")
            payload["interaction"] = record
        if observe:
            observations = observe(payload, manifest)
        else:
            observations = payload["observations"] or payload.get("interaction", {}).get("observations", {})
        if manifest and payload.get("measurements"):
            observations = {key: value for key, value in observations.items() if key not in payload["measurements"]}
            observations = {**observations, **snapshot_observations(
                artifact_root, manifest, payload["measurements"],
            )}
        if payload.get("evidence_bindings"):
            observations = {**observations, **read_observations(artifact_root, payload["evidence_bindings"])}
        translation_details = None
        if definition.get("source") == "translation":
            from .translations import language_observations

            if not manifest or not (manifest["scope"].get("map_ref") or manifest["scope"].get("setup_ref")):
                raise ValueError("Translation comparison requires a pinned site map")
            saved_cpu = payload.get("verify_cpu", {})
            if job["phase"] == "verify_content" and saved_cpu.get("translation_checkpoints"):
                translation_details = saved_cpu["language_comparison"]
                observations = {
                    item["criterion_id"]: {"actual": item.get("actual"), "evidence": item["evidence"],
                                           "complete": item["verdict"] != "NEOVĚŘENO"}
                    for item in saved_cpu["criteria"]
                }
                observations["C2"]["complete"] = True
            elif job["phase"] == "verify_cpu":
                with closing(sqlite3.connect("")) as staging:
                    staging.execute("CREATE TABLE plan (item_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

                    def stage(row):
                        item_id = _ref([manifest["snapshot_ref"], row["url"], row["target_url"], row["field"]])
                        staging.execute("INSERT INTO plan VALUES (?, ?)", (item_id, json.dumps(row)))

                    observations, translation_details = language_observations(
                        artifact_root, manifest, on_pair=stage,
                    )
                    if observations["C2"]["complete"] and not queue.seed_task_items(job["id"], job["token"], (
                        (item_id, json.loads(data)) for item_id, data in staging.execute("SELECT * FROM plan")
                    )):
                        return False
            else:
                observations, translation_details = language_observations(artifact_root, manifest)
        reviewed = None
        if job["phase"] == "verify_content" and review is not None:
            requested = payload["verify_cpu"]["content_review"]
            requests = [
                {**item, "actual": observations.get(item["criterion_id"], {}).get("actual")}
                for item in requested
            ]
            if translation_details is not None and payload["verify_cpu"].get("translation_checkpoints"):
                requests[0]["actual"] = (
                    {**row, "_item_id": item_id, "_result": outcome}
                    for item_id, row, outcome in queue.task_items(job["id"])
                )
                requests[0]["checkpoint"] = lambda item_id, result: queue.finish_task_item(
                    job["id"], job["token"], item_id, result,
                )
            reviewed = review(requests)
        result = evaluate(payload["scenario_id"], definition, payload["applicable"],
                          observations, reviewed=reviewed)
        if payload.get("setup_ref"):
            result["setup_ref"] = payload["setup_ref"]
            result["preflight"] = scenario_evidence(
                artifact_root, payload["setup_ref"], payload["scenario_id"], manifest,
            )
        for criterion in result["criteria"]:
            coverage = observations.get(criterion["criterion_id"], {}).get("coverage")
            if coverage is not None:
                criterion["coverage"] = coverage
        if translation_details is not None:
            result["language_comparison"] = translation_details
            progress = queue.task_item_progress(job["id"])
            if progress["total"]:
                result["translation_checkpoints"] = True
                result["language_comparison"] = {**translation_details, "items": progress}

            for criterion in result["criteria"]:
                if criterion["criterion_id"] == "C2":
                    criterion.pop("actual", None)
                    if reviewed and reviewed.get("C2", {}).get("details"):
                        criterion["review_details"] = reviewed["C2"]["details"]
    else:
        raise ValueError("Unknown web audit job type")

    if manifest:
        result["snapshot_ref"] = manifest["snapshot_ref"]
    progress = result.get("language_comparison", {}).get("items", {})
    incomplete_review = job["phase"] == "verify_content" and bool(progress.get("pending"))
    result["retry_class"] = "technical" if incomplete_review else "none"
    if incomplete_review:
        result["verdict"] = "NEOVĚŘENO"
    if job["phase"] == "verify_content":
        return queue.finish_verification(job["id"], job["token"], result, result["verdict"])
    review_ids = {item["criterion_id"] for item in result.get("content_review", ())}
    open_ids = {item["criterion_id"] for item in result.get("criteria", ())
                if item["verdict"] == "NEOVĚŘENO"}
    if payload.get("content_route", {}).get("provider") == "local":
        usable_text = any(isinstance(observations.get(key, {}).get("actual"), str)
                          and observations[key]["actual"].strip() for key in review_ids)
        can_review = bool(review_ids and (usable_text or (translation_details is not None and "C2" in review_ids)))
        if definition.get("implementation_batch") == "catalogue_extension":
            can_review = can_review and review_ids == open_ids
    else:
        can_review = bool(review_ids and review_ids == open_ids)
    readiness = "ready" if review is not None and can_review else "not_needed"
    return queue.advance_after_verify_cpu(job["id"], job["token"], readiness, result)
