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
from .journey_evidence import same_journey_settings
from .language_checks import CHECKS, handle_language_check, validate_settings
from .preflight import scenario_evidence
from . import analytics, checkout, consent, journeys, pricing, promotions, registration, returns, shop_search, stock_reservation
from .reporting import notify_run, write_report
from .scenarios import evaluate, load_catalog, load_inventory


PROJECT_JOURNEYS = {
    identity: evaluator for evaluator in (checkout, returns, analytics, consent, promotions, stock_reservation)
    for identity in evaluator.SCENARIOS
}


MATCHED_JOURNEY_FOLLOWUPS = {
    **dict.fromkeys(checkout.ORDER_FOLLOWUPS, (checkout.ORDER_WEB, "checkout_evidence")),
    **dict.fromkeys(returns.FOLLOWUPS, (returns.WEB_SUBMISSION, "return_evidence")),
    checkout.AI_BACKEND: (checkout.AI_WEB, "ai_checkout"),
    analytics.COLLECTOR: (analytics.WEB_DISPATCH, "journey_evidence"),
}

WEB_TEST_PREREQUISITES = {
    promotions.SCENARIO: (promotions.WEB_SCENARIO, "promotion_predecessor"),
    stock_reservation.SCENARIO: (stock_reservation.WEB_SCENARIO, "web_predecessor"),
    **dict.fromkeys(registration.FOLLOWUPS, (registration.SUBMISSION, "registration_predecessor")),
    **{identity: (web_id, "submission_predecessor") for identity, (web_id, _) in MATCHED_JOURNEY_FOLLOWUPS.items()},
}


def validate_web_prerequisites(selections, *, queue=None, run_id=None):
    for scenario_id, (web_id, _) in WEB_TEST_PREREQUISITES.items():
        if scenario_id in selections and web_id not in selections:
            if queue is None or not _web_prerequisite_result(queue, scenario_id, run_id):
                raise ValueError(f"{scenario_id} requires {web_id} in the same run")
    for identity, (web_id, _) in MATCHED_JOURNEY_FOLLOWUPS.items():
        if identity in selections and web_id in selections:
            field = PROJECT_JOURNEYS[identity].PROFILE_FIELDS[identity]
            submission = selections[web_id]
            followup = selections[identity]
            if (not isinstance(submission, dict) or not isinstance(followup, dict)
                    or not same_journey_settings(submission.get(field), followup.get(field))):
                raise ValueError(f"{identity} requires the same target and correlation as {web_id}")


def project_journey_contexts(scope, selections):
    consent.validate_selection(scope, selections)
    return {identity: PROJECT_JOURNEYS[identity].context(identity, scope)
            for identity in PROJECT_JOURNEYS.keys() & selections.keys()}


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


def enqueue_capture(queue, scope, requests, *, map_job_id=None, prior_capture_ids=(), start_id=None, setup_id=None,
                    historical=None):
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
    identity_fields = ["scope", "requirements"]
    if historical:
        payload["historical"] = historical
        identity_fields.append("historical")
    identity = "capture-" + _ref({key: payload[key] for key in identity_fields})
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
        if any(saved.get(key) != payload[key] for key in ["kind", *identity_fields]):
            raise
    return identity


def _check_test_submission(context):
    if (not all(context.get(key) is True for key in ("authorized_test_form", "isolated_recipient"))
            or not isinstance(context.get("correlation_id"), str) or not context["correlation_id"].strip()):
        raise ValueError("Test submission requires an isolated recipient and correlation identity")


def _validate_consent_gate(queue, identity, run_id):
    expected = f"{run_id}-{consent.PRECHECK}"
    row = queue.get_job(expected) if identity == expected else None
    if not row or json.loads(row["payload"]).get("scenario_id") != consent.PRECHECK:
        raise ValueError("Consent tests require the precheck from the same run")


def _failed_consent_gate(queue, identity):
    row = queue.get_job(identity) if identity else None
    if row and row["verdict"] == "NESPLNĚNO" and row.get("artifact"):
        criteria = json.loads(row["artifact"]).get("criteria", ())
        if any(item.get("coverage", {}).get("reason") == consent.PRECHECK_REASON for item in criteria):
            return {"job_id": identity, "verdict": row["verdict"]}
    return None


def enqueue_interaction(queue, descriptor, *, capture_id=None, start_id=None, setup_id=None,
                        product_predecessor=None, consent_gate=None):
    required = ("environment", "run_id", "profile", "action", "expected")
    if any(key not in descriptor for key in required):
        raise ValueError("Interaction descriptor is missing its provenance")
    action = descriptor["action"]
    if action == "submit":
        _check_test_submission(descriptor)
    if action == "isolated_form_submission":
        if descriptor["environment"] != "test":
            raise ValueError("Isolated form submission requires environment test")
        _check_test_submission(descriptor.get("profile_context") or {})
    if action in registration.ACTIONS.values():
        registration.validate_descriptor(descriptor)
    payload = {"kind": "web_interaction", "descriptor": descriptor, "capture_id": capture_id}
    prerequisites = [(ref, ref != start_id) for ref in (capture_id, start_id, setup_id) if ref]
    if product_predecessor:
        if action != shop_search.ACTION:
            raise ValueError("Product prerequisite requires a shop search interaction")
        prior = queue.get_job(product_predecessor)
        expected_id = f"{descriptor['run_id']}-{shop_search.PREDECESSOR}"
        prior_payload = json.loads(prior["payload"]) if prior else {}
        if (product_predecessor != expected_id or prior_payload.get("scenario_id") != shop_search.PREDECESSOR
                or prior_payload.get("capture_id") != capture_id
                or prior_payload.get("applicable", {}).get("C2")
                != {"operator": "eq", "expected": descriptor["expected"]["sku"]}):
            raise ValueError("Shop search needs the preceding SKU verification from the same run and capture")
        payload["product_predecessor"] = product_predecessor
        prerequisites.append((product_predecessor, True))
    if action == consent.PRECHECK_ACTION:
        consent.validate_precheck_options(descriptor["expected"])
    if consent_gate:
        if action == consent.PRECHECK_ACTION:
            raise ValueError("Consent precheck cannot depend on itself")
        _validate_consent_gate(queue, consent_gate, descriptor["run_id"])
        payload["consent_gate"] = consent_gate
        prerequisites.append((consent_gate, False))
    if action == registration.ACTIONS['SHOP-REG-03']:
        identity = "interaction-" + _ref([action, descriptor["site_id"], descriptor["run_id"],
                                          descriptor["profile_context"]["correlation_id"]])
    else:
        identity = "interaction-" + _ref(payload)
    try:
        queue.enqueue(id=identity, task=identity, role="web_capture", resource="browser",
                      phase="specialist", domain="web_tester", payload=payload,
                      max_attempts=1, depends_on=prerequisites)
    except sqlite3.IntegrityError:
        existing = queue.get_job(identity)
        if not existing or json.loads(existing["payload"]) != payload:
            raise
    return identity


def _web_prerequisite_result(queue, dependent_id, run_id):
    if not isinstance(run_id, str) or not run_id.strip():
        return None
    web_id, _ = WEB_TEST_PREREQUISITES[dependent_id]
    row = queue.get_job(f"{run_id}-{web_id}")
    if row and json.loads(row["payload"]).get("scenario_id") == web_id:
        return row
    return None


def _interaction_descriptor(queue, scenario_payload):
    interaction_id = scenario_payload.get("interaction_id")
    interaction = queue.get_job(interaction_id) if interaction_id else None
    return json.loads(interaction["payload"]).get("descriptor", {}) if interaction else {}


def _contact_form_descriptor(queue, scenario_payload, scope):
    descriptor = _interaction_descriptor(queue, scenario_payload)
    if (descriptor.get("action") != journeys.CONTACT_FORM_ACTION or descriptor.get("contact_form_web") is not True
            or not all(isinstance(scope.get(key), str) and scope[key].strip() for key in ("site_id", "run_id"))
            or any(descriptor.get(key) != scope.get(key) for key in ("run_id", "site_id", "environment"))):
        raise ValueError("Contact form receipt verification requires the matching web submission")
    journeys.contact_form_target(descriptor, scope)
    return descriptor


def _contact_form_predecessor(queue, identity, scope):
    run_id = scope.get("run_id")
    if scope.get("environment") != "test" or not run_id or identity != f"{run_id}-{journeys.CONTACT_FORM_RECEIPT}":
        raise ValueError("Contact form receipt verification requires the current test run")
    predecessor = f"{run_id}-{journeys.CONTACT_FORM_WEB}"
    row = queue.get_job(predecessor)
    payload = json.loads(row["payload"]) if row else {}
    if payload.get("scenario_id") != journeys.CONTACT_FORM_WEB:
        raise ValueError("Contact form receipt verification requires the web scenario in the same run")
    if not payload.get("preflight_not_applicable"):
        _contact_form_descriptor(queue, payload, scope)
    return predecessor


def _activation_predecessors(queue, identity, settings, scope, capture_id):
    registration.activation_options(settings, scope)
    run_id = scope.get("run_id")
    if not isinstance(run_id, str) or identity != f"{run_id}-{registration.ACTIVATION}":
        raise ValueError("Account activation requires the current registration run")
    prerequisites = [f"{run_id}-{scenario_id}" for scenario_id in registration.ACTIVATION_PREREQUISITES]
    receipts = []
    for scenario_id, job_id in zip(registration.ACTIVATION_PREREQUISITES, prerequisites, strict=True):
        row = queue.get_job(job_id)
        payload = json.loads(row["payload"]) if row else {}
        receipt = payload.get("registration_receipt")
        if (payload.get("scenario_id") != scenario_id
                or not payload.get("preflight_not_applicable") and (
                    not capture_id or payload.get("capture_id") != capture_id
                    or payload.get("registration_predecessor") != f"{run_id}-{registration.SUBMISSION}"
                )):
            raise ValueError("Account activation requires both registration proofs from the same run and capture")
        receipts.append(registration.receipt_options(scenario_id, receipt, scope))
    account, mailbox = receipts
    if (account["account_state"] != "pending_verification"
            or account["correlation_id"] != mailbox["correlation_id"]):
        raise ValueError("Account activation requires the matching account awaiting verification and mailbox")
    return prerequisites


def enqueue_scenario(queue, identity, scenario_id, applicable, observations, *, capture_id=None,
                     variant=None, profile_context=None, priority=50, interaction_id=None, measurements=None, content_route=None, evidence_bindings=None, language=None, pairing_job=None, data_job=None, setup_ref=None, start_id=None, setup_id=None, preflight_not_applicable=False, pricing_settings=None, pricing_context=None, requires_product_search=False, ai_checkout=None, checkout_evidence=None, return_evidence=None, journey_evidence=None, consent_predecessor=None, consent_gate=None,
                     promotion_predecessor=None, web_predecessor=None, registration_receipt=None, registration_scope=None,
                     registration_activation=None, contact_form_scope=None):
    contact_form_predecessor = None
    if scenario_id in journeys.SPLIT_CONTACT_FORM:
        journeys.validate_contact_form_profile(scenario_id, {
            "applicable": applicable, "observations": observations, "measurements": measurements,
            "evidence_bindings": evidence_bindings, "variant": variant, "interaction_id": interaction_id,
        })
    if not preflight_not_applicable and scenario_id in journeys.SPLIT_CONTACT_FORM:
        if scenario_id == journeys.CONTACT_FORM_WEB:
            _contact_form_descriptor(queue, {"interaction_id": interaction_id}, contact_form_scope or {})
        else:
            contact_form_predecessor = _contact_form_predecessor(queue, identity, contact_form_scope or {})
            contact_form_scope = {key: contact_form_scope[key]
                                  for key in ("run_id", "site_id", "environment", "allowed_hosts", "allowed_ports", "path_prefixes")
                                  if key in contact_form_scope}
    activation_predecessors = ()
    if scenario_id == registration.ACTIVATION and not preflight_not_applicable:
        activation_predecessors = _activation_predecessors(
            queue, identity, registration_activation, registration_scope or {}, capture_id,
        )
    definition = load_catalog()[scenario_id]
    if scenario_id in pricing.SCENARIOS:
        applicable = pricing.CRITERIA if applicable is None else applicable
        pricing.validate_settings(scenario_id, {
            "applicable": applicable, "pricing": pricing_settings, "observations": observations,
            "measurements": measurements, "evidence_bindings": evidence_bindings, "interaction_id": interaction_id,
        })
        applicable = pricing.CRITERIA
        if (not isinstance(pricing_context, dict) or set(pricing_context) != {"run_id", "site_id", "environment"}
                or not all(isinstance(value, str) and value for value in pricing_context.values())):
            raise ValueError("Pricing scenario needs the project run, site and environment")
    if journey := PROJECT_JOURNEYS.get(scenario_id):
        evidence = journey_evidence or return_evidence or checkout_evidence or ai_checkout or {}
        applicable = journey.criteria(scenario_id) if applicable is None else applicable
        field = journey.PROFILE_FIELDS[scenario_id]
        journey.validate_settings(scenario_id, {
            "applicable": applicable, field: evidence.get("settings"),
            "observations": observations, "measurements": measurements, "evidence_bindings": evidence_bindings,
            "interaction_id": interaction_id, "variant": variant,
        })
        journey.context(scenario_id, evidence.get("context", {}))
    if scenario_id == consent.BACKEND and not preflight_not_applicable:
        expected_id = f"{evidence['context']['run_id']}-{consent.SUBMISSION}"
        prior = queue.get_job(expected_id) if consent_predecessor == expected_id else None
        record = json.loads(prior["payload"]) if prior else {}
        sent = record.get("journey_evidence", {})
        if (record.get("scenario_id") != consent.SUBMISSION or sent.get("context") != evidence["context"]
                or not consent.matching_subject(sent.get("settings", {}), evidence["settings"])):
            raise ValueError("Backend consent verification requires the matching submission from the same run")
    elif consent_predecessor:
        raise ValueError("Only active backend consent verification has a consent prerequisite")
    if promotion_predecessor:
        if scenario_id != promotions.SCENARIO or (web_predecessor and web_predecessor != promotion_predecessor):
            raise ValueError("Invalid promotion prerequisite")
        web_predecessor = promotion_predecessor
    if scenario_id in WEB_TEST_PREREQUISITES and not preflight_not_applicable:
        web_id, _ = WEB_TEST_PREREQUISITES[scenario_id]
        scope = registration_scope if scenario_id in registration.FOLLOWUPS else evidence["context"]
        run_id = (scope or {}).get("run_id")
        prior = _web_prerequisite_result(queue, scenario_id, run_id)
        if not prior or web_predecessor != prior["id"]:
            raise ValueError(f"{scenario_id} requires {web_id} in the same run")
        if scenario_id in MATCHED_JOURNEY_FOLLOWUPS:
            _, evidence_field = MATCHED_JOURNEY_FOLLOWUPS[scenario_id]
            sent = json.loads(prior["payload"]).get(evidence_field, {})
            if (identity != f"{run_id}-{scenario_id}" or sent.get("context") != scope
                    or not same_journey_settings(sent.get("settings"), evidence["settings"])):
                raise ValueError(f"{scenario_id} requires the matching web submission")
        if scenario_id in registration.FOLLOWUPS:
            registration.receipt_options(scenario_id, registration_receipt, scope)
            prior_payload = json.loads(prior["payload"])
            if not prior_payload.get("preflight_not_applicable"):
                descriptor = _interaction_descriptor(queue, prior_payload)
                subject = (descriptor.get("profile_context") or {}).get("correlation_id")
                if (identity != f"{run_id}-{scenario_id}" or not capture_id
                        or prior_payload.get("capture_id") != capture_id
                        or any(descriptor.get(key) != scope.get(key) for key in ("run_id", "site_id", "environment"))
                        or descriptor.get("submission_only") is not True
                        or subject != registration_receipt["correlation_id"]):
                    raise ValueError("Registration verification requires the matching test submission")
    elif web_predecessor:
        raise ValueError("Only active server scenarios can have a web prerequisite")
    if variant and variant not in definition.get("variants", ()):
        raise ValueError("Unknown scenario variant")
    if (definition.get("capture") or measurements) and not capture_id and not preflight_not_applicable:
        raise ValueError("Scenario requires a capture dependency")
    if scenario_id in registration.SCENARIOS:
        registration.validate_profile(scenario_id, {
            "applicable": applicable, "observations": observations, "measurements": measurements,
            "interaction_id": interaction_id, "evidence_bindings": evidence_bindings,
            "preflight_not_applicable": preflight_not_applicable,
        })
        if scenario_id in registration.ACTIONS and not preflight_not_applicable:
            descriptor = _interaction_descriptor(queue, {"interaction_id": interaction_id})
            if (descriptor.get("action") != registration.ACTIONS[scenario_id]
                    or (descriptor.get("submission_only") is True) != (scenario_id == registration.SUBMISSION)):
                raise ValueError("Registration evidence must come from the corresponding interaction")
    product_predecessor = None
    if scenario_id == shop_search.SCENARIO:
        shop_search.validate_scenario({"applicable": applicable or shop_search.CRITERIA,
                                      "observations": observations, "measurements": measurements,
                                      "evidence_bindings": evidence_bindings})
        applicable = shop_search.CRITERIA
        if not preflight_not_applicable:
            interaction = queue.get_job(interaction_id)
            record = json.loads(interaction["payload"]) if interaction else {}
            product_predecessor = record.get("product_predecessor")
            if (record.get("capture_id") != capture_id or record.get("descriptor", {}).get("action") != shop_search.ACTION
                    or bool(product_predecessor) != requires_product_search):
                raise ValueError("Shop search requires its own interaction and configured prerequisite")
    if scenario_id == consent.PRECHECK:
        consent.validate_precheck_profile({
            "applicable": applicable, "observations": observations, "measurements": measurements,
            "evidence_bindings": evidence_bindings, "interaction_id": interaction_id,
            "variant": variant, "preflight_not_applicable": preflight_not_applicable,
        })
        if not preflight_not_applicable:
            interaction = queue.get_job(interaction_id)
            descriptor = json.loads(interaction["payload"]).get("descriptor", {}) if interaction else {}
            if descriptor.get("action") != consent.PRECHECK_ACTION or identity != f"{descriptor.get('run_id')}-{scenario_id}":
                raise ValueError("Consent precheck requires its own interaction from the same run")
    if consent_gate:
        suffix = f"-{scenario_id}"
        if scenario_id not in consent.GATED_SCENARIOS or not identity.endswith(suffix):
            raise ValueError("Consent precheck can only gate subsequent consent scenarios")
        _validate_consent_gate(queue, consent_gate, identity.removesuffix(suffix))
    if scenario_id in {journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB} and not preflight_not_applicable:
        _check_test_submission(profile_context or {})
        if (scenario_id == journeys.CONTACT_FORM_COMBINED
                and _interaction_descriptor(queue, {"interaction_id": interaction_id}).get("contact_form_web") is True):
            raise ValueError("The combined contact form scenario requires combined submission evidence")
    payload = {"kind": "web_scenario", "scenario_id": scenario_id, "applicable": applicable,
               "observations": observations, "capture_id": capture_id, "variant": variant,
               "interaction_id": interaction_id, "measurements": measurements or {},
               "evidence_bindings": evidence_bindings or {},
               "language": language or {}, "pairing_job": pairing_job, "data_job": data_job,
               "content_route": content_route or {"provider": "none"},
               **({"pricing": pricing_settings, "pricing_context": pricing_context} if pricing_settings else {}),
               **({"ai_checkout": ai_checkout} if ai_checkout else {}),
               **({"checkout_evidence": checkout_evidence} if checkout_evidence else {}),
               **({"return_evidence": return_evidence} if return_evidence else {}),
               **({"journey_evidence": journey_evidence} if journey_evidence else {}),
               **({"registration_receipt": registration_receipt} if registration_receipt else {}),
               **({"registration_activation": registration_activation, "activation_predecessors": activation_predecessors}
                  if activation_predecessors else {}),
               **({"contact_form_predecessor": contact_form_predecessor, "contact_form_scope": contact_form_scope}
                  if contact_form_predecessor else {}),
               **({"consent_predecessor": consent_predecessor} if consent_predecessor else {}),
               **({WEB_TEST_PREREQUISITES[scenario_id][1]: web_predecessor} if web_predecessor else {}),
               **({"consent_gate": consent_gate} if consent_gate else {}),
               **({"product_predecessor": product_predecessor} if product_predecessor else {}),
               **({"setup_ref": setup_ref, "preflight_not_applicable": preflight_not_applicable}
                  if setup_ref else {})}
    dependencies = [(ref, True) for ref in dict.fromkeys((capture_id, interaction_id, setup_id, web_predecessor))
                    if ref]
    dependencies.extend((ref, True) for ref in activation_predecessors)
    dependencies.extend((ref, False) for ref in (pairing_job, data_job, start_id, consent_gate, contact_form_predecessor) if ref)
    if consent_predecessor:
        dependencies.append((consent_predecessor, not consent_gate))
    try:
        return queue.enqueue(
            id=identity, task=identity, role="overovatel", resource="verify_cpu", phase="verify_cpu",
            priority=priority, domain="web_tester", depends_on=dependencies, payload=payload,
            max_attempts=1 if scenario_id == registration.ACTIVATION else 3,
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
        if not isinstance(config, dict):
            raise ValueError(f"Missing project settings for {scenario_id}")
        if scenario_id in pricing.SCENARIOS:
            pricing.validate_settings(scenario_id, config)
            if type(config.get("priority", 50)) is not int:
                raise ValueError(f"Invalid priority for {scenario_id}")
            continue
        if journey := PROJECT_JOURNEYS.get(scenario_id):
            journey.validate_settings(scenario_id, config)
            if type(config.get("priority", 50)) is not int:
                raise ValueError(f"Invalid priority for {scenario_id}")
            continue
        if scenario_id == shop_search.SCENARIO:
            shop_search.validate_scenario(config)
            if type(config.get("priority", 50)) is not int:
                raise ValueError("Invalid shop search priority")
            continue
        if scenario_id == consent.PRECHECK:
            consent.validate_precheck_profile(config)
        if scenario_id in registration.SCENARIOS:
            registration.validate_profile(scenario_id, config)
        if scenario_id in journeys.SPLIT_CONTACT_FORM:
            journeys.validate_contact_form_profile(scenario_id, config)
        if not isinstance(config.get("applicable"), dict):
            raise ValueError(f"Missing project criteria for {scenario_id}")
        definition = catalogue[scenario_id]
        if type(config.get("priority", 50)) is not int:
            raise ValueError(f"Invalid priority for {scenario_id}")
        if scenario_id in CHECKS and not capture_available and not config.get("preflight_not_applicable"):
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
        if scenario_id in {journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB} and not config.get("preflight_not_applicable"):
            _check_test_submission(config.get("profile_context") or {})

def enqueue_catalogue(queue, run_id, selections, *, capture_id=None, content_route=None,
                      setup_ref=None, start_id=None, setup_id=None, scope=None, consent_gate=None):
    """Enqueue explicit catalogue IDs after validating the entire selection."""
    _validate_catalogue(selections, capture_available=bool(capture_id))
    pricing_context = None
    if pricing.SCENARIOS & selections.keys():
        scope = scope or {}
        pricing_context = {"run_id": run_id, "site_id": scope.get("site_id"), "environment": scope.get("environment")}
        if not all(isinstance(value, str) and value for value in pricing_context.values()):
            raise ValueError("Pricing scenario needs the project run, site and environment")
    journey_contexts = project_journey_contexts({**(scope or {}), "run_id": run_id}, selections)
    validate_web_prerequisites(selections, queue=queue, run_id=run_id)
    journeys.validate_contact_form_selection(selections)
    if registration.ACTIVATION in selections:
        registration.validate_selection(selections)
    jobs = {}
    order = {consent.PRECHECK: -1, "UX-LANG-02A": 0, "UX-LANG-02D": 1,
             consent.BACKEND: 3, **dict.fromkeys(WEB_TEST_PREREQUISITES, 3),
             registration.ACTIVATION: 4, journeys.CONTACT_FORM_RECEIPT: 4}
    ordered = sorted(selections, key=lambda key: order.get(key, 2))
    for scenario_id in ordered:
        config = selections[scenario_id]
        language = config.get("language") or {}
        identity = f"{run_id}-{scenario_id}"
        not_applicable = bool(setup_ref and config.get("preflight_not_applicable"))
        web_predecessor = None
        if scenario_id in WEB_TEST_PREREQUISITES and not not_applicable:
            web_id, _ = WEB_TEST_PREREQUISITES[scenario_id]
            web_predecessor = f"{run_id}-{web_id}"
        journey = PROJECT_JOURNEYS.get(scenario_id)
        field = journey.PROFILE_FIELDS[scenario_id] if journey else None
        evidence = {"settings": config[field], "context": journey_contexts[scenario_id]} if field else None
        if scenario_id == consent.BACKEND:
            network_scope = consent.backend_scope(scope or {}, config[field])
            if network_scope:
                evidence["backend_scope"] = network_scope
        enqueue_scenario(
            queue, identity, scenario_id, config.get("applicable"), config.get("observations") or {},
            capture_id=None if not_applicable or scenario_id == journeys.CONTACT_FORM_RECEIPT else capture_id,
            variant=config.get("variant"),
            profile_context=config.get("profile_context"), interaction_id=config.get("interaction_id"),
            measurements=config.get("measurements"), content_route=content_route,
            evidence_bindings=config.get("evidence_bindings"),
            priority=config.get("priority", CHECKS.get(scenario_id, 50)), language=language,
            pairing_job=jobs.get("UX-LANG-02A") if scenario_id in CHECKS and not not_applicable else None,
            data_job=jobs.get("UX-LANG-02D") if language.get("requires_data") and not not_applicable else None,
            setup_ref=setup_ref, start_id=start_id, setup_id=setup_id,
            preflight_not_applicable=not_applicable,
            pricing_settings=config.get("pricing") if scenario_id in pricing.SCENARIOS else None,
            pricing_context=pricing_context if scenario_id in pricing.SCENARIOS else None,
            requires_product_search=config.get("requires_product_search", False),
            ai_checkout=evidence if field == "ai_purchase" else None,
            checkout_evidence=evidence if field == "checkout" else None,
            return_evidence=evidence if field == "returns" else None,
            journey_evidence=evidence if field not in {"ai_purchase", "checkout", "returns"} else None,
            consent_predecessor=jobs.get(consent.SUBMISSION) if scenario_id == consent.BACKEND and not not_applicable else None,
            web_predecessor=web_predecessor,
            registration_receipt=config.get("registration_receipt") if scenario_id in registration.FOLLOWUPS else None,
            registration_scope={**(scope or {}), "run_id": run_id}
            if scenario_id in registration.FOLLOWUPS or scenario_id == registration.ACTIVATION else None,
            registration_activation=config.get("registration_activation") if scenario_id == registration.ACTIVATION else None,
            contact_form_scope={**(scope or {}), "run_id": run_id} if scenario_id in journeys.SPLIT_CONTACT_FORM else None,
            consent_gate=(consent_gate or jobs.get(consent.PRECHECK))
            if scenario_id in consent.GATED_SCENARIOS and not not_applicable else None,
        )
        jobs[scenario_id] = identity
    return jobs


def catalogue_results(queue, jobs):
    """Return one report row per test scenario, keyed by catalogue ID."""
    results = {}
    prerequisite_fields = {shop_search.SCENARIO: "product_predecessor", consent.BACKEND: "consent_predecessor",
                           **{key: field for key, (_, field) in WEB_TEST_PREREQUISITES.items()}}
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
        if scenario_id in prerequisite_fields and row["state"] == "blocked":
            predecessor = json.loads(row["payload"]).get(prerequisite_fields[scenario_id])
            prior = queue.get_job(predecessor) if predecessor else None
            if prior and prior["verdict"] != "SPLNĚNO":
                results[scenario_id]["blocked_by"] = {"job_id": predecessor, "verdict": prior["verdict"]}
            elif isinstance(results[scenario_id]["result"], dict):
                blocked_by = results[scenario_id]["result"].get("blocked_by")
                if blocked_by:
                    results[scenario_id]["blocked_by"] = blocked_by
        if scenario_id == registration.ACTIVATION and row["state"] == "blocked":
            payload = json.loads(row["payload"])
            if prior := _failed_activation_prerequisite(queue, payload):
                results[scenario_id]["blocked_by"] = prior
        if scenario_id in consent.GATED_SCENARIOS and row["state"] == "blocked":
            gate = json.loads(row["payload"]).get("consent_gate")
            if blocked_by := _failed_consent_gate(queue, gate):
                results[scenario_id]["blocked_by"] = blocked_by
                results[scenario_id]["execution_status"] = "PŘESKOČENO"
        if scenario_id in {journeys.CONTACT_FORM_COMBINED, journeys.CONTACT_FORM_WEB} and row["state"] == "blocked":
            interaction_id = json.loads(row["payload"]).get("interaction_id")
            prior = queue.get_job(interaction_id) if interaction_id else None
            submission = json.loads(prior["artifact"]).get("form_submission") if prior and prior.get("artifact") else None
            if not submission and interaction_id:
                correlation = queue.web_form_submission_correlation(interaction_id)
                if correlation:
                    submission = {"status": "outcome_unknown", "mode": "reserved", "correlation_id": correlation}
            if submission:
                results[scenario_id]["form_submission"] = submission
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


def _failed_activation_prerequisite(queue, payload):
    for predecessor in payload.get("activation_predecessors", ()):
        prior = queue.get_job(predecessor)
        if not prior or prior["state"] != "done" or prior["verdict"] != "SPLNĚNO":
            return {"job_id": predecessor, "verdict": prior["verdict"] if prior else None}
    return None


def _contact_form_receipt_result(queue, payload, root):
    web_job_id = payload["contact_form_predecessor"]
    predecessor = queue.get_job(web_job_id)
    if not predecessor or predecessor["state"] not in {"done", "blocked"}:
        return {}, {"web_job_id": web_job_id, "status": "awaiting_web"}
    status = {"web_job_id": web_job_id, "status": "no_recorded_attempt"}
    web_job = json.loads(predecessor["payload"])
    if web_job.get("preflight_not_applicable"):
        return {}, {**status, "status": "not_applicable"}
    scope = payload["contact_form_scope"]
    descriptor = _contact_form_descriptor(queue, web_job, scope)
    correlation = descriptor["profile_context"]["correlation_id"]
    status["correlation_id"] = correlation
    reservation = queue.web_form_submission_job(scope["site_id"], correlation)
    if not reservation:
        return {}, status
    attempt = queue.get_job(reservation)
    if attempt and attempt["state"] in {"pending", "running"}:
        return {}, {**status, "status": "attempt_in_progress"}
    record = json.loads(attempt["artifact"]) if attempt and attempt.get("artifact") else {}
    post = record.get("observations", {}).get("C2", {})
    confirmed_post = (reservation == web_job["interaction_id"]
                      and post.get("complete") is True and post.get("actual") is True)
    observations = journeys.contact_form_receipt(descriptor, scope, root, confirmed_post=confirmed_post)
    status["mode"] = "after_web" if confirmed_post else "receipt_only"
    if receipt := observations.get("C1"):
        status["status"] = "receipt_verified" if receipt["actual"] else "receipt_mismatch"
    else:
        status["status"] = "outcome_unknown"
    return observations, status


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


def _historical_artifacts(queue, scope, policy):
    allowed = {(item["url"], item["profile"], kind) for item in policy["requirements"] for kind in item["kinds"]}
    scope_keys = ("site_id", "environment", "revision")
    for identity in policy["capture_ids"]:
        try:
            manifest = read_snapshot(queue, identity)
        except ValueError:
            continue
        source = manifest["scope"]
        if source["run_id"] == scope["run_id"] or any(source.get(key) != scope.get(key) for key in scope_keys):
            continue
        for row in manifest["artifacts"]:
            profile = row["profile"]
            key = (row["url"], profile, row["kind"])
            if (key in allowed and row["run_id"] != scope["run_id"]
                    and row.get("revision") == scope.get("revision")
                    and source.get("browser_profiles", {}).get(profile, {}) == scope.get("browser_profiles", {}).get(profile, {})):
                yield row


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

    def perform(*args, **kwargs):
        nonlocal renew_at
        if time() >= renew_at:
            if not queue.renew(job["id"], job["token"]):
                raise RuntimeError("Web audit worker lost its lease")
            renew_at = time() + 240
        return operation(*args, **kwargs)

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
            historical = payload.get("historical") or {}
            manifest = collect_snapshot(
                Path(artifact_root), scope, payload["requirements"],
                lambda url, profile, kinds: capture(scope, url, profile, kinds), prior, checkpoint=checkpoint,
                historical=_historical_artifacts(queue, scope, historical) if historical else (),
                historical_max_age_seconds=historical.get("max_age_seconds"),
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

    if gate := payload.get("consent_gate"):
        if blocked_by := _failed_consent_gate(queue, gate):
            result = {"status": "not_applicable", "retry_class": "none", "reason": consent.PRECHECK_REASON,
                      "blocked_by": blocked_by}
            verdict = "SPLNĚNO" if payload["kind"] == "web_interaction" else "NEOVĚŘENO"
            return queue.finish(job["id"], job["token"], result, verdict=verdict)
        if predecessor := payload.get("consent_predecessor"):
            prior = queue.get_job(predecessor)
            if not prior or prior["verdict"] != "SPLNĚNO":
                return queue.finish(job["id"], job["token"], {
                    "status": "blocked_by_prerequisite", "retry_class": "none",
                }, verdict="NEOVĚŘENO")
    manifest = read_snapshot(queue, payload["capture_id"]) if payload.get("capture_id") else None
    if manifest and payload.get("setup_ref") and manifest["scope"].get("setup_ref") != payload["setup_ref"]:
        raise ValueError("Scenario and capture refer to different setup versions")
    if payload.get("preflight_not_applicable"):
        return queue.finish(job["id"], job["token"], {
            "status": "not_applicable", "retry_class": "none", "setup_ref": payload["setup_ref"],
            "preflight": scenario_evidence(artifact_root, payload["setup_ref"], payload["scenario_id"], manifest),
        }, verdict="NEOVĚŘENO")
    if payload.get("scenario_id") in WEB_TEST_PREREQUISITES:
        scenario_id = payload["scenario_id"]
        if scenario_id in registration.FOLLOWUPS:
            prior = queue.get_job(payload["registration_predecessor"])
            reason = "registration_web_pass_required"
        elif scenario_id in MATCHED_JOURNEY_FOLLOWUPS:
            prior = queue.get_job(payload["submission_predecessor"])
            reason = "analytics_web_pass_required" if scenario_id == analytics.COLLECTOR else "commerce_web_pass_required"
        else:
            context = payload.get("journey_evidence", {}).get("context", {})
            prior = _web_prerequisite_result(queue, scenario_id, context.get("run_id"))
            reason = "promotion_web_pass_required" if scenario_id == promotions.SCENARIO else "stock_web_pass_required"
        if not prior or prior["state"] != "done" or prior["verdict"] != "SPLNĚNO":
            result = {"status": "blocked_by_prerequisite", "reason": reason, "retry_class": "none"}
            if prior:
                result["blocked_by"] = {"job_id": prior["id"], "verdict": prior["verdict"]}
            return queue.finish(job["id"], job["token"], result, verdict="NEOVĚŘENO")
    if payload.get("scenario_id") == registration.ACTIVATION:
        if prior := _failed_activation_prerequisite(queue, payload):
            return queue.finish(job["id"], job["token"], {
                "status": "blocked_by_prerequisite", "reason": "registration_activation_requires_both_proofs",
                "retry_class": "none", "blocked_by": prior,
            }, verdict="NEOVĚŘENO")
    if payload.get("scenario_id") in CHECKS:
        return handle_language_check(queue, job, payload, manifest, artifact_root, model)
    if payload["kind"] == "web_interaction":
        if interact is None:
            raise ValueError("No trusted interaction collector was configured")
        descriptor = payload["descriptor"]
        submit_registration = descriptor["action"] == registration.ACTIONS['SHOP-REG-03']
        if submit_registration and not registration.reserve_submission(queue, job):
            return False
        form_submission = None
        if descriptor["action"] == journeys.CONTACT_FORM_ACTION:
            _check_test_submission(descriptor.get("profile_context") or {})
            captured_site = (manifest or {}).get("scope", {}).get("site_id")
            site_id = descriptor.get("site_id") or captured_site
            if (descriptor.get("environment") != "test" or not isinstance(site_id, str) or not site_id.strip()
                    or captured_site and captured_site != site_id):
                raise ValueError("Isolated form submission requires the current project site and test scope")
            correlation = descriptor["profile_context"]["correlation_id"]
            reserved = queue.reserve_web_form_submission(job["id"], job["token"], site_id, correlation)
            if reserved is None:
                return False
            mode = "receipt_only" if reserved == "existing" else "reserved"
            form_submission = {"mode": mode, "correlation_id": correlation}
        request = {**descriptor, "receipt_only": True} if form_submission and form_submission["mode"] == "receipt_only" else descriptor
        web_form = form_submission is not None and descriptor.get("contact_form_web") is True
        observed = {} if web_form and request.get("receipt_only") is True else interact(request, manifest)
        if not isinstance(observed, dict):
            raise TypeError("The interaction collector must return named observations")
        if submit_registration and not queue.finish_task_item(
            job["id"], job["token"], "registration_submission", {"evidence_available": bool(observed)},
        ):
            return False
        result = {"descriptor": descriptor, "observations": observed,
                  "snapshot_ref": manifest["snapshot_ref"] if manifest else None}
        if form_submission:
            receipt = observed.get("C2", {})
            status = "outcome_unknown"
            if receipt.get("complete") is True:
                if web_form:
                    status = "post_confirmed" if receipt.get("actual") is True else "post_rejected"
                else:
                    status = "receipt_verified" if receipt.get("actual") is True else "receipt_mismatch"
            result["form_submission"] = {**form_submission, "status": status}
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
        form_receipt = None
        if payload["scenario_id"] == journeys.CONTACT_FORM_RECEIPT:
            observations, form_receipt = _contact_form_receipt_result(queue, payload, artifact_root)
        elif payload["scenario_id"] in pricing.SCENARIOS:
            observations = pricing.pricing_observations(
                artifact_root, payload["scenario_id"], payload["pricing"], payload["pricing_context"],
            )
        elif payload["scenario_id"] in registration.FOLLOWUPS:
            observations = registration.receipt_observations(
                payload["scenario_id"], payload["registration_receipt"], manifest["scope"], artifact_root,
            )
        elif payload["scenario_id"] == registration.ACTIVATION:
            account, mailbox = (
                json.loads(queue.get_job(job_id)["payload"])["registration_receipt"]
                for job_id in payload["activation_predecessors"]
            )
            observations = registration.activation_observations(
                payload["registration_activation"], account, mailbox, manifest["scope"], artifact_root,
                lambda: registration.reserve_submission(queue, job, registration.ACTIVATION_ATTEMPT),
            )
        elif journey := PROJECT_JOURNEYS.get(payload["scenario_id"]):
            evidence = (payload.get("journey_evidence") or payload.get("return_evidence")
                        or payload.get("checkout_evidence") or payload["ai_checkout"])
            if payload["scenario_id"] == consent.BACKEND and evidence.get("backend_scope"):
                observations = consent.backend_observations(
                    artifact_root, evidence["settings"], evidence["context"], evidence["backend_scope"],
                )
            else:
                observations = journey.observations(
                    artifact_root, payload["scenario_id"], evidence["settings"], evidence["context"],
                )
        elif observe and payload["scenario_id"] not in registration.SCENARIOS | {
            shop_search.SCENARIO, consent.PRECHECK, journeys.CONTACT_FORM_WEB,
        }:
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
        submission = form_receipt or payload.get("interaction", {}).get("form_submission")
        if submission:
            result["form_submission"] = submission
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
