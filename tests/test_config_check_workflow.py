"""Contratto dataset-config-check: errori stringa/oggetto e gate bloccanti."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

_WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "dataset-config-check-reusable.yml"
)

pytestmark = pytest.mark.contract


def _step_script() -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    marker = "      - name: Validate dataset configs (preflight + SQL syntax)\n"
    start = text.index(marker)
    run_start = text.index("        run: |\n", start)
    lines: list[str] = []
    for line in text[run_start + len("        run: |\n") :].splitlines():
        if line.startswith("          "):
            lines.append(line[10:])
        elif not line.strip():
            lines.append("")
        else:
            break
    return "\n".join(lines) + "\n"


def _fake_toolkit(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    toolkit = bin_dir / "toolkit"
    toolkit.write_text(
        """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
key = "FAKE_BATCH_JSON" if "--batch" in args else "FAKE_DETAIL_JSON"
path = os.environ.get(key)
if path and os.path.isfile(path):
    sys.stdout.write(open(path, encoding="utf-8").read())
else:
    sys.stdout.write("not-json")
""",
        encoding="utf-8",
    )
    toolkit.chmod(0o755)
    return bin_dir


def _run_workflow(
    tmp_path: Path,
    *,
    batch_payload: Any,
    detail_payload: Any,
    sql_check: str = "true",
    batch_raw: str | None = None,
) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "repo"
    cfg = project / "datasets" / "a" / "dataset.yml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("dataset: {}\n", encoding="utf-8")
    batch_json = tmp_path / "batch.json"
    batch_json.write_text(
        batch_raw if batch_raw is not None else json.dumps(batch_payload), encoding="utf-8"
    )
    detail_json = tmp_path / "detail.json"
    detail_json.write_text(json.dumps(detail_payload), encoding="utf-8")
    bin_dir = _fake_toolkit(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GLOBS": "datasets",
        "YEARS": "from-config",
        "EXCLUDE": "",
        "CONFIGS": "",
        "SQL_CHECK": sql_check,
        "TOOLKIT_ALLOW_SCRIPT_SOURCE": "1",
        "FAKE_BATCH_JSON": str(batch_json),
        "FAKE_DETAIL_JSON": str(detail_json),
    }
    return subprocess.run(
        ["bash", "-e"],
        input=_step_script(),
        text=True,
        cwd=project,
        env=env,
        capture_output=True,
    )


def _report_row(**over: Any) -> dict[str, Any]:
    row = {
        "dataset": "a",
        "config": "datasets/a/dataset.yml",
        "years": "2024",
        "status": "SUCCESS",
        "config_ok": True,
        "sql_syntax_ok": True,
        "sources_unreachable": 0,
    }
    row.update(over)
    return row


def _batch(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "summary": {"total": len(rows), "passed": 0, "failed": len(rows)},
        "rows": rows,
        "failures": [],
    }


def _detail(
    *,
    config_errors: list[Any] | None = None,
    sql_errors: list[Any] | None = None,
    config_ok: bool = True,
    sql_ok: bool = True,
) -> dict[str, Any]:
    status = "passed" if config_ok and sql_ok else "failed"
    return {
        "status": status,
        "config_check": {"ok": config_ok, "errors": config_errors or []},
        "sql_syntax": {"ok": sql_ok, "errors": sql_errors or []},
        "sources": [],
    }


def test_workflow_contract_dual_format_and_blocking_gates() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")
    assert 'def msg: if type == "object" then (.message // "") else tostring end;' in text
    assert "select(.config_ok == false)" in text
    assert "select(.sql_syntax_ok == false)" in text
    assert "config_check.slug" not in text


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param(["config vecchia"], id="stringa"),
        pytest.param(
            [{"code": "config.invalid", "message": "config nuova", "field": "dataset"}],
            id="oggetto",
        ),
    ],
)
def test_config_ok_false_is_blocking_in_batch_report(tmp_path: Path, errors: list[Any]) -> None:
    result = _run_workflow(
        tmp_path,
        batch_payload=_batch([_report_row(status="FAILED", config_ok=False)]),
        detail_payload=_detail(config_ok=False, config_errors=errors),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "config (blocking)" in result.stdout
    expected = errors[0] if isinstance(errors[0], str) else errors[0]["message"]
    assert expected in result.stdout
    assert "[object Object]" not in result.stdout


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param(["sql vecchio"], id="stringa"),
        pytest.param(
            [{"code": "sql.syntax", "message": "sql nuovo", "field": "clean.sql"}],
            id="oggetto",
        ),
    ],
)
def test_sql_syntax_false_is_blocking_and_dual_format(tmp_path: Path, errors: list[Any]) -> None:
    result = _run_workflow(
        tmp_path,
        batch_payload=_batch([_report_row(status="FAILED", sql_syntax_ok=False)]),
        detail_payload=_detail(sql_ok=False, sql_errors=errors),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "SQL syntax (blocking)" in result.stdout
    expected = errors[0] if isinstance(errors[0], str) else errors[0]["message"]
    assert expected in result.stdout
    assert "[object Object]" not in result.stdout


def test_fallback_blocks_config_errors_as_objects(tmp_path: Path) -> None:
    result = _run_workflow(
        tmp_path,
        batch_payload=None,
        batch_raw="not-json",
        detail_payload=_detail(
            config_ok=False,
            config_errors=[{"code": "config.invalid", "message": "config fallback"}],
        ),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "config (blocking)" in result.stdout
    assert "config fallback" in result.stdout


def test_valid_report_passes_without_warnings(tmp_path: Path) -> None:
    result = _run_workflow(
        tmp_path,
        batch_payload=_batch([_report_row()]),
        detail_payload=_detail(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Preflight OK: 1 config" in result.stdout
