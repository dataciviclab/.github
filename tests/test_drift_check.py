"""Test del drift-check cross-repo (stdlib, nessun repo reale/nessuna rete)."""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.error
from datetime import date
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "drift_check.py"
_spec = importlib.util.spec_from_file_location("drift_check", _SCRIPT)
assert _spec and _spec.loader
drift = importlib.util.module_from_spec(_spec)
sys.modules["drift_check"] = drift
_spec.loader.exec_module(drift)


def _entry(**overrides):
    entry = {
        "repo": "repo-a",
        "workflow": "pipeline.yml",
        "rule": "action-version",
        "subject": "actions/checkout",
        "reason": "migrazione pianificata",
        "owner": "core-team",
        "exit_criterion": "usa checkout@v7",
        "review_by": "2099-01-01",
    }
    entry.update(overrides)
    return entry


def _baseline_file(tmp_path: Path, entries) -> Path:
    path = tmp_path / "baseline.json"
    path.write_text(
        json.dumps({"schema_version": 1, "entries": entries}),
        encoding="utf-8",
    )
    return path


@pytest.mark.contract
def test_baseline_valida(tmp_path: Path):
    path = _baseline_file(tmp_path, [_entry()])
    entries, errors = drift.load_baseline(path, today=date(2026, 12, 28))
    assert errors == []
    assert len(entries) == 1


@pytest.mark.policy
def test_baseline_rifiuta_duplicati_campi_mancanti_e_scadenza(tmp_path: Path):
    dup = _baseline_file(tmp_path, [_entry(), _entry()])
    _, errors = drift.load_baseline(dup, today=date(2026, 12, 28))
    assert any("duplicata" in e for e in errors)

    missing = _entry()
    del missing["exit_criterion"]
    path = _baseline_file(tmp_path, [missing])
    _, errors = drift.load_baseline(path, today=date(2026, 12, 28))
    assert any("exit_criterion" in e for e in errors)

    expired = _baseline_file(tmp_path, [_entry(review_by="2026-01-01")])
    _, errors = drift.load_baseline(expired, today=date(2026, 12, 28))
    assert any("scaduta" in e for e in errors)

    unknown = _baseline_file(tmp_path, [_entry(extra="x")])
    _, errors = drift.load_baseline(unknown, today=date(2026, 12, 28))
    assert any("sconosciuti" in e for e in errors)


@pytest.mark.contract
def test_baseline_repo_fuori_perimetro():
    errors = drift.validate_baseline_repos([_entry(repo="repo-sconosciuto")], ["repo-a"])
    assert len(errors) == 1
    assert "repo-sconosciuto" in errors[0]


@pytest.mark.policy
def test_compare_nuovo_stale_matched():
    finding = drift.Finding(
        "repo-a", "pipeline.yml", "action-version",
        subject="actions/checkout", detail="old",
    )
    matched = _entry()
    stale = _entry(repo="repo-b")
    new, stale_out, matched_out = drift.compare_findings(
        [finding], [matched, stale]
    )
    assert new == []
    assert [e["repo"] for e in stale_out] == ["repo-b"]
    assert [e["repo"] for e in matched_out] == ["repo-a"]

    new_finding = drift.Finding("repo-c", "ci.yml", "setup-python-inline")
    new2, stale2, matched2 = drift.compare_findings([new_finding], [matched])
    assert [f.repo for f in new2] == ["repo-c"]
    assert [e["repo"] for e in stale2] == ["repo-a"]
    assert matched2 == []


@pytest.mark.contract
def test_action_version_identita_stabile_per_action():
    text = (
        "jobs:\n"
        "  a:\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/upload-artifact@v5\n"
    )
    findings = drift.check_action_versions("repo-a", {"ci.yml": text})
    keys = {f.key for f in findings}
    assert ("repo-a", "ci.yml", "action-version", "actions/checkout") in keys
    assert ("repo-a", "ci.yml", "action-version", "actions/upload-artifact") in keys
    assert len(keys) == 2


@pytest.mark.policy
def test_setup_python_inline_non_se_gia_componente():
    inline = "steps:\n  - uses: actions/setup-python@v5\n"
    assert len(drift.check_inline_setup_python("repo-a", {"ci.yml": inline})) == 1
    org = (
        "steps:\n"
        "  - uses: dataciviclab/.github/actions/python-setup@main\n"
    )
    assert drift.check_inline_setup_python("repo-a", {"ci.yml": org}) == []


@pytest.mark.policy
def test_python_ci_inline_e_esclusione_componente():
    inline = "steps:\n  - run: ruff check .\n  - run: pytest -q\n"
    assert len(drift.check_python_ci("repo-a", {"ci.yml": inline})) == 1
    component = (
        "steps:\n"
        "  - uses: dataciviclab/.github/actions/python-ci@main\n"
        "  - run: ruff check .\n  - run: pytest -q\n"
    )
    assert drift.check_python_ci("repo-a", {"ci.yml": component}) == []


@pytest.mark.policy
def test_pipeline_contract_g_h_i_j_k():
    workflow = """
name: Pipeline
on:
  pull_request:
    paths: ["datasets/**"]
  workflow_dispatch:
    inputs:
      datasets:
        type: string
      years:
        type: string
jobs:
  pipeline:
    uses: dataciviclab/.github/.github/workflows/pipeline-reusable.yml@main
    with:
      detect-paths: "compose"
      run-command: 'for s in a b; do toolkit run --config $s; done'
"""
    # senza target run-batch: manca anche il batch risolvibile (I)
    findings = drift.check_pipeline_contract(
        "repo-a", {"pipeline.yml": workflow}, None
    )
    rules = {f.rule for f in findings}
    assert {
        "pipeline-trigger-detect-mismatch",
        "pipeline-dispatch-datasets-not-wired",
        "pipeline-dispatch-input-unused",
        "pipeline-detect-no-batch",
        "pipeline-inline-slug-loop",
    } <= rules

    # con target run-batch ma senza generatore locale: regola J
    j_findings = drift.check_pipeline_contract(
        "repo-a", {"pipeline.yml": workflow}, "run-batch:\n\techo batch\n"
    )
    assert "pipeline-run-batch-no-generator" in {f.rule for f in j_findings}
    assert "pipeline-detect-no-batch" not in {f.rule for f in j_findings}


@pytest.mark.contract
def test_pipeline_contract_coerente_nessun_finding():
    workflow = """
name: Pipeline
on:
  pull_request:
    paths: ["datasets/**"]
  workflow_dispatch:
    inputs:
      datasets:
        type: string
jobs:
  pipeline:
    uses: dataciviclab/.github/.github/workflows/pipeline-reusable.yml@main
    with:
      detect-paths: "datasets"
      run-command: "make run-all"
      run-batch-command: "make run-batch"
      datasets: "${{ inputs.datasets }}"
"""
    makefile = "run-batch:\n\techo batch\nbatch-all:\n\techo all\n"
    assert drift.check_pipeline_contract("repo-a", {"pipeline.yml": workflow}, makefile) == []


@pytest.mark.policy
def test_yaml_invalido_produce_finding():
    findings = drift.check_pipeline_contract(
        "repo-a", {"pipeline.yml": "name: [broken\nuses: pipeline-reusable"}, None
    )
    assert any(f.rule == "workflow-yaml-parse-error" for f in findings)


@pytest.mark.contract
def test_api_error_e_fail_closed(monkeypatch):
    def boom(repo, token):
        raise urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", None, None)

    monkeypatch.setattr(drift, "default_branch", boom)
    with pytest.raises(drift.DriftCheckError):
        drift.collect_findings(["repo-a"], "token")


@pytest.mark.contract
def test_render_rosso_su_nuovo_finding(tmp_path: Path):
    finding = drift.Finding("repo-a", "ci.yml", "setup-python-inline", detail="x")
    lines = drift.render(
        [finding], [finding], [], [], [], 1, tmp_path / "baseline.json"
    )
    text = "\n".join(lines)
    assert "FINDING NON IN BASELINE" in text
    assert "setup-python-inline" in text


@pytest.mark.contract
def test_baseline_versionata_valida():
    entries, errors = drift.load_baseline(
        Path(__file__).resolve().parents[1] / "scripts" / "drift_baseline.json"
    )
    assert errors == []
    assert len(entries) > 0
