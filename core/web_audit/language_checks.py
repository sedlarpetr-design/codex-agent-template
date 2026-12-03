"""Independent language checks over the same pinned snapshot."""

from collections import Counter
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import islice
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urljoin

from .capture import read_blob
from .translations import _review_field


PRIORITIES = dict(zip("ABCDEF", (10, 30, 30, 15, 25, 20)))
CHECKS = {f"UX-LANG-02{suffix}": priority for suffix, priority in PRIORITIES.items()}
PASS, FAIL, UNKNOWN = "SPLNĚNO", "NESPLNĚNO", "NEOVĚŘENO"


def validate_settings(selected):
    split = CHECKS.keys() & selected.keys()
    if not split:
        return
    if "UX-LANG-02" in selected or "UX-LANG-02A" not in split:
        raise ValueError("Select 02A alongside the split checks, without legacy UX-LANG-02")
    pairing = selected["UX-LANG-02A"].get("language")
    pairs = pairing.get("pairs") if isinstance(pairing, dict) else None
    if not isinstance(pairs, list) or (not pairs and pairing.get("mapping_unavailable") is not True):
        raise ValueError("02A requires a matrix of URL pairs")
    keys = set()
    for pair in pairs:
        if not isinstance(pair, dict) or any(
            not isinstance(pair.get(field), str) or not pair[field].strip()
            for field in ("url", "source_language", "target_language")
        ):
            raise ValueError("Each pair requires a source URL and language tags")
        target = pair.get("target_url")
        if not (isinstance(target, str) and target.strip()) and not (
            target is None and pair.get("mapping_issue") in {
                "missing_target", "ambiguous_target", "target_outside_scope",
            }
        ):
            raise ValueError("Each pair requires a target URL or an observed mapping issue")
        for field in ("source_required_locale", "target_required_locale", "target_hreflang"):
            if field in pair and (not isinstance(pair[field], str) or not pair[field].strip()):
                raise ValueError(f"{field} requires a nonempty language tag")
        key = (pair["url"], pair["target_url"], pair["source_language"], pair["target_language"],
               pair.get("target_hreflang"))
        if key in keys or pair["url"] == pair["target_url"] or pair["source_language"].lower() == pair["target_language"].lower():
            raise ValueError("Duplicate or invalid language pair")
        keys.add(key)
    for identity in split:
        settings = selected[identity].get("language", {})
        if not isinstance(settings, dict):
            raise ValueError("language settings must be a mapping")
        fields = settings.get("fields", {})
        if not isinstance(fields, dict) or any(
            not isinstance(spec, dict) or not isinstance(spec.get("selector"), str) or not spec["selector"].strip()
            for spec in fields.values()
        ):
            raise ValueError("Language fields require selectors")
        batch = settings.get("batch_size", 16)
        rate = settings.get("requests_per_hour", 470)
        if type(batch) is not int or batch < 1 or type(rate) is not int or rate < 1:
            raise ValueError("Language batch size and request rate must be positive integers")
        from soupsieve import compile as compile_selector

        for spec in fields.values():
            compile_selector(spec["selector"])
            if "target_selector" in spec:
                compile_selector(spec["target_selector"])
            if spec.get("normalize", "exact") not in {"exact", "casefold", "decimal"}:
                raise ValueError("Unsupported language value normalization")
        if type(settings.get("dry_run", False)) is not bool:
            raise ValueError("dry_run must be a boolean")
        if "requires_data" in settings and (identity != "UX-LANG-02E" or "UX-LANG-02D" not in split
                                          or type(settings["requires_data"]) is not bool):
            raise ValueError("02E data dependency requires 02D")


def _result(verdict, reason, *, observed=None, state="done"):
    return {"verdict": verdict, "reason": reason, "observed": observed, "state": state}


def _document(root, index, url, kind):
    from bs4 import BeautifulSoup
    from bs4.exceptions import ParserRejectedMarkup

    ref = index.get((url, kind))
    if not ref:
        return None, None
    try:
        raw = read_blob(root, ref)
        document = json.loads(raw) if kind == "http" else BeautifulSoup(raw, "html.parser")
        return document, f"artifact://sha256/{ref}"
    except (OSError, ValueError, ParserRejectedMarkup):
        return None, None


def _pair(root, index, pair):
    first, first_ref = _document(root, index, pair["url"], "html")
    if pair.get("mapping_issue") and pair["target_url"] is None:
        if first_ref is None:
            return _result(UNKNOWN, "Chybí HTML zdrojové jazykové verze"), []
        return _result(FAIL, pair["mapping_issue"], observed=pair.get("observed_targets", [])), [first_ref]
    second, second_ref = _document(root, index, pair["target_url"], "html")
    http, http_ref = _document(root, index, pair["target_url"], "http")
    refs = [ref for ref in (first_ref, second_ref, http_ref) if ref]
    if isinstance(http, dict) and http.get("status") in {404, 410}:
        return _result(FAIL, "Povinná cílová URL neexistuje"), refs
    if (not isinstance(http, dict) or type(http.get("status")) is not int
            or not 200 <= http["status"] < 300 or first is None or second is None):
        return _result(UNKNOWN, "Chybí úspěšná odpověď nebo průkazné HTML"), refs
    if http.get("final_url", pair["target_url"]) != pair["target_url"]:
        return _result(FAIL, "Cílová URL přesměrovává jinam", observed=http["final_url"]), refs
    for page, side in ((first, "source"), (second, "target")):
        expected = pair[f"{side}_language"].strip().casefold()
        actual = page.html.get("lang", "").strip().casefold() if page.html else ""
        if actual.split("-", 1)[0] != expected.split("-", 1)[0]:
            return _result(FAIL, "Deklarovaný jazyk neodpovídá profilu", observed=actual), refs
        required = pair.get(f"{side}_required_locale")
        if required and actual != required.strip().casefold():
            return _result(FAIL, "Deklarovaná varianta neodpovídá profilu", observed=actual), refs
    tag = pair.get("target_hreflang", pair["target_language"]).strip().casefold()
    alternate = [(link["hreflang"].strip().casefold(), urljoin(pair["url"], link["href"]).split("#", 1)[0])
                 for link in first.select('link[rel~="alternate"][hreflang][href]')]
    targets = {url for language, url in alternate if language == tag}
    if not targets and "target_hreflang" not in pair and "-" not in tag:
        targets = {url for language, url in alternate if language.split("-", 1)[0] == tag}
    if targets != {pair["target_url"]} and (targets or not pair.get("allow_missing_hreflang", False)):
        return _result(FAIL, "Hreflang neodpovídá cílové URL", observed=sorted(targets)), refs
    if pair.get("verify_reciprocal"):
        source_tag = pair["source_language"].strip().casefold().split("-", 1)[0]
        backlink_urls = {
            urljoin(pair["target_url"], link["href"]).split("#", 1)[0]
            for link in second.select('link[rel~="alternate"][hreflang][href]')
            if link["hreflang"].strip().casefold().split("-", 1)[0] == source_tag
        }
        if backlink_urls and pair["url"] not in backlink_urls:
            return _result(FAIL, "Zpětná jazyková vazba vede na jinou stránku", observed=sorted(backlink_urls)), refs
    return _result(PASS, "Jazykový pár odpovídá profilu"), refs


def _values(page, selector, attribute=None, *, omit_headings=False):
    nodes = page.select(selector)
    if not attribute:
        if omit_headings:
            for node in nodes:
                for heading in node.select("h1,h2,h3,h4,h5,h6,nav,header,footer,script,style"):
                    heading.decompose()
        return [" ".join(node.get_text(" ", strip=True).split()) for node in nodes]
    return [" ".join(node.get(attribute, "").split()) for node in nodes]


def _normalized(values, spec, side):
    mode = spec.get("normalize", "exact")
    if mode == "casefold":
        return [value.casefold() for value in values]
    if mode == "decimal":
        separators = spec.get(side + "_separators", {})
        group, point = separators.get("group", ""), separators.get("decimal", ".")
        numbers = []
        for value in values:
            if group:
                value = value.replace(group, "")
            number = Decimal(value.replace(point, "."))
            if not number.is_finite():
                raise InvalidOperation
            numbers.append(format(number.normalize(), "f"))
        return numbers
    return values


def _plan(identity, settings, first, second):
    suffix = identity[-1]
    fields = settings.get("fields")
    if fields is None:
        fields = {
            "B": {"title": {"selector": "title"}, "description": {
                "selector": 'meta[name="description" i]', "attribute": "content",
            }},
            "C": {f"h{level}": {"selector": f"main h{level}", "required": level == 1}
                  for level in range(1, 7)},
        }.get(suffix, {})
    if not fields:
        return _result(UNKNOWN, "Projekt neurčil pole pro tento pár"), []
    semantic = []
    observed = {}
    for key, spec in fields.items():
        selector = spec["selector"]
        other_selector = spec.get("target_selector", selector)
        a = _values(first, selector, spec.get("attribute"), omit_headings=suffix in "EF")
        b = _values(second, other_selector, spec.get("attribute"), omit_headings=suffix in "EF")
        if not any(a) or not any(b):
            if spec.get("required", True) or (suffix == "C" and any(a) != any(b)):
                return _result(FAIL, f"Chybí odpovídající pole {key}"), []
            continue
        try:
            observed[key] = {"source": _normalized(a, spec, "source"),
                             "target": _normalized(b, spec, "target")}
        except (InvalidOperation, ValueError, TypeError):
            return _result(UNKNOWN, f"Nelze normalizovat pole {key}"), []
        if "expected" in spec:
            if observed[key] != spec["expected"]:
                return _result(FAIL, f"Pole {key} neodpovídá očekávání", observed=observed), []
        elif suffix == "D" or spec.get("same_value"):
            if observed[key]["source"] != observed[key]["target"]:
                return _result(FAIL, f"Neshoda měřitelných hodnot v poli {key}", observed=observed), []
        if spec.get("review", suffix in "EF") or (spec.get("flag_identical") and a == b):
            semantic.append((key, "\n".join(a), "\n".join(b)))
    if not observed:
        return _result(UNKNOWN, "Není žádné doložené použitelné pole"), []
    if semantic:
        return None, semantic
    return _result(PASS, "Programová kritéria jsou splněna", observed=observed), []


def _items(queue, payload, manifest, root):
    identity = payload["scenario_id"]
    settings = payload["language"]
    index = {(entry["url"], entry["kind"]): entry["sha256"] for entry in manifest["artifacts"]
             if entry["profile"] == "default"}
    if identity.endswith("A"):
        for i, pair in enumerate(settings["pairs"]):
            result, evidence = _pair(root, index, pair)
            yield str(i).zfill(9), {**pair, "evidence": evidence, "initial_result": result}
        return
    data_id = payload.get("data_job")
    data = iter(queue.task_items(data_id)) if data_id else iter(())
    data_item = next(data, None)
    for key, pair, outcome in queue.task_items(payload["pairing_job"]):
        row = {key: pair[key] for key in ("url", "target_url", "source_language", "target_language", "evidence")}
        while data_item is not None and data_item[0] < key:
            data_item = next(data, None)
        if not outcome or outcome["verdict"] != PASS:
            result = _result(UNKNOWN, "Pár není dostupný podle 02A", state="skipped")
            row["depends_on"] = {"job_id": payload["pairing_job"], "item_id": key}
        elif data_id and (data_item is None or data_item[0] != key or not data_item[2]
                          or data_item[2]["verdict"] == UNKNOWN):
            result = _result(UNKNOWN, "Chybí požadovaný podklad 02D", state="skipped")
            row["depends_on"] = {"job_id": data_id, "item_id": key}
        else:
            first, a = _document(root, index, pair["url"], "html")
            second, b = _document(root, index, pair["target_url"], "html")
            row["evidence"] = [ref for ref in (a, b) if ref]
            if first is None or second is None:
                result = _result(UNKNOWN, "Chybí čitelný HTML důkaz")
            else:
                result, semantic = _plan(identity, settings, first, second)
                if semantic:
                    row["blocks"] = semantic
        yield key, {**row, "initial_result": result}


def _report(queue, job_id, identity, manifest, root, metrics):
    counts = Counter()
    programmatic = Counter()

    def lines():
        for key, payload, result in queue.task_items(job_id):
            row = {k: v for k, v in payload.items() if k not in {"blocks", "initial_result"}}
            counts[result["verdict"] if result else "pending"] += 1
            initial = payload["initial_result"]
            cpu_verdict = initial["verdict"] if initial else PASS
            programmatic[cpu_verdict] += 1
            yield json.dumps({"item_id": key, "scenario_id": identity, "snapshot_ref": manifest["snapshot_ref"],
                              **row, "programmatic_verdict": cpu_verdict,
                              **(result or {"state": "pending", "verdict": None})},
                             ensure_ascii=False) + "\n"

    folder = Path(root) / "artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    checksum = sha256()
    with NamedTemporaryFile(dir=folder, delete=False) as handle:
        temp = Path(handle.name)
        try:
            for line in lines():
                data = line.encode()
                checksum.update(data)
                handle.write(data)
            handle.close()
            temp.replace(folder / checksum.hexdigest())
        finally:
            temp.unlink(missing_ok=True)
    report = {"scenario_id": identity, "snapshot_ref": manifest["snapshot_ref"], "counts": dict(counts), "programmatic_counts": dict(programmatic),
              "items": queue.task_item_progress(job_id), "report_ref": f"artifact://sha256/{checksum.hexdigest()}", "retry_class": "none",
              **metrics}
    if manifest["scope"].get("setup_ref"):
        report["setup_ref"] = manifest["scope"]["setup_ref"]
    if not counts:
        report["reason"] = "Chybí použitelná jazyková mapa"
    report["verdict"] = FAIL if counts[FAIL] else UNKNOWN if counts[UNKNOWN] or counts["pending"] or not counts[PASS] else PASS
    return report


def handle_language_check(queue, job, payload, manifest, root, model):
    job_id, token = job["id"], job["token"]
    identity, settings = payload["scenario_id"], payload["language"]
    if job["phase"] == "verify_cpu":
        start = monotonic()
        predecessor = payload.get("pairing_job")
        if predecessor:
            upstream = queue.get_job(predecessor)
            artifact = json.loads(upstream["artifact"]) if upstream and upstream.get("artifact") else {}
            if artifact.get("snapshot_ref") != manifest["snapshot_ref"] or not artifact.get("report_ref"):
                return queue.advance_after_verify_cpu(job_id, token, "not_needed", {
                    "scenario_id": identity, "snapshot_ref": manifest["snapshot_ref"],
                    "verdict": UNKNOWN, "reason": "Chybí výstup párování 02A", "retry_class": "none",
                })
        items = iter(_items(queue, payload, manifest, root))
        while batch := list(islice(items, 32)):
            if not queue.seed_task_items(job_id, token, batch):
                return False
        for key, row, _ in queue.task_items(job_id, pending_only=True):
            if row["initial_result"] is not None and not queue.finish_task_item(job_id, token, key, row["initial_result"]):
                return False
        planned = queue.task_item_progress(job_id)["pending"]
        metrics = {"planned_model_calls": planned, "cpu_seconds": round(monotonic() - start, 3),
                   "estimated_model_seconds": round(3600 * planned / settings.get("requests_per_hour", 470)),
                   "dry_run": settings.get("dry_run", False)}
        report = _report(queue, job_id, identity, manifest, root, metrics)
        ready = planned and model is not None and not metrics["dry_run"]
        return queue.advance_after_verify_cpu(job_id, token, "ready" if ready else "not_needed", report)

    metrics = {k: payload["verify_cpu"][k] for k in ("planned_model_calls", "cpu_seconds", "estimated_model_seconds", "dry_run")}
    for key, row, _ in islice(queue.task_items(job_id, pending_only=True), settings.get("batch_size", 16)):
        blocks = row["blocks"]
        comparison = {**row, "source": json.dumps({k: a for k, a, _ in blocks}, ensure_ascii=False),
                      "target": json.dumps({k: b for k, _, b in blocks}, ensure_ascii=False)}
        decision = _review_field(comparison, payload["applicable"]["C1"]["expected"], model) if model else None
        if decision is None:
            report = _report(queue, job_id, identity, manifest, root, metrics)
            return queue.finish_verification(job_id, token, {**report, "retry_class": "technical"}, report["verdict"])
        verdict = {"PASS": PASS, "FAIL": FAIL, "UNKNOWN": UNKNOWN}[decision["status"]]
        if not queue.finish_task_item(job_id, token, key, _result(verdict, decision["reason"])):
            return False
    if queue.task_item_progress(job_id)["pending"]:
        return queue.yield_task_items(job_id, token)
    report = _report(queue, job_id, identity, manifest, root, metrics)
    return queue.finish_verification(job_id, token, {**report, "retry_class": "none"}, report["verdict"])
