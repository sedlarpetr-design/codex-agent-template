"""Local Web Tester page for confirming project languages and currencies."""

import argparse
from base64 import b64decode
from binascii import Error as Base64Error
import hmac
from html import escape
from importlib.resources import files
import os
from pathlib import Path
import re
from secrets import token_bytes
import sqlite3
from string import Template
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.simple_server import make_server

from core.coordinator import Coordinator

from .variants import (ConfirmationChanged, confirmation_conflicts, read_confirmation_file,
                       read_variant_run, recent_runs, save_confirmation)


LABELS = {"languages": "Jazyky", "currencies": "Měny"}
STATES = {"single": "Jedna varianta", "multiple": "Více variant", "unknown": "Průzkum nerozhodl"}
LIMIT = 4096
ASSETS = files(__package__)


def _codes(values):
    return escape(", ".join(values)) if values else "—"


def _option(value, text, selected):
    return f'<option value="{escape(str(value))}"{" selected" if value == selected else ""}>{escape(text)}</option>'


def _evidence_link(url):
    try:
        target = urlsplit(url)
        if target.scheme in {"http", "https"} and target.hostname and target.username is None and target.password is None:
            return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(url)}</a>'
    except ValueError:
        pass
    return escape(url)


def _evidence(variant):
    evidence = list(variant.get("evidence", {}).items())
    rows = [f'<li>{_evidence_link(url)} <span class="code">{_codes(codes)}</span></li>'
            for url, codes in evidence[:16]]
    for probe in variant.get("locale_probes", []):
        destination = probe.get("final_url") or probe["entry_url"]
        rows.append(f'<li>{escape(probe["locale"])} → {_evidence_link(destination)} '
                    f'<span class="code">{_codes(probe["languages"])}</span></li>')
    more = f'<p>Zobrazeno 16 z {len(evidence)} stránek. Úplný záznam je v artefaktu průzkumu.</p>' if len(evidence) > 16 else ""
    return f'<details><summary>Důkazy průzkumu</summary><ul>{"".join(rows)}</ul>{more}</details>' if rows else ""


def _variant_card(kind, source, values, conflicts, target, run, revision, token, proposed):
    variant = source["site_variants"][kind]
    current = values.get(kind, [])
    observed = variant["observed"]
    configured = variant["configured"]
    raw_state = variant.get("detected_state", variant["state"])
    question = next((item for item in source["configuration_questions"] if item["field"].endswith("." + kind)), None)
    if kind in conflicts:
        note = '<p class="notice warning">Potvrzené hodnoty jsou v rozporu s podklady tohoto běhu.</p>'
    elif question and not current:
        required = " Povinné před spuštěním testů." if question["reason"] == "confirmation_required" else ""
        note = f'<p class="notice">{escape(question["prompt"])}{required}</p>'
    else:
        note = ""
    form = '<p class="notice">V tomto běhu jsou měnové scénáře vypnuté.</p>'
    if kind != "currencies" or source["configured_features"].get("commerce") is not False:
        fallback = ", ".join(current or sorted(set(observed + configured)))
        value = proposed[1] if proposed and proposed[0] == kind else fallback
        form = f"""
        <form method="post" class="confirm">
          <input type="hidden" name="target" value="{target}">
          <input type="hidden" name="run" value="{escape(run)}">
          <input type="hidden" name="dimension" value="{kind}">
          <input type="hidden" name="revision" value="{revision}">
          <input type="hidden" name="token" value="{token}">
          <label for="{kind}">Úplný seznam pro příští běh</label>
          <div class="field-row">
            <input id="{kind}" name="codes" required maxlength="1024" value="{escape(value)}"
              spellcheck="false" autocomplete="off" placeholder="{'cs, sk' if kind == 'languages' else 'CZK, EUR'}">
            <button type="submit">Potvrdit {LABELS[kind].lower()}</button>
          </div>
        </form>
        """
    return f"""
    <article class="card">
      <header class="card-header"><h2>{LABELS[kind]}</h2><span>{escape(STATES.get(raw_state, raw_state))}</span></header>
      <dl><div><dt>Nalezeno</dt><dd>{_codes(observed)}</dd></div>
          <div><dt>Očekáváno v profilu</dt><dd>{_codes(configured)}</dd></div>
          <div><dt>Ručně potvrzeno</dt><dd>{_codes(current)}</dd></div></dl>
      {note}{_evidence(variant)}{form}
    </article>
    """


def _history(rows, target):
    if not rows:
        return '<p class="empty">Pro tento projekt a prostředí zatím nejsou uložená potvrzení.</p>'
    body = []
    for row in rows:
        run = escape(urlencode({"target": target, "run": row["run_id"]}))
        moment = escape(row["confirmed_at"].removesuffix("+00:00").replace("T", " "))
        body.append(f"""<tr><th scope="row">{LABELS[row["dimension"]]}</th>
          <td class="code">{_codes(row["previous_codes"])}</td><td class="code">{_codes(row["codes"])}</td>
          <td>{escape(row["operator"])}</td><td>{moment}</td>
          <td><a href="?{run}">{escape(row["run_id"])}</a></td></tr>""")
    return ('<div class="table-wrap"><table><thead><tr><th>Volba</th><th>Před změnou</th><th>Potvrzeno</th>'
            '<th>Kdo</th><th>Kdy (UTC)</th><th>Zdrojový běh</th></tr></thead><tbody>'
            + "".join(body) + "</tbody></table></div>")


def make_app(database, artifact_root, scopes, operator, password, *, archive=None):
    """Create a WSGI app with one explicitly scoped operator."""
    settings = tuple(scopes)
    if (not settings or any(len(scope) != 3 or not all(isinstance(value, str) and value.strip() for value in scope[:2])
                            for scope in settings)
            or not operator or ":" in operator or not password):
        raise ValueError("An operator, password and permitted project/environment are required")
    allowed = tuple((site, environment, Path(path).resolve()) for site, environment, path in settings)
    if len({(site, environment) for site, environment, _ in allowed}) != len(allowed) or len(
        {path for _, _, path in allowed}
    ) != len(allowed):
        raise ValueError("Use one distinct variant file for each project and environment")
    secret = token_bytes(32)
    credentials = f"{operator}:{password}".encode()
    template = Template(ASSETS.joinpath("variant_admin.html").read_text(encoding="utf-8"))
    stylesheet = ASSETS.joinpath("variant_admin.css").read_bytes()

    def authenticated(header):
        scheme, _, value = header.partition(" ")
        try:
            return scheme.lower() == "basic" and hmac.compare_digest(b64decode(value, validate=True), credentials)
        except (Base64Error, ValueError):
            return False

    def csrf(target, run, revision):
        return hmac.digest(secret, urlencode([("target", target), ("run", run), ("revision", revision)]).encode(),
                           "sha256").hex()

    def render(target, runs, source, saved="", error="", proposed=None):
        site_id, environment, path = allowed[target]
        options = "".join(_option(index, f"{site} / {env}", target) for index, (site, env, _) in enumerate(allowed))
        run = source["run_id"] if source else ""
        run_options = "".join(_option(candidate, candidate, run) for candidate in runs)
        data, revision = read_confirmation_file(path, site_id, environment)
        values = data["preflight"]["confirmed_variants"]
        history = _history(list(reversed(data["history"][-20:])), target)
        notice = (f'<p class="notice success" role="status">{LABELS[saved]} byly potvrzeny pro příští běh.</p>'
                  if saved in LABELS and not error else "")
        if error:
            notice = f'<p class="notice warning" role="alert">{escape(error)}</p>'
        if source:
            effective = {**source["profile_confirmed"], **values}
            conflicts = confirmation_conflicts(source, effective)
            panels = "".join(_variant_card(kind, source, effective, conflicts, target, run, revision,
                                            csrf(target, run, revision), proposed) for kind in LABELS)
            source_summary = (f'<div class="source"><span>Zdrojový běh</span><strong>{escape(run)}</strong>'
                              f'<details><summary>Otisk artefaktu průzkumu</summary>'
                              f'<code>{escape(source["evidence_ref"])}</code></details></div>')
        else:
            panels = '<p class="empty card">Pro zvolený projekt a prostředí zatím není dostupný dokončený průzkum.</p>'
            source_summary = ""
        return template.substitute(operator=escape(operator), options=options, target=target,
                                   run_options=run_options, source=source_summary,
                                   panels=panels, history=history, notice=notice).encode()

    def app(environ, start_response):
        def respond(status, body=b"", content_type="text/html; charset=utf-8", headers=()):
            start_response(status, [("Content-Type", content_type), ("Content-Length", str(len(body))),
                                    ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                                    ("Referrer-Policy", "no-referrer"),
                                    ("Content-Security-Policy", "default-src 'none'; style-src 'self'; "
                                     "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"), *headers])
            return [body]

        if not authenticated(environ.get("HTTP_AUTHORIZATION", "")):
            return respond("401 Unauthorized", "Přihlaste se do Web Testeru.".encode(),
                           headers=[("WWW-Authenticate", 'Basic realm="Web Tester", charset="UTF-8"')])
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if path == "/style.css" and method == "GET":
            return respond("200 OK", stylesheet, "text/css; charset=utf-8")
        if path != "/":
            return respond("404 Not Found", "Stránka nebyla nalezena.".encode())
        if method not in {"GET", "POST"}:
            return respond("405 Method Not Allowed", headers=[("Allow", "GET, POST")])
        try:
            if method == "POST":
                size = int(environ.get("CONTENT_LENGTH") or "0")
                if not 0 < size <= LIMIT or environ.get("CONTENT_TYPE", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
                    raise ValueError
                raw = environ["wsgi.input"].read(size).decode("utf-8")
            else:
                raw = environ.get("QUERY_STRING", "")
            if len(raw) > LIMIT:
                raise ValueError
            parameters = parse_qs(raw, keep_blank_values=True, max_num_fields=8, errors="strict")
            if any(len(values) != 1 for values in parameters.values()):
                raise ValueError
            fields = {key: values[0] for key, values in parameters.items()}
            target = int(fields.get("target", "0"))
        except (ValueError, UnicodeError):
            return respond("400 Bad Request", "Neplatné údaje formuláře.".encode())
        if not 0 <= target < len(allowed):
            return respond("403 Forbidden", "K tomuto projektu a prostředí nemáte přístup.".encode())
        site, environment, config_path = allowed[target]
        try:
            with Coordinator(str(database)) as queue:
                runs = recent_runs(queue, archive, site, environment)
                run = fields.get("run") or (runs[0] if method == "GET" and runs else "")
                source = read_variant_run(queue, artifact_root, archive, site, environment, run) if run else None
                if run and not source:
                    return respond("404 Not Found", render(target, runs, None,
                                                           error="Zvolený běh není dostupný pro tento projekt a prostředí."))
                if method == "GET":
                    options = list(dict.fromkeys([run, *runs])) if run and run not in runs else runs
                    return respond("200 OK", render(target, options, source, saved=fields.get("saved", "")))
                kind, raw_codes = fields.get("dimension"), fields.get("codes", "")
                revision = fields.get("revision", "")
                if (source is None or kind not in LABELS or not re.fullmatch(r"0|[0-9a-f]{64}", revision)
                        or not hmac.compare_digest(csrf(target, run, revision).encode(), fields.get("token", "").encode())):
                    return respond("403 Forbidden", "Formulář vypršel nebo neodpovídá zvolenému běhu.".encode())
                values = raw_codes.replace(",", " ").split()
                codes = [value.upper() if kind == "currencies" else value.lower() for value in values]
                try:
                    if len(raw_codes) > 1024:
                        raise ValueError("Seznam je příliš dlouhý.")
                    save_confirmation(queue, config_path, source, kind, codes, operator, revision)
                except ValueError as error:
                    status = "409 Conflict" if isinstance(error, ConfirmationChanged) else "422 Unprocessable Entity"
                    message = str(error)
                    if message.startswith("confirmed_variants."):
                        message = ("Zadejte alespoň jeden platný jazykový kód, například cs nebo en-GB."
                                   if kind == "languages" else "Zadejte alespoň jeden třípísmenný kód měny, například CZK.")
                    return respond(status, render(target, runs, source, error=message, proposed=(kind, raw_codes)))
                location = "/?" + urlencode({"target": target, "run": run, "saved": kind})
                return respond("303 See Other", headers=[("Location", location)])
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            return respond("503 Service Unavailable", "Data Web Testeru se nepodařilo načíst.".encode())
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--scope", nargs=3, metavar=("PROJECT", "ENVIRONMENT", "VARIANT_FILE"), action="append", required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not args.database.is_file() or not args.artifacts.is_dir() or (args.archive and not args.archive.is_file()):
        parser.error("Use an existing queue, artifact directory and optional archive.")
    try:
        app = make_app(args.database, args.artifacts, args.scope, args.operator,
                       os.environ.get("CODEX_WEB_VARIANTS_PASSWORD"), archive=args.archive)
    except ValueError as error:
        parser.error(str(error))
    with make_server("127.0.0.1", args.port, app) as server:
        print(f"Web Tester http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
