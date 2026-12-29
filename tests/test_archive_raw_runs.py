"""Test per l'action archive-raw-runs (snapshot, sanificazione, upload, record).

Usa un fake ``gcloud`` che scrive su un GCS locale e rispetta
``--if-generation-match=0``. Nessun network/credenziale reale.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "actions" / "archive-raw-runs" / "archive_raw_runs.py"
_spec = importlib.util.spec_from_file_location("archive_raw_runs", _SCRIPT)
assert _spec and _spec.loader
archive = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(archive)

RUN_ID = "12345"
RUN_ATTEMPT = "2"
GH_RUN_ID = f"{RUN_ID}-{RUN_ATTEMPT}"
TOOLKIT_RUN_ID = "20261229T100000Z_abcd1234"
DATASET = "titoli_studio"
YEAR = 2020
PREFIX = "conto-annuale"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_gcloud(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "fake-gcs"
    log = tmp_path / "gcloud.log"
    script = tmp_path / "bin" / "gcloud"
    script.parent.mkdir(parents=True)
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, shutil, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['FAKE_GCLOUD_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "assert args[:2] == ['storage', 'cp'], args\n"
        "precondition = False\n"
        "rest = []\n"
        "for arg in args[2:]:\n"
        "    if arg == '--if-generation-match=0':\n"
        "        precondition = True\n"
        "    else:\n"
        "        rest.append(arg)\n"
        "src, dest = rest\n"
        "assert dest.startswith('gs://'), dest\n"
        "bucket, _, key = dest[5:].partition('/')\n"
        "target = Path(os.environ['FAKE_GCS_ROOT']) / bucket / key\n"
        "if precondition and target.exists():\n"
        "    print('Precondition Failed: object exists', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "target.parent.mkdir(parents=True, exist_ok=True)\n"
        "shutil.copyfile(src, target)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, root, log


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _raw_metadata(
    *,
    dataset: str = DATASET,
    year: int = YEAR,
    run_id: str = TOOLKIT_RUN_ID,
    workspace: str,
    secret_url: str | None = None,
) -> dict[str, Any]:
    return {
        "metadata_schema_version": 1,
        "timestamp_utc": "2026-12-29T10:00:01+00:00",
        "layer": "raw",
        "dataset": dataset,
        "year": year,
        "run_id": run_id,
        "config_hash": "cfg-" + dataset,
        "inputs": [
            {
                "file": "seed",
                "sha256": "a" * 64,
                "bytes": 10,
                "origin": f"{workspace}/_local/seed/{dataset}.csv",
            }
        ],
        "outputs": [{"file": f"{dataset}.csv", "sha256": "b" * 64, "bytes": 20}],
        "profile_hints": {
            "url": secret_url or "https://example.test/data?token=secret123&export=3",
        },
    }


def _layer_metadata(
    layer: str,
    *,
    dataset: str = DATASET,
    year: int = YEAR,
    run_id: str = TOOLKIT_RUN_ID,
) -> dict[str, Any]:
    filename = f"{dataset}_{year}_{layer}.parquet"
    return {
        "metadata_schema_version": 1,
        "layer": layer,
        "dataset": dataset,
        "year": year,
        "run_id": run_id,
        "config_hash": "cfg-" + dataset,
        "outputs": [
            {
                "file": filename,
                "sha256": _sha(f"{layer}-bytes".encode()),
                "bytes": len(f"{layer}-bytes"),
            }
        ],
    }


def _run_record(
    *,
    dataset: str = DATASET,
    year: int = YEAR,
    run_id: str = TOOLKIT_RUN_ID,
    status: str = "SUCCESS",
) -> dict[str, Any]:
    return {
        "dataset": dataset,
        "year": year,
        "toolkit_version": "1.54.0",
        "run_id": run_id,
        "started_at": "2026-12-29T10:00:00+00:00",
        "finished_at": "2026-12-29T10:00:05+00:00",
        "status": status,
        "layers": {
            "raw": {"status": "SUCCESS" if status != "FAILED_RAW" else "FAILED"},
            "clean": {"status": "SUCCESS" if status == "SUCCESS" else "FAILED"},
            "mart": {"status": "SUCCESS" if status == "SUCCESS" else "PENDING"},
        },
        "validations": {},
        "source_urls": [],
        "smoke": False,
        "error": None,
    }


def _manifest(
    *,
    dataset: str = DATASET,
    year: int = YEAR,
    sync_ok: bool = True,
    prefix: str = PREFIX,
) -> dict[str, Any]:
    clean_outputs = _layer_metadata("clean")["outputs"]
    mart_outputs = _layer_metadata("mart")["outputs"]
    return {
        "manifest_schema_version": 1,
        "generated_at": "2026-12-29T10:01:00+00:00",
        "prefix": prefix,
        "sync_pattern": "flat",
        "sync_ok": sync_ok,
        "error": None if sync_ok else "errore sync",
        "layers": {
            "clean": {
                "status": "synced" if sync_ok else "failed",
                "error": None if sync_ok else "errore sync",
                "partitions": [
                    {
                        "dataset": dataset,
                        "year": year,
                        "path": f"{prefix}/{dataset}/{year}",
                        "objects": [
                            {
                                "path": f"{prefix}/{dataset}/{year}/{clean_outputs[0]['file']}",
                                "sha256": clean_outputs[0]["sha256"],
                                "bytes": clean_outputs[0]["bytes"],
                            }
                        ],
                        "files_count": 2,
                        "metadata_synced": True,
                        "metadata_sha256": "c" * 64,
                        "run_id": TOOLKIT_RUN_ID,
                        "config_hash": "cfg-" + dataset,
                        "max_date": None,
                    }
                ],
                "dataset_tables": [],
                "objects_count": 1,
                "bytes_total": clean_outputs[0]["bytes"],
            },
            "mart": {
                "status": "synced" if sync_ok else "failed",
                "error": None if sync_ok else "errore sync",
                "partitions": [
                    {
                        "dataset": dataset,
                        "year": year,
                        "path": f"{prefix}/{dataset}/{year}",
                        "objects": [
                            {
                                "path": f"{prefix}/{dataset}/{year}/{mart_outputs[0]['file']}",
                                "sha256": mart_outputs[0]["sha256"],
                                "bytes": mart_outputs[0]["bytes"],
                            }
                        ],
                        "files_count": 2,
                        "metadata_synced": True,
                        "metadata_sha256": "d" * 64,
                        "run_id": TOOLKIT_RUN_ID,
                        "config_hash": "cfg-" + dataset,
                        "max_date": None,
                    }
                ],
                "dataset_tables": [
                    {
                        "dataset": dataset,
                        "path": f"{prefix}/{dataset}",
                        "objects": [
                            {
                                "path": f"{prefix}/{dataset}/mart_trend.parquet",
                                "sha256": "e" * 64,
                                "bytes": 99,
                            }
                        ],
                        "metadata_synced": True,
                        "metadata_sha256": "f" * 64,
                        "run_id": None,
                        "config_hash": "cfg-multi",
                    }
                ],
                "objects_count": 2,
                "bytes_total": mart_outputs[0]["bytes"] + 99,
            },
        },
    }


def _create_run_artifacts(
    out_dir: Path,
    *,
    workspace: str,
    dataset: str = DATASET,
    year: int = YEAR,
    toolkit_run_id: str = TOOLKIT_RUN_ID,
    run_status: str = "SUCCESS",
    with_clean_mart: bool = True,
) -> dict[str, Any]:
    raw_meta = _raw_metadata(
        dataset=dataset,
        year=year,
        run_id=toolkit_run_id,
        workspace=workspace,
    )
    _write_json(out_dir / "raw" / dataset / str(year) / "metadata.json", raw_meta)
    _write_json(
        out_dir / "raw" / dataset / str(year) / "_profile" / "raw_profile.json",
        {"dataset": dataset, "year": year, "columns_raw": ["col"]},
    )
    record = _run_record(dataset=dataset, year=year, run_id=toolkit_run_id, status=run_status)
    _write_json(
        out_dir / "_runs" / dataset / str(year) / f"{toolkit_run_id}.json",
        record,
    )
    if with_clean_mart:
        _write_json(
            out_dir / "clean" / dataset / str(year) / "metadata.json",
            _layer_metadata("clean", dataset=dataset, year=year, run_id=toolkit_run_id),
        )
        _write_json(
            out_dir / "mart" / dataset / str(year) / "metadata.json",
            _layer_metadata("mart", dataset=dataset, year=year, run_id=toolkit_run_id),
        )
    return raw_meta


def _archive_cli(
    tmp_path: Path,
    *,
    out_dir: Path,
    snapshot_dir: Path,
    manifest_path: Path,
    workspace: Path,
    gcloud_log: Path,
    gcs_root: Path,
    gcloud_path: Path,
    verify_outcome: str = "success",
    sync_outcome: str = "success",
    run_outcome: str = "success",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "FAKE_GCLOUD_LOG": str(gcloud_log),
            "FAKE_GCS_ROOT": str(gcs_root),
            "GITHUB_REPOSITORY": "dataciviclab/open-conto-annuale",
            "GITHUB_WORKFLOW": "pipeline",
            "GITHUB_JOB": "pipeline",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "deadbeef",
            "GITHUB_ACTOR": "tester",
            "GITHUB_SERVER_URL": "https://github.com",
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "archive",
            "--out-dir",
            str(out_dir),
            "--snapshot-dir",
            str(snapshot_dir),
            "--manifest-path",
            str(manifest_path),
            "--prefix",
            PREFIX,
            "--raw-bucket",
            "dataciviclab-raw",
            "--runs-bucket",
            "dataciviclab-runs",
            "--workspace",
            str(workspace),
            "--gcloud",
            str(gcloud_path),
            "--run-id",
            RUN_ID,
            "--run-attempt",
            RUN_ATTEMPT,
            "--run-outcome",
            run_outcome,
            "--verify-outcome",
            verify_outcome,
            "--sync-outcome",
            sync_outcome,
            "--registry-outcome",
            "skipped",
            "--run-cmd-outcome",
            "success",
        ],
        env=env,
        text=True,
        capture_output=True,
    )


def _snapshot(out_dir: Path, snapshot_dir: Path) -> None:
    archive.snapshot_inputs(out_dir, snapshot_dir)


def _gcloud_calls(log: Path) -> list[list[str]]:
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.contract
def test_snapshot_archive_success_sanifica_e_lega_raw_clean_mart(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    manifest_path = tmp_path / "publication.json"
    _snapshot(out_dir, snapshot_dir)
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(manifest_path, _manifest())
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=manifest_path,
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    raw_meta_path = gcs_root / "dataciviclab-raw" / PREFIX / DATASET / str(YEAR) / "metadata.json"
    raw_profile_path = (
        gcs_root
        / "dataciviclab-raw"
        / PREFIX
        / DATASET
        / str(YEAR)
        / "_profile"
        / "raw_profile.json"
    )
    record_path = (
        gcs_root
        / "dataciviclab-runs"
        / PREFIX
        / DATASET
        / str(YEAR)
        / f"{GH_RUN_ID}-{TOOLKIT_RUN_ID}.json"
    )
    summary_path = gcs_root / "dataciviclab-runs" / PREFIX / "_workflows" / f"{GH_RUN_ID}.json"
    assert raw_meta_path.is_file()
    assert raw_profile_path.is_file()
    assert record_path.is_file()
    assert summary_path.is_file()

    raw_uploaded = json.loads(raw_meta_path.read_text(encoding="utf-8"))
    assert raw_uploaded["profile_hints"]["url"] == "https://example.test/data?token=REDACTED&export=3"
    assert raw_uploaded["inputs"][0]["origin"] == f"_local/seed/{DATASET}.csv"
    raw_bytes = raw_meta_path.read_bytes()
    assert "secret123" not in raw_bytes.decode()
    assert str(workspace) not in raw_bytes.decode()

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["dataset"] == DATASET
    assert record["status"] == "SUCCESS"
    assert record["github"]["run_id"] == RUN_ID
    assert record["github"]["run_attempt"] == RUN_ATTEMPT
    assert record["github"]["repository"] == "dataciviclab/open-conto-annuale"
    assert record["archive"]["schema_version"] == 1
    assert record["raw"]["uploaded"] is True
    assert record["raw"]["same_run"] is True
    assert record["raw"]["metadata_sha256"] == _sha(raw_bytes)
    # source_sha e' l'hash del metadata.json originale, non del dict riserializzato:
    raw_original_bytes = (
        out_dir / "raw" / DATASET / str(YEAR) / "metadata.json"
    ).read_bytes()
    assert record["raw"]["source_sha256"] == _sha(raw_original_bytes)
    assert record["raw"]["sanitized"] is True
    assert record["raw"]["profile"]["sha256"] == _sha(raw_profile_path.read_bytes())
    assert record["publication"]["sync_ok"] is True
    assert record["publication"]["clean"]["synced"] is True
    assert record["publication"]["mart"]["synced"] is True
    assert record["publication"]["clean"]["run_id"] == TOOLKIT_RUN_ID
    assert record["publication"]["clean"]["outputs"][0]["file"] == "titoli_studio_2020_clean.parquet"
    assert record["publication"]["mart"]["dataset_tables"][0]["objects"][0]["sha256"] == "e" * 64
    record_text = record_path.read_text(encoding="utf-8")
    assert "secret123" not in record_text
    assert str(workspace) not in record_text

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["github"]["run_id"] == RUN_ID
    assert summary["outcomes"]["verify"] == "success"
    assert summary["sync"]["manifest_present"] is True
    assert summary["sync"]["sync_ok"] is True
    assert len(summary["raw"]["uploaded"]) == 2
    assert len(summary["runs"]) == 1
    assert summary["runs"][0]["uploaded"] is True
    assert summary["runs"][0]["object"] == (
        f"{PREFIX}/{DATASET}/{YEAR}/{GH_RUN_ID}-{TOOLKIT_RUN_ID}.json"
    )
    assert summary["runs"][0]["sha256"] == _sha(record_path.read_bytes())

    calls = _gcloud_calls(gcloud_log)
    run_calls = [call for call in calls if "dataciviclab-runs/" in " ".join(call)]
    assert len(run_calls) == 2  # record + summary
    assert all("--if-generation-match=0" in call for call in run_calls)
    raw_calls = [call for call in calls if "dataciviclab-raw/" in " ".join(call)]
    assert len(raw_calls) == 2
    assert all("--if-generation-match=0" not in call for call in raw_calls)


@pytest.mark.contract
def test_verify_fallito_str_mette_sync_blocked_verify_senza_manifest(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    _snapshot(out_dir, snapshot_dir)
    _create_run_artifacts(
        out_dir,
        workspace=str(workspace),
        run_status="FAILED",
        with_clean_mart=False,
    )
    manifest_path = tmp_path / "publication.json"  # assente: sync non eseguito
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=manifest_path,
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
        verify_outcome="failure",
        sync_outcome="skipped",
        run_outcome="success",
    )
    assert result.returncode == 0, result.stdout + result.stderr

    record_path = (
        gcs_root
        / "dataciviclab-runs"
        / PREFIX
        / DATASET
        / str(YEAR)
        / f"{GH_RUN_ID}-{TOOLKIT_RUN_ID}.json"
    )
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "FAILED"
    assert record["raw"]["uploaded"] is True
    assert record["publication"]["sync_ok"] is False
    assert record["publication"]["sync_status"] == "blocked_verify"
    assert record["publication"]["manifest_present"] is False
    assert record["publication"]["clean"]["synced"] is False
    assert record["publication"]["mart"]["synced"] is False
    assert record["publication"]["clean"]["present"] is False

    summary = json.loads(
        (gcs_root / "dataciviclab-runs" / PREFIX / "_workflows" / f"{GH_RUN_ID}.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["sync"]["manifest_present"] is False
    assert summary["sync"]["status"] == "blocked_verify"
    assert summary["outcomes"]["verify"] == "failure"


@pytest.mark.contract
def test_snapshot_filtra_artefatti_vecchi_su_workspace_sporco(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    old_run_id = "20261228T090000Z_oldold00"
    # Stato precedente gia' presente sul runner (clean:false / self-hosted).
    _create_run_artifacts(out_dir, workspace=str(workspace), toolkit_run_id=old_run_id)
    other_old_meta = _raw_metadata(
        dataset="altro",
        year=2021,
        run_id=old_run_id,
        workspace=str(workspace),
    )
    _write_json(out_dir / "raw" / "altro" / "2021" / "metadata.json", other_old_meta)
    _snapshot(out_dir, snapshot_dir)

    # Nuova run: nuovo record + raw modificato solo per titoli_studio; "altro"
    # resta invariato e non va ricaricato.
    _create_run_artifacts(out_dir, workspace=str(workspace), toolkit_run_id=TOOLKIT_RUN_ID)
    _write_json(
        out_dir / "raw" / "altro" / "2021" / "metadata.json",
        other_old_meta,
    )
    _write_json(tmp_path / "publication.json", _manifest())
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    runs_root = gcs_root / "dataciviclab-runs" / PREFIX / DATASET / str(YEAR)
    assert (runs_root / f"{GH_RUN_ID}-{TOOLKIT_RUN_ID}.json").is_file()
    assert not (runs_root / f"{GH_RUN_ID}-{old_run_id}.json").exists()
    raw_root = gcs_root / "dataciviclab-raw" / PREFIX
    assert (raw_root / DATASET / str(YEAR) / "metadata.json").is_file()
    assert not (raw_root / "altro" / "2021" / "metadata.json").exists()
    summary = json.loads(
        (gcs_root / "dataciviclab-runs" / PREFIX / "_workflows" / f"{GH_RUN_ID}.json").read_text(
            encoding="utf-8"
        )
    )
    assert [item["toolkit_run_id"] for item in summary["runs"]] == [TOOLKIT_RUN_ID]
    assert summary["raw"]["uploaded"][0]["dataset"] == DATASET


@pytest.mark.contract
def test_precondition_su_runs_impedisce_overwrite_e_registra_errore(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    _snapshot(out_dir, snapshot_dir)
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(tmp_path / "publication.json", _manifest())
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)
    existing = (
        gcs_root
        / "dataciviclab-runs"
        / PREFIX
        / DATASET
        / str(YEAR)
        / f"{GH_RUN_ID}-{TOOLKIT_RUN_ID}.json"
    )
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("contenuto-precedente", encoding="utf-8")

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 1
    assert existing.read_text(encoding="utf-8") == "contenuto-precedente"
    summary = json.loads(
        (gcs_root / "dataciviclab-runs" / PREFIX / "_workflows" / f"{GH_RUN_ID}.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["runs"][0]["uploaded"] is False
    assert "Precondition" in summary["runs"][0]["error"] or "fallito" in summary["runs"][0]["error"]


@pytest.mark.contract
def test_snapshot_mancante_fallisce_chiuso_senza_upload(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(tmp_path / "publication.json", _manifest())
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=tmp_path / "snapshot-missing",
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 1
    assert "snapshot" in (result.stdout + result.stderr)
    assert _gcloud_calls(gcloud_log) == []
    assert not gcs_root.exists()


@pytest.mark.contract
def test_sanitizer_redige_segreti_url_path_e_key() -> None:
    workspace = "/home/runner/work/repo/repo"
    original = {
        "token": "abc",
        "safe": {"tree": "2020", "export": "3"},
        "url": "https://user:pass@example.test/x?token=secret123&export=3&X-Goog-Signature=deadbeef",
        "paths": [f"{workspace}/_local/seed/file.csv"],
        "header": "Authorization: Bearer abcdef123456",
        "key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
    }
    sanitized, changed = archive.sanitize_payload(original, workspace)
    assert changed is True
    assert sanitized["token"] == "[REDACTED]"
    assert sanitized["safe"] == {"tree": "2020", "export": "3"}
    assert sanitized["url"] == "https://example.test/x?token=REDACTED&export=3&X-Goog-Signature=REDACTED"
    assert sanitized["paths"] == ["_local/seed/file.csv"]
    assert "abcdef123456" not in json.dumps(sanitized)
    assert "PRIVATE KEY" not in json.dumps(sanitized)
    text = json.dumps(sanitized)
    archive._validate_sanitized_text(text)
    with pytest.raises(archive.ArchiveError):
        archive._validate_sanitized_text("X-Goog-Signature=abc")


@pytest.mark.contract
def test_nessun_nuovo_artefatto_registra_comunque_il_riassunto(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    _snapshot(out_dir, snapshot_dir)
    gcloud_path, gcs_root, gcloud_log = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        gcloud_log=gcloud_log,
        gcs_root=gcs_root,
        gcloud_path=gcloud_path,
        run_outcome="failure",
        verify_outcome="skipped",
        sync_outcome="failure",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary_path = gcs_root / "dataciviclab-runs" / PREFIX / "_workflows" / f"{GH_RUN_ID}.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["runs"] == []
    assert summary["raw"]["uploaded"] == []
    assert summary["outcomes"]["run"] == "failure"
