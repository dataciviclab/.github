#!/usr/bin/env python3
"""Drift-check cross-repo per DataCivicLab.

Verifica che i repo dell'org usino i componenti condivisi del repository
`.github` e non reintroducano copie inline o versioni disallineate.

Risultati per severità:
  ERROR — bloccano il job (exit 1): roba che va migrata al componente condiviso.
  WARN  — disallineamenti minori, non bloccano (exit 0).

Casi verificati per ogni repo in scope:
  A. i workflow con `setup-python` inline dovrebbero usare l'action org
     `dataciviclab/.github/actions/python-setup`.
  B. le versioni di `actions/checkout`, `actions/setup-python` e
     `actions/upload-artifact` devono appartenere all'allowlist canonica.
  C. i workflow che eseguono pytest inline dovrebbero usare la composite
     action `dataciviclab/.github/actions/python-ci`.
  D. i repo pipeline usano `gcs-auth` per l'auth GCS (non gcloud inline).
  E. i repo pipeline usano `registry-update-pr` (composite action, nello
     stesso job del run: il registry deriva le entry dai parquet locali).
  F. i repo pipeline usano `dataset-config-check-reusable` per il loop preflight.
  G. contratto pipeline: `detect-paths` copre i trigger PR (e viceversa).
  H. `workflow_dispatch.inputs.datasets` è inoltrato al reusable; nessun
     input di dispatch morto (es. `years` senza `inputs.years`).
  I. `detect-paths` ha un batch risolvibile (command, target o `batch.txt`).
  J. `make run-batch` ha un generatore locale (`batch-all`) o non è usato.
  K. nessun loop inline di slug in `run-command` (l'input `datasets` sostituisce).

La lista dei repo viene letta da `dataciviclab.config.yml` (agent-context-builder),
che viene aggiornata automaticamente ogni giorno dal workflow discover-registries.
In CI fetcha il config da GitHub API; localmente usa il file se presente.

Uso (locale):
  python scripts/drift_check.py [--token $GITHUB_TOKEN] [--config path/to/config.yml]

In CI (workflow `templates.yml`) il report viene anche scritto in
`$GITHUB_STEP_SUMMARY`.

Dipendenze: stdlib + PyYAML (per il contratto pipeline; in CI è installato dal
workflow `templates.yml`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover — in CI è installato
    yaml = None

API = "https://api.github.com"
RAW_ACCEPT = "application/vnd.github.raw"

# Percorso default del config ACB (relativo a questo script).
_DEFAULT_CONFIG = Path(__file__).resolve().parent.parent.parent / (
    "infra/agent-context-builder/dataciviclab.config.yml"
)

# Repo da escludere dalla scope (anche se presenti nel config).
_EXCLUDE = {
    "dataciviclab",   # hub: notebook validation, non CI Python
    "data-advocacy",  # privato: il GITHUB_TOKEN della CI non può leggerlo
    ".github",        # repo del check stesso
}


def _load_repos_from_config(config_path: Path) -> list[str]:
    """Legge la lista repo da dataciviclab.config.yml (formato YAML semplice)."""
    text = config_path.read_text(encoding="utf-8")
    return _parse_repos_yaml(text)


def _load_repos_from_github(token: str | None) -> list[str]:
    """Fetch config da GitHub API (agent-context-builder/dataciviclab.config.yml)."""
    url = (
        f"{API}/repos/dataciviclab/agent-context-builder"
        "/contents/dataciviclab.config.yml?ref=main"
    )
    req = urllib.request.Request(
        url, headers={**api_headers(token), "Accept": RAW_ACCEPT}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", "replace")
    return _parse_repos_yaml(text)


def _parse_repos_yaml(text: str) -> list[str]:
    """Estrae la lista repo da un YAML semplice con chiave 'repos:'."""
    in_repos = False
    repos: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("repos:"):
            in_repos = True
            continue
        if in_repos:
            if stripped.startswith("- "):
                name = stripped[2:].strip()
                if name and not name.startswith("#"):
                    repos.append(name)
            elif stripped and not stripped.startswith("#"):
                break
    return repos

# Versioni canoniche delle action di piattaforma (target da standardizzare).
# I componenti condivisi in questo repo devono allinearsi qui (ADR-001 §5).
CANONICAL = {
    "actions/checkout": "v7",
    "actions/setup-python": "v7",
    "actions/upload-artifact": "v7",
}

ORG_ACTION_PYTHON_SETUP = "dataciviclab/.github/actions/python-setup"
ORG_ACTION_GCS_AUTH = "dataciviclab/.github/actions/gcs-auth"
ORG_ACTION_REGISTRY_PR = "dataciviclab/.github/actions/registry-update-pr"
REUSABLE_CONFIG_CHECK = "dataset-config-check-reusable"
REUSABLE_PIPELINE = "pipeline-reusable"

# Repo dove il contratto pipeline è blocking (nuovi repo / template): le
# violazioni G-K sono ERROR. Gli altri repo restano WARN finché la migrazione
# non è completa; DRIFT_STRICT=1 rende tutto blocking.
STRICT_PIPELINE_REPOS = {"project-template"}

USES_RE = re.compile(r"^\s*uses:\s*([^\s#@]+)@([^\s#]+)", re.M)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def api_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "dataciviclab-drift-check",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api(url: str, token: str | None) -> dict | list:
    req = urllib.request.Request(url, headers=api_headers(token))
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch_workflows(repo: str, ref: str, token: str | None) -> dict[str, str]:
    """Restituisce {filename: contenuto} dei workflow del repo."""
    workflows: dict[str, str] = {}
    url = f"{API}/repos/dataciviclab/{repo}/contents/.github/workflows?ref={ref}"
    try:
        entries = api(url, token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return workflows  # nessuna cartella workflow
        raise
    if not isinstance(entries, list):
        return workflows
    for entry in entries:
        if entry["type"] != "file" or not entry["name"].endswith((".yml", ".yaml")):
            continue
        raw_url = f"{API}/repos/dataciviclab/{repo}/contents/{entry['path']}?ref={ref}"
        req = urllib.request.Request(
            raw_url, headers={**api_headers(token), "Accept": RAW_ACCEPT}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            workflows[entry["name"]] = resp.read().decode("utf-8", "replace")
    return workflows


def default_branch(repo: str, token: str | None) -> str:
    data = api(f"{API}/repos/dataciviclab/{repo}", token)
    return str(data["default_branch"])


def fetch_file(repo: str, path: str, ref: str, token: str | None) -> str | None:
    """Contenuto di un file del repo via API (None se non esiste)."""
    url = f"{API}/repos/dataciviclab/{repo}/contents/{path}?ref={ref}"
    req = urllib.request.Request(
        url, headers={**api_headers(token), "Accept": RAW_ACCEPT}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def check_inline_setup_python(
    repo: str, workflows: dict[str, str], report: Report
) -> None:
    for name, text in workflows.items():
        if ORG_ACTION_PYTHON_SETUP in text:
            continue  # usa già l'action org
        if re.search(r"actions/setup-python@", text):
            report.warnings.append(
                f"{repo}: {name}: setup-python inline — usa {ORG_ACTION_PYTHON_SETUP}"
            )


def check_python_ci(repo: str, workflows: dict[str, str], report: Report) -> None:
    for name, text in workflows.items():
        if "dataciviclab/.github/actions/python-ci" in text:
            continue  # usa già la composite action
        # Solo workflow che sembrano un CI Python (lint + test insieme):
        # smoke/probe/preflight che eseguono pytest da soli sono fuori scope.
        has_lint = bool(re.search(r"ruff\s+check|ruff-action", text))
        has_test = bool(re.search(r"\bpytest\b", text))
        if has_lint and has_test:
            report.warnings.append(
                f"{repo}: {name}: lint/test inline — usa l'action org "
                f"dataciviclab/.github/actions/python-ci"
            )


def check_action_versions(
    repo: str, workflows: dict[str, str], report: Report
) -> None:
    for name, text in workflows.items():
        for m in USES_RE.finditer(text):
            action, version = m.group(1), m.group(2)
            canonical = CANONICAL.get(action)
            if canonical and version != canonical:
                report.warnings.append(
                    f"{repo}: {name}: {action}@{version} "
                    f"(canonico: {action}@{canonical})"
                )


def check_pipeline_components(
    repo: str, workflows: dict[str, str], report: Report
) -> None:
    """E/F/G: i repo pipeline usano i componenti condivisi (ADR-001)."""
    for name, text in workflows.items():
        if re.search(r"gcloud auth activate-service-account", text) and \
                ORG_ACTION_GCS_AUTH not in text:
            report.warnings.append(
                f"{repo}: {name}: auth GCS inline — usa "
                f"dataciviclab/.github/actions/gcs-auth"
            )
        if re.search(r"registry build", text) and ORG_ACTION_REGISTRY_PR not in text:
            report.warnings.append(
                f"{repo}: {name}: registry→draft PR inline — usa la composite "
                f"action dataciviclab/.github/actions/registry-update-pr"
            )
        if re.search(r"toolkit run preflight", text) and \
                REUSABLE_CONFIG_CHECK not in text:
            report.warnings.append(
                f"{repo}: {name}: loop preflight inline — usa il reusable "
                f"dataciviclab/.github/.github/workflows/{REUSABLE_CONFIG_CHECK}.yml"
            )


# ── Contratto pipeline (G-K) ─────────────────────────────────────────────


def _pipeline_on(data: dict) -> dict:
    on = data.get(True) or data.get("on") or {}
    return on if isinstance(on, dict) else {}


def _pull_request_paths(data: dict) -> list[str]:
    pr = _pipeline_on(data).get("pull_request")
    if isinstance(pr, dict) and isinstance(pr.get("paths"), list):
        return [str(p) for p in pr["paths"]]
    return []


def _dispatch_inputs(data: dict) -> list[str]:
    wd = _pipeline_on(data).get("workflow_dispatch")
    if isinstance(wd, dict) and isinstance(wd.get("inputs"), dict):
        return list(wd["inputs"])
    return []


def _reusable_jobs(data: dict) -> list[tuple[str, dict]]:
    jobs = data.get("jobs") or {}
    found: list[tuple[str, dict]] = []
    if not isinstance(jobs, dict):
        return found
    for name, job in jobs.items():
        if isinstance(job, dict) and REUSABLE_PIPELINE in str(job.get("uses") or ""):
            with_ = job.get("with") or {}
            found.append((str(name), with_ if isinstance(with_, dict) else {}))
    return found


def _norm_path(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    for suffix in ("/**", "/*"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return path.rstrip("/")


def _covers(prefix: str, path: str) -> bool:
    prefix, path = _norm_path(prefix), _norm_path(path)
    return path == prefix or path.startswith(prefix + "/")


def _add_pipeline(report: Report, repo: str, message: str) -> None:
    strict = repo in STRICT_PIPELINE_REPOS or os.environ.get("DRIFT_STRICT") == "1"
    (report.errors if strict else report.warnings).append(message)


def check_pipeline_contract(
    repo: str, workflows: dict[str, str], makefile: str | None, report: Report
) -> None:
    """G-K: trigger/detect coerenti, dispatch cablato, batch risolvibile."""
    if yaml is None:
        report.warnings.append(
            f"{repo}: PyYAML non installato — check contratto pipeline saltato"
        )
        return
    for name, text in workflows.items():
        if REUSABLE_PIPELINE not in text:
            continue
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            report.warnings.append(
                f"{repo}: {name}: YAML non parsabile per il check pipeline ({exc})"
            )
            continue
        if not isinstance(data, dict):
            continue
        for job_name, with_ in _reusable_jobs(data):
            label = f"{repo}: {name}: job '{job_name}'"
            detect = str(with_.get("detect-paths") or "").strip()
            run_cmd = str(with_.get("run-command") or "")
            run_batch = str(with_.get("run-batch-command") or "")
            datasets = str(with_.get("datasets") or "").strip()
            triggers = _pull_request_paths(data)
            prefixes = detect.split()

            # G. trigger PR ⊆ detect-paths (e viceversa)
            if detect and triggers:
                for trigger in triggers:
                    if not any(_covers(p, trigger) for p in prefixes):
                        _add_pipeline(
                            report, repo,
                            f"{label}: pull_request path '{trigger}' non coperto da "
                            f"detect-paths ('{detect}') — la pipeline parte ma non "
                            f"esegue nulla",
                        )
                for prefix in prefixes:
                    if not any(_covers(prefix, t) for t in triggers):
                        _add_pipeline(
                            report, repo,
                            f"{label}: detect-paths include '{prefix}' ma "
                            f"pull_request.paths non lo copre — una PR di solo "
                            f"'{prefix}' non sveglia la pipeline",
                        )

            # H. input di dispatch cablati, nessun input morto
            dispatch = _dispatch_inputs(data)
            if "datasets" in dispatch and not datasets:
                _add_pipeline(
                    report, repo,
                    f"{label}: workflow_dispatch input 'datasets' dichiarato ma non "
                    f"passato al reusable",
                )
            for key in dispatch:
                if key == "datasets":
                    continue
                used = re.search(
                    rf"(?:inputs|github\.event\.inputs)\.{re.escape(key)}\b", text
                )
                if not used:
                    _add_pipeline(
                        report, repo,
                        f"{label}: workflow_dispatch input '{key}' dichiarato ma mai "
                        f"usato (inputs.{key})",
                    )

            # I. detect ⇒ batch risolvibile
            has_target = bool(makefile and re.search(r"^run-batch:", makefile, re.M))
            if detect and not (run_batch or has_target or "batch.txt" in run_cmd):
                _add_pipeline(
                    report, repo,
                    f"{label}: detect-paths attivo ma nessun batch risolvibile "
                    f"(run-batch-command, target run-batch, o batch.txt in "
                    f"run-command) — su PR degrada a run completo",
                )

            # K. niente loop inline di slug
            if re.search(r"for\s+\w+\s+in\b[\s\S]*toolkit\s+run\s+--config", run_cmd):
                _add_pipeline(
                    report, repo,
                    f"{label}: run-command con loop inline di slug — usa l'input "
                    f"`datasets` del reusable (ADR-002)",
                )

    # J. entry point locale reale
    if makefile and re.search(r"^run-batch:", makefile, re.M):
        if not re.search(r"^(?:batch-all|batch|run-batch-all):", makefile, re.M):
            _add_pipeline(
                report, repo,
                f"{repo}: Makefile: target run-batch senza batch-all (o generatore "
                f"locale) — batch.txt esiste solo in CI, falso entry point locale",
            )


def render(report: Report) -> list[str]:
    lines = ["Drift-check: repo org vs componenti condivisi (.github)", ""]
    if not report.errors and not report.warnings:
        lines.append("✅ Nessun disallineamento.")
        return lines
    if report.errors:
        lines.append(f"❌ ERRORI ({len(report.errors)}) — bloccano il merge:")
        lines.extend(f"  - {e}" for e in report.errors)
        lines.append("")
    if report.warnings:
        lines.append(f"⚠️ WARNING ({len(report.warnings)}) — non bloccano:")
        lines.extend(f"  - {w}" for w in report.warnings)
        lines.append("")
    lines.append("Riferimento: ADR-001 (docs/adr/001-workflow-architecture.md).")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Drift-check cross-repo DataCivicLab")
    parser.add_argument("--token", default=None, help="GitHub token (or set GITHUB_TOKEN)")
    parser.add_argument(
        "--config", default=str(_DEFAULT_CONFIG),
        help="Path to dataciviclab.config.yml (default: agent-context-builder config)",
    )
    args = parser.parse_args()

    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("DRIFT_CHECK_TOKEN")
    if not token:
        print("⚠️  Nessun token: API non autenticata (rate limit basso). "
              "Passa GITHUB_TOKEN/DRIFT_CHECK_TOKEN per risultati affidabili.")

    # Fetch config: GitHub API di default, fallback a file locale se --config esplicito
    config_path = Path(args.config)
    explicit_config = "--config" in sys.argv
    if explicit_config and config_path.exists():
        repos = [r for r in _load_repos_from_config(config_path) if r not in _EXCLUDE]
        print(f"📋 {len(repos)} repo da {config_path.name} (locale)")
    elif token:
        try:
            repos = [r for r in _load_repos_from_github(token) if r not in _EXCLUDE]
            print(f"📋 {len(repos)} repo da agent-context-builder (GitHub API)")
        except urllib.error.HTTPError as exc:
            print(f"❌ Impossibile fetchare config da GitHub: {exc.code}")
            return 1
    elif config_path.exists():
        repos = [r for r in _load_repos_from_config(config_path) if r not in _EXCLUDE]
        print(f"📋 {len(repos)} repo da {config_path.name} (locale, fallback)")
    else:
        print("❌ Nessun config disponibile (né GitHub API né file locale)")
        return 1

    report = Report()
    for repo in repos:
        try:
            ref = default_branch(repo, token)
            workflows = fetch_workflows(repo, ref, token)
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                print(f"[skip] {repo}: rate limit ({exc.code}) — riesegui con token")
                break
            if exc.code == 404:
                print(f"[skip] {repo}: non leggibile (404) — privato o rinominato")
                continue
            raise
        if not workflows:
            continue
        check_inline_setup_python(repo, workflows, report)
        check_action_versions(repo, workflows, report)
        check_python_ci(repo, workflows, report)
        check_pipeline_components(repo, workflows, report)
        makefile = None
        if any(REUSABLE_PIPELINE in text for text in workflows.values()):
            makefile = fetch_file(repo, "Makefile", ref, token)
        check_pipeline_contract(repo, workflows, makefile, report)

    lines = render(report)
    print("\n".join(lines))
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(["## Drift-check (ADR-001)", "", *lines, ""]))
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
