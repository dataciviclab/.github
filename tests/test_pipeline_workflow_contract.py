"""Guardie sul contratto di gating di pipeline-reusable.yml."""

from __future__ import annotations

import re
from pathlib import Path

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pipeline-reusable.yml"


def _step_block(name: str) -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(?ms)^      - name: {re.escape(name)}\n(.*?)(?=^      - name: |\Z)"
    )
    match = pattern.search(text)
    assert match, f"step non trovato: {name}"
    return match.group(0)


def test_registry_update_dipende_da_sync_gcs_riuscito() -> None:
    block = _step_block("Registry update PR")
    assert "steps.run.outcome == 'success'" in block
    assert "steps.sync-gcs.outcome == 'success'" in block


def test_archive_raw_runs_default_spento() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")
    match = re.search(
        r"(?ms)^      archive-raw-runs:\n(.*?)(?=^      \S)",
        text,
    )
    assert match
    assert 'default: "false"' in match.group(1)


def test_snapshot_pre_run_non_blocca_la_pipeline() -> None:
    snapshot = _step_block("Snapshot archive inputs (pre-run)")
    assert "id: archive-snapshot" in snapshot
    assert "continue-on-error: true" in snapshot
    archive = _step_block("Archive raw metadata and run records")
    assert "steps.archive-snapshot.outcome == 'success'" in archive
    warning = _step_block("Warn archive snapshot failed")
    assert "steps.archive-snapshot.outcome == 'failure'" in warning
    assert "::warning::" in warning
