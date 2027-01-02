#!/usr/bin/env python3
"""Drift-check cross-repo per DataCivicLab.

Verifica che i repo dell'org usino i componenti condivisi del repository
`.github` e non reintroducano copie inline, versioni disallineate o contratti
pipeline incoerenti.

Nuovo standard (fail-closed):
  - ogni violazione è un finding strutturato con identità stabile
    ``(repo, workflow, rule, subject)``;
  - le violazioni note sono elencate in ``scripts/drift_baseline.json`` con
    ``reason``, ``owner``, ``exit_criterion`` e ``review_by``;
  - un finding non in baseline, una voce di baseline stale, duplicata o
    malformata, un errore API/permessi o una scansione incompleta producono
    exit 1;
  - ``detail`` è informativo e non fa parte dell'identità.

Casi verificati per ogni repo in scope:
  A. setup-python inline → usare l'action org ``python-setup``.
  B. versioni di ``actions/checkout``, ``actions/setup-python`` e
     ``actions/upload-artifact`` allineate all'allowlist canonica.
  C. lint+test Python inline → usare la composite action ``python-ci``.
  D. auth GCS legacy inline → usare il componente condiviso (nota: il
     controllo resta sul pattern legacy finché il componente non è deprecato).
  E. registry build inline → usare ``registry-update-pr``.
  F. loop preflight inline → usare ``dataset-config-check-reusable``.
  G. contratto pipeline: ``detect-paths`` copre i trigger PR (e viceversa).
  H. input di dispatch cablati (``datasets`` inoltrato; nessun input morto).
  I. ``detect-paths`` ha un batch risolvibile.
  J. ``make run-batch`` ha un generatore locale (``batch-all``/equivalente).
  K. nessun loop inline di slug in ``run-command``.

La lista dei repo viene letta da ``dataciviclab.config.yml`` (agent-context-builder).
In CI fetcha il config da GitHub API; localmente usa il file se presente.

Uso (locale):
  python scripts/drift_check.py [--token $GITHUB_TOKEN] [--config path] [--baseline path]

Dipendenze: stdlib + PyYAML (obbligatorio; in CI è installato in templates.yml).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover — main() fallisce se manca
    yaml = None

API = "https://api.github.com"
RAW_ACCEPT = "application/vnd.github.raw"

# Percorso default del config ACB (relativo allo script).
_DEFAULT_CONFIG = Path(__file__).resolve().parent.parent.parent / (
    "infra/agent-context-builder/dataciviclab.config.yml"
)
_DEFAULT_BASELINE = Path(__file__).resolve().with_name("drift_baseline.json")

# Repo da escludere dalla scope (anche se presenti nel config).
_EXCLUDE = {
    "dataciviclab",   # hub: notebook validation, non CI Python
    "data-advocacy",  # privato: il GITHUB_TOKEN della CI non può leggerlo
    ".github",        # repo del check stesso
}

# Versioni canoniche delle action di piattaforma (ADR-001 §5).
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

BASELINE_SCHEMA_VERSION = 1
_BASELINE_REQUIRED = {
    "repo",
    "workflow",
    "rule",
    "reason",
    "owner",
    "exit_criterion",
    "review_by",
}
_BASELINE_ALLOWED = _BASELINE_REQUIRED | {"subject"}

USES_RE = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#@]+)@([^\s#]+)", re.MULTILINE)


class DriftCheckError(RuntimeError):
    """Errore fatale della scansione (il check deve fallire)."""


@dataclass(frozen=True)
class Finding:
    repo: str
    workflow: str
    rule: str
    subject: str = ""
    detail: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.repo, self.workflow, self.rule, self.subject)

    def format(self) -> str:
        subject = f" [{self.subject}]" if self.subject else ""
        return f"{self.repo}: {self.workflow}: {self.rule}{subject} — {self.detail}"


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
            return workflows  # repo senza cartella workflow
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
    if not isinstance(data, dict) or "default_branch" not in data:
        raise DriftCheckError(f"{repo}: risposta API senza default_branch")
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


def check_inline_setup_python(repo: str, workflows: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    for name, text in workflows.items():
        if ORG_ACTION_PYTHON_SETUP in text:
            continue
        if re.search(r"actions/setup-python@", text):
            findings.append(
                Finding(
                    repo, name, "setup-python-inline",
                    detail=f"usa {ORG_ACTION_PYTHON_SETUP}",
                )
            )
    return findings


def check_python_ci(repo: str, workflows: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    for name, text in workflows.items():
        if "dataciviclab/.github/actions/python-ci" in text:
            continue
        has_lint = bool(re.search(r"ruff\s+check|ruff-action", text))
        has_test = bool(re.search(r"\bpytest\b", text))
        if has_lint and has_test:
            findings.append(
                Finding(
                    repo, name, "python-ci-inline",
                    detail="usa l'action org dataciviclab/.github/actions/python-ci",
                )
            )
    return findings


def check_action_versions(repo: str, workflows: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    for name, text in workflows.items():
        for m in USES_RE.finditer(text):
            action, version = m.group(1), m.group(2)
            canonical = CANONICAL.get(action)
            if canonical and version != canonical:
                findings.append(
                    Finding(
                        repo, name, "action-version", subject=action,
                        detail=f"{action}@{version} (canonico: {action}@{canonical})",
                    )
                )
    return findings


def check_pipeline_components(repo: str, workflows: dict[str, str]) -> list[Finding]:
    """D/E/F: i repo pipeline usano i componenti condivisi (ADR-001)."""
    findings: list[Finding] = []
    for name, text in workflows.items():
        if re.search(r"gcloud auth activate-service-account", text) and \
                ORG_ACTION_GCS_AUTH not in text:
            findings.append(
                Finding(
                    repo, name, "gcs-auth-inline",
                    detail=f"usa {ORG_ACTION_GCS_AUTH}",
                )
            )
        if re.search(r"registry build", text) and ORG_ACTION_REGISTRY_PR not in text:
            findings.append(
                Finding(
                    repo, name, "registry-inline",
                    detail="usa la composite action dataciviclab/.github/actions/registry-update-pr",
                )
            )
        if re.search(r"toolkit run preflight", text) and \
                REUSABLE_CONFIG_CHECK not in text:
            findings.append(
                Finding(
                    repo, name, "preflight-inline",
                    detail=f"usa il reusable dataciviclab/.github/.github/workflows/{REUSABLE_CONFIG_CHECK}.yml",
                )
            )
    return findings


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
        path = path.removesuffix(suffix)
    return path.rstrip("/")


def _covers(prefix: str, path: str) -> bool:
    prefix, path = _norm_path(prefix), _norm_path(path)
    return path == prefix or path.startswith(prefix + "/")


def check_pipeline_contract(
    repo: str, workflows: dict[str, str], makefile: str | None
) -> list[Finding]:
    """G-K: trigger/detect coerenti, dispatch cablato, batch risolvibile."""
    if yaml is None:
        raise DriftCheckError("PyYAML non installato: impossibile controllare il contratto pipeline")
    findings: list[Finding] = []
    for name, text in workflows.items():
        if REUSABLE_PIPELINE not in text:
            continue
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            findings.append(
                Finding(
                    repo, name, "workflow-yaml-parse-error",
                    detail=f"YAML non parsabile ({exc})",
                )
            )
            continue
        if not isinstance(data, dict):
            findings.append(
                Finding(repo, name, "workflow-yaml-parse-error", detail="YAML non mappabile")
            )
            continue
        for job_name, with_ in _reusable_jobs(data):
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
                        findings.append(
                            Finding(
                                repo, name, "pipeline-trigger-detect-mismatch",
                                subject=f"trigger:{trigger}",
                                detail=(
                                    f"job '{job_name}': pull_request path '{trigger}' non coperto "
                                    f"da detect-paths ('{detect}') — la pipeline parte ma non esegue nulla"
                                ),
                            )
                        )
                for prefix in prefixes:
                    if not any(_covers(prefix, t) for t in triggers):
                        findings.append(
                            Finding(
                                repo, name, "pipeline-trigger-detect-mismatch",
                                subject=f"detect-prefix:{prefix}",
                                detail=(
                                    f"job '{job_name}': detect-paths include '{prefix}' ma "
                                    f"pull_request.paths non lo copre — una PR di solo '{prefix}' "
                                    "non sveglia la pipeline"
                                ),
                            )
                        )

            # H. input di dispatch cablati, nessun input morto
            dispatch = _dispatch_inputs(data)
            if "datasets" in dispatch and not datasets:
                findings.append(
                    Finding(
                        repo, name, "pipeline-dispatch-datasets-not-wired",
                        subject=job_name,
                        detail=(
                            f"job '{job_name}': workflow_dispatch input 'datasets' dichiarato "
                            "ma non passato al reusable"
                        ),
                    )
                )
            for key in dispatch:
                if key == "datasets":
                    continue
                used = re.search(
                    rf"(?:inputs|github\.event\.inputs)\.{re.escape(key)}\b", text
                )
                if not used:
                    findings.append(
                        Finding(
                            repo, name, "pipeline-dispatch-input-unused",
                            subject=f"input:{key}",
                            detail=(
                                f"job '{job_name}': workflow_dispatch input '{key}' dichiarato "
                                f"ma mai usato (inputs.{key})"
                            ),
                        )
                    )

            # I. detect ⇒ batch risolvibile
            has_target = bool(makefile and re.search(r"^run-batch:", makefile, re.MULTILINE))
            if detect and not (run_batch or has_target or "batch.txt" in run_cmd):
                findings.append(
                    Finding(
                        repo, name, "pipeline-detect-no-batch",
                        subject=job_name,
                        detail=(
                            f"job '{job_name}': detect-paths attivo ma nessun batch risolvibile "
                            "(run-batch-command, target run-batch, o batch.txt in run-command) — "
                            "su PR degrada a run completo"
                        ),
                    )
                )

            # K. niente loop inline di slug
            if re.search(r"for\s+\w+\s+in\b[\s\S]*toolkit\s+run\s+--config", run_cmd):
                findings.append(
                    Finding(
                        repo, name, "pipeline-inline-slug-loop",
                        subject=job_name,
                        detail=(
                            f"job '{job_name}': run-command con loop inline di slug — "
                            "usa l'input `datasets` del reusable (ADR-002)"
                        ),
                    )
                )

    # J. entry point locale reale
    if (
        makefile
        and re.search(r"^run-batch:", makefile, re.MULTILINE)
        and not re.search(r"^(?:batch-all|batch|run-batch-all):", makefile, re.MULTILINE)
    ):
        findings.append(
            Finding(
                repo, "Makefile", "pipeline-run-batch-no-generator",
                detail=(
                    "target run-batch senza batch-all (o generatore locale) — "
                    "batch.txt esiste solo in CI, falso entry point locale"
                ),
            )
        )
    return findings


# ── Baseline ─────────────────────────────────────────────────────────────


def _baseline_key(entry: dict) -> tuple[str, str, str, str]:
    return (
        str(entry.get("repo", "")),
        str(entry.get("workflow", "")),
        str(entry.get("rule", "")),
        str(entry.get("subject", "")),
    )


def load_baseline(
    path: Path, today: date | None = None
) -> tuple[list[dict], list[str]]:
    """Carica e valida la baseline; restituisce (entries, errori)."""
    errors: list[str] = []
    if not path.is_file():
        return [], [f"baseline non trovata: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"baseline non leggibile ({path}): {exc}"]
    if not isinstance(data, dict):
        return [], ["baseline: il documento deve essere un oggetto JSON"]
    if data.get("schema_version") != BASELINE_SCHEMA_VERSION:
        errors.append(
            f"baseline: schema_version atteso {BASELINE_SCHEMA_VERSION}, "
            f"trovato {data.get('schema_version')!r}"
        )
    extra_top = set(data) - {"schema_version", "entries"}
    if extra_top:
        errors.append(f"baseline: campi top-level sconosciuti: {sorted(extra_top)}")
    entries = data.get("entries")
    if not isinstance(entries, list):
        errors.append("baseline: 'entries' deve essere una lista")
        return [], errors

    today = today or datetime.now(timezone.utc).date()
    seen: dict[tuple[str, str, str, str], int] = {}
    clean: list[dict] = []
    for i, entry in enumerate(entries):
        where = f"baseline entries[{i}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: deve essere un oggetto")
            continue
        unknown = set(entry) - _BASELINE_ALLOWED
        if unknown:
            errors.append(f"{where}: campi sconosciuti: {sorted(unknown)}")
        missing = _BASELINE_REQUIRED - set(entry)
        if missing:
            errors.append(f"{where}: campi mancanti: {sorted(missing)}")
        bad_types = [
            k for k in _BASELINE_ALLOWED & set(entry)
            if not isinstance(entry.get(k), str) or not entry.get(k, "").strip()
        ]
        if bad_types:
            errors.append(f"{where}: campi vuoti o non stringa: {sorted(bad_types)}")
        review_by = entry.get("review_by")
        if isinstance(review_by, str) and review_by.strip():
            try:
                expiry = date.fromisoformat(review_by)
                if expiry < today:
                    errors.append(f"{where}: review_by {review_by} scaduta (rimuovere/migrare)")
            except ValueError:
                errors.append(f"{where}: review_by non è una data ISO (YYYY-MM-DD): {review_by!r}")
        key = _baseline_key(entry)
        if key in seen:
            errors.append(f"{where}: voce duplicata {key} (già a entries[{seen[key]}])")
        else:
            seen[key] = i
        if not missing and not unknown and not bad_types:
            clean.append(entry)
    return clean, errors


def validate_baseline_repos(entries: list[dict], repos: list[str]) -> list[str]:
    """Una voce di baseline per un repo fuori perimetro è un errore."""
    known = set(repos)
    errors: list[str] = []
    for entry in entries:
        repo = str(entry.get("repo", ""))
        if repo not in known:
            errors.append(
                f"baseline: repo '{repo}' non è nel perimetro scansionato "
                f"({len(known)} repo)"
            )
    return errors


def dedupe_findings(findings: list[Finding]) -> list[Finding]:
    """Unisce i finding con la stessa identità stabile (detail informativo)."""
    by_key: dict[tuple[str, str, str, str], Finding] = {}
    for finding in findings:
        existing = by_key.get(finding.key)
        if existing is None:
            by_key[finding.key] = finding
        else:
            detail = (
                existing.detail
                if finding.detail == existing.detail
                else f"{existing.detail}; {finding.detail}"
            )
            by_key[finding.key] = Finding(
                finding.repo, finding.workflow, finding.rule,
                subject=finding.subject, detail=detail,
            )
    return [by_key[k] for k in sorted(by_key)]


def compare_findings(
    findings: list[Finding], entries: list[dict]
) -> tuple[list[Finding], list[dict], list[dict]]:
    """Confronta per identità stabile; restituisce (nuovi, stale, matched)."""
    by_key = {f.key: f for f in dedupe_findings(findings)}
    baseline = {_baseline_key(e): e for e in entries}
    new = [f for k, f in sorted(by_key.items()) if k not in baseline]
    stale = [e for k, e in sorted(baseline.items()) if k not in by_key]
    matched = [e for k, e in sorted(baseline.items()) if k in by_key]
    return new, stale, matched


def render(
    findings: list[Finding],
    new: list[Finding],
    stale: list[dict],
    matched: list[dict],
    baseline_errors: list[str],
    repo_count: int,
    baseline_path: Path,
) -> list[str]:
    summary = (
        f"Repo scansionati: {repo_count} · finding attuali: {len(findings)} · "
        f"baseline accettata: {len(matched)}"
    )
    lines = [
        "Drift-check: repo org vs componenti condivisi (.github)",
        summary,
        "",
    ]
    if baseline_errors:
        lines.append(f"❌ ERRORI BASELINE ({len(baseline_errors)}) — bloccante:")
        lines.extend(f"  - {e}" for e in baseline_errors)
        lines.append("")
    if new:
        lines.append(f"❌ FINDING NON IN BASELINE ({len(new)}) — bloccante:")
        lines.extend(f"  - {f.format()}" for f in new)
        lines.append("")
    if stale:
        lines.append(f"❌ BASELINE STALE ({len(stale)}) — rimuovere/aggiornare:")
        for e in stale:
            lines.append(
                f"  - {e['repo']}: {e['workflow']}: {e['rule']}"
                + (f" [{e['subject']}]" if e.get("subject") else "")
                + f" — non più rilevato (exit_criterion: {e['exit_criterion']})"
            )
        lines.append("")
    if matched:
        lines.append(f"ℹ️  BASELINE ACCETTATA ({len(matched)} voci, {baseline_path.name}):")
        for e in matched:
            lines.append(
                f"  - {e['repo']}: {e['workflow']}: {e['rule']}"
                + (f" [{e['subject']}]" if e.get("subject") else "")
                + f" (owner: {e['owner']})"
            )
        lines.append("")
    if not baseline_errors and not new and not stale:
        lines.append(f"✅ Nessun nuovo disallineamento ({len(matched)} voci in baseline).")
        lines.append("")
    lines.append("Riferimento: ADR-001 (docs/adr/001-workflow-architecture.md).")
    return lines


def collect_findings(repos: list[str], token: str | None) -> list[Finding]:
    findings: list[Finding] = []
    for repo in repos:
        try:
            ref = default_branch(repo, token)
            workflows = fetch_workflows(repo, ref, token)
        except urllib.error.HTTPError as exc:
            raise DriftCheckError(
                f"{repo}: API HTTP {exc.code} — scansione interrotta (fail-closed)"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise DriftCheckError(
                f"{repo}: errore API/rete ({exc}) — scansione interrotta (fail-closed)"
            ) from exc
        if not workflows:
            continue
        findings.extend(check_inline_setup_python(repo, workflows))
        findings.extend(check_action_versions(repo, workflows))
        findings.extend(check_python_ci(repo, workflows))
        findings.extend(check_pipeline_components(repo, workflows))
        makefile = None
        if any(REUSABLE_PIPELINE in text for text in workflows.values()):
            try:
                makefile = fetch_file(repo, "Makefile", ref, token)
            except urllib.error.HTTPError as exc:
                raise DriftCheckError(
                    f"{repo}: API HTTP {exc.code} leggendo Makefile — fail-closed"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                raise DriftCheckError(
                    f"{repo}: errore API/rete leggendo Makefile ({exc}) — fail-closed"
                ) from exc
        findings.extend(check_pipeline_contract(repo, workflows, makefile))
    return dedupe_findings(findings)


def main() -> int:
    parser = argparse.ArgumentParser(description="Drift-check cross-repo DataCivicLab")
    parser.add_argument("--token", default=None, help="GitHub token (or set GITHUB_TOKEN)")
    parser.add_argument(
        "--config", default=str(_DEFAULT_CONFIG),
        help="Path a dataciviclab.config.yml (default: agent-context-builder config)",
    )
    parser.add_argument(
        "--baseline", default=str(_DEFAULT_BASELINE),
        help="Path a drift_baseline.json",
    )
    args = parser.parse_args()

    if yaml is None:
        print("❌ PyYAML non installato: il drift-check richiede pyyaml (fail-closed).")
        return 1

    baseline_path = Path(args.baseline)
    baseline_entries, baseline_errors = load_baseline(baseline_path)

    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("DRIFT_CHECK_TOKEN")
    if not token:
        print("⚠️  Nessun token: API non autenticata (rate limit basso). "
              "Passa GITHUB_TOKEN/DRIFT_CHECK_TOKEN per risultati affidabili.")

    config_path = Path(args.config)
    explicit_config = "--config" in sys.argv
    try:
        if explicit_config and config_path.exists():
            repos = [r for r in _load_repos_from_config(config_path) if r not in _EXCLUDE]
            print(f"📋 {len(repos)} repo da {config_path.name} (locale)")
        elif token:
            repos = [r for r in _load_repos_from_github(token) if r not in _EXCLUDE]
            print(f"📋 {len(repos)} repo da agent-context-builder (GitHub API)")
        elif config_path.exists():
            repos = [r for r in _load_repos_from_config(config_path) if r not in _EXCLUDE]
            print(f"📋 {len(repos)} repo da {config_path.name} (locale, fallback)")
        else:
            print("❌ Nessun config disponibile (né GitHub API né file locale)")
            return 1
    except urllib.error.HTTPError as exc:
        print(f"❌ Impossibile fetchare config da GitHub: HTTP {exc.code}")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        print(f"❌ Impossibile leggere il config: {exc}")
        return 1

    baseline_errors.extend(validate_baseline_repos(baseline_entries, repos))

    try:
        findings = collect_findings(repos, token)
    except DriftCheckError as exc:
        print(f"❌ {exc}")
        return 1

    new, stale, matched = compare_findings(findings, baseline_entries)
    lines = render(
        findings, new, stale, matched, baseline_errors, len(repos), baseline_path
    )
    print("\n".join(lines))
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(["## Drift-check (ADR-001)", "", *lines, ""]))
    return 1 if (baseline_errors or new or stale) else 0


if __name__ == "__main__":
    sys.exit(main())
