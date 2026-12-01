"""Web scenario catalogue and deterministic criterion evaluation."""

from importlib.resources import files
import math

import yaml


def load_inventory():
    document = yaml.safe_load(files(__package__).joinpath("scenarios.yaml").read_text(encoding="utf-8"))
    return document["scenarios"]


def load_catalog():
    """Return scenarios supported by the criterion evaluator."""
    return {identity: entry for identity, entry in load_inventory().items() if "criteria" in entry}


def evaluate(scenario_id, definition, applicable, observations, *, reviewed=None):
    if not applicable or not set(applicable) <= definition["criteria"].keys():
        raise ValueError("Invalid applicable criterion set")
    omitted = definition["criteria"].keys() - applicable.keys()
    if not omitted <= definition.get("conditional", {}).keys():
        raise ValueError("Mandatory criteria omitted")
    reviewed = reviewed or {}
    results, review = [], []
    for criterion in definition["criteria"]:
        if criterion not in applicable:
            continue
        assertion = applicable[criterion]
        row = observations.get(criterion, {})
        evidence = row.get("evidence", [])
        actual, expected = row.get("actual"), assertion["expected"]
        operator = assertion["operator"]
        if operator not in {"eq", "min", "max", "content"}:
            raise ValueError("Unsupported criterion operator")
        if operator in {"min", "max"} and (type(expected) not in {float, int} or not math.isfinite(expected)):
            raise ValueError("Invalid numeric threshold")
        if operator == "content" and criterion not in definition.get("content_review", ()):
            raise ValueError("Content review is not permitted for this criterion")
        complete = (row.get("complete") is True and isinstance(evidence, list) and evidence
                    and all(isinstance(ref, str) and ref.strip() for ref in evidence))
        reason, verdict = "Chybí rozhodný důkaz", "NEOVĚŘENO"
        if complete:
            if operator == "content":
                decision = reviewed.get(criterion, {})
                if (decision.get("scenario_id") == scenario_id and decision.get("criterion_id") == criterion
                        and decision.get("evidence") == evidence
                        and decision.get("verdict") in {"SPLNĚNO", "NESPLNĚNO"}):
                    verdict, reason = decision["verdict"], "Doložené obsahové ověření"
                else:
                    review.append({"scenario_id": scenario_id, "criterion_id": criterion,
                                   "expected": expected, "evidence": evidence})
                    reason = "Vyžaduje obsahové ověření"
            elif operator == "eq" and "actual" in row:
                verdict, reason = outcome(type(actual) is type(expected) and actual == expected)
            elif operator in {"min", "max"} and type(actual) in {int, float} and math.isfinite(actual):
                verdict, reason = outcome(actual >= expected if operator == "min" else actual <= expected)
        results.append({"scenario_id": scenario_id, "criterion_id": criterion, "expected": expected,
                        "actual": actual, "evidence": evidence, "verdict": verdict, "reason": reason})
    verdicts = {row["verdict"] for row in results}
    verdict = next(value for value in ("NESPLNĚNO", "NEOVĚŘENO", "SPLNĚNO") if value in verdicts)
    return {"scenario_id": scenario_id, "criteria": results, "verdict": verdict,
            "content_review": review if verdict == "NEOVĚŘENO" else []}


def outcome(ok):
    return (("SPLNĚNO", "Důkaz splňuje očekávání") if ok else
            ("NESPLNĚNO", "Důkaz odporuje očekávání"))
