"""Test per l'action archive-raw-runs (snapshot, sanificazione, upload, record).

Usa un fake ``gcloud`` per il token e un fake GCS REST locale
(``fake_gcs``) che rispetta ``ifGenerationMatch=0``. Nessun network reale.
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


def _fake_gcloud(tmp_path: Path) -> Path:
    script = tmp_path / "bin" / "gcloud"
    script.parent.mkdir(parents=True)
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if sys.argv[1:] == ['auth', 'print-access-token']:\n"
        "    print('fake-token')\n"
        "    sys.exit(0)\n"
        "print('unexpected gcloud call', file=sys.stderr)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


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
    api_base: str,
    gcloud_path: Path,
    verify_outcome: str = "success",
    sync_outcome: str = "success",
    run_outcome: str = "success",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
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
            "--gcs-api-base",
            api_base,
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


@pytest.mark.contract
def test_snapshot_archive_success_sanifica_e_lega_raw_clean_mart(tmp_path: Path, fake_gcs) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    manifest_path = tmp_path / "publication.json"
    _snapshot(out_dir, snapshot_dir)
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(manifest_path, _manifest())
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=manifest_path,
        workspace=workspace,
        api_base=fake_gcs.api_base,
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

    calls = fake_gcs.calls
    run_calls = [call for call in calls if call["bucket"] == "dataciviclab-runs"]
    assert len(run_calls) == 2  # record + summary
    assert all(call["precondition"] is True for call in run_calls)
    assert all(call["auth"] == "Bearer fake-token" for call in calls)
    raw_calls = [call for call in calls if call["bucket"] == "dataciviclab-raw"]
    assert len(raw_calls) == 2
    assert all(call["precondition"] is False for call in raw_calls)


@pytest.mark.contract
def test_verify_fallito_str_mette_sync_blocked_verify_senza_manifest(tmp_path: Path, fake_gcs) -> None:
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
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=manifest_path,
        workspace=workspace,
        api_base=fake_gcs.api_base,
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
def test_snapshot_filtra_artefatti_vecchi_su_workspace_sporco(tmp_path: Path, fake_gcs) -> None:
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
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        api_base=fake_gcs.api_base,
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
def test_precondition_su_runs_impedisce_overwrite_e_registra_errore(tmp_path: Path, fake_gcs) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    _snapshot(out_dir, snapshot_dir)
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(tmp_path / "publication.json", _manifest())
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root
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
        api_base=fake_gcs.api_base,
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
def test_snapshot_mancante_fallisce_chiuso_senza_upload(tmp_path: Path, fake_gcs) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _create_run_artifacts(out_dir, workspace=str(workspace))
    _write_json(tmp_path / "publication.json", _manifest())
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=tmp_path / "snapshot-missing",
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        api_base=fake_gcs.api_base,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 1
    assert "snapshot" in (result.stdout + result.stderr)
    assert fake_gcs.calls == []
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
    archive._validate_sanitized_payload(sanitized)
    with pytest.raises(archive.ArchiveError):
        archive._validate_sanitized_text("X-Goog-Signature=abc")


@pytest.mark.policy
def test_sanitizer_oscura_url_codificato_dentro_url_e_url_relativo() -> None:
    workspace = "/home/runner/work/repo/repo"
    nested = (
        "https://example.test/redirect?continue="
        "https%3A%2F%2Fother.test%2Fcb%3FX-Goog-Signature%3DSECRETSIG%26ok%3D1"
    )
    relative_error = "Max retries exceeded with url: /v1?api_key=SECRETKEY&page=2"
    relative_signed = "retry /v1?X-Goog-Signature=SECRETSIG&ok=1"
    payload = {
        "url": nested,
        "error": relative_error,
        "other": relative_signed,
    }
    sanitized, changed = archive.sanitize_payload(payload, workspace)
    assert changed is True
    dumped = json.dumps(sanitized, ensure_ascii=False)
    for secret in ("SECRETSIG", "SECRETKEY"):
        assert secret not in dumped
    assert "ok%3D1" in sanitized["url"] or "ok=1" in sanitized["url"] or "ok%3D1" in dumped
    assert sanitized["error"] == "Max retries exceeded with url: /v1?api_key=REDACTED&page=2"
    assert sanitized["other"] == "retry /v1?X-Goog-Signature=REDACTED&ok=1"
    archive._validate_sanitized_text(dumped)
    with pytest.raises(archive.ArchiveError):
        archive._validate_sanitized_text(relative_error)


@pytest.mark.policy
def test_sanitizer_oscura_coppie_sensibili_in_testo_libero() -> None:
    payload = {
        "error": "Request failed: api_key=SECRETKEY in body; token=SECRETTOKEN",
        "other": "connection ok, key=SECRETPLAIN",
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    assert changed is True
    dumped = json.dumps(sanitized)
    for secret in ("SECRETKEY", "SECRETTOKEN"):
        assert secret not in dumped
    assert "api_key=REDACTED" in sanitized["error"]
    assert "token=REDACTED" in sanitized["error"]
    # "key=" da solo non e' piu' oscurato nel testo libero (diagnostica SDMX/key primarie)
    assert sanitized["other"] == "connection ok, key=SECRETPLAIN"
    archive._validate_sanitized_payload(sanitized)
    with pytest.raises(archive.ArchiveError):
        archive._validate_sanitized_text("Request failed: api_key=SECRET")


@pytest.mark.policy
def test_sanitizer_quotes_colon_access_token_client_secret_e_multiencoding() -> None:
    import urllib.parse

    triple = (
        "https://x.test/a?go="
        + urllib.parse.quote(
            "https://y.test/b?next="
            + urllib.parse.quote(
                "https://z.test/c?go="
                + urllib.parse.quote("https://w.test/d?X-Goog-Signature=SECRET5")
            ),
            safe="",
        )
    )
    relative = "retry " + urllib.parse.quote(
        "/b?go=" + urllib.parse.quote("https://z.test/c?X-Goog-Signature=SECRET6"),
        safe="",
    )
    payload = {
        "forms": (
            "api_key='SECRET1'; api_key: SECRET2; "
            "access_token=SECRET3 client_secret=SECRET4"
        ),
        "triple": triple,
        "relative": relative,
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    assert changed is True
    dumped = json.dumps(sanitized)
    for secret in ("SECRET1", "SECRET2", "SECRET3", "SECRET4", "SECRET5", "SECRET6"):
        assert secret not in dumped
    assert "api_key='REDACTED'" in sanitized["forms"]
    assert "api_key: REDACTED" in sanitized["forms"]
    assert "access_token=REDACTED" in sanitized["forms"]
    assert "client_secret=REDACTED" in sanitized["forms"]
    archive._validate_sanitized_payload(sanitized)


@pytest.mark.policy
def test_sanitizer_json_in_messaggio_e_diagnostica_preservata() -> None:
    payload = {
        "json_msg": 'errore: {"api_key": "SECRETJSON", "primary_key": ["a"]}',
        "sdmx": "SDMX error: ... and key=IT1:0001 in series",
        "pk": "primary_key: [codice]",
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    assert changed is True
    assert "SECRETJSON" not in json.dumps(sanitized)
    assert sanitized["json_msg"] == 'errore: {"api_key": "[REDACTED]", "primary_key": ["a"]}'
    assert sanitized["sdmx"] == payload["sdmx"]
    assert sanitized["pk"] == payload["pk"]
    archive._validate_sanitized_payload(sanitized)


@pytest.mark.policy
def test_sanitizer_prefissi_header_json_escape_e_query_sensibili() -> None:
    payload = {
        "prefissi": (
            "ENTSOE_API_KEY=S1 GITHUB_TOKEN=S2 AWS_SECRET_ACCESS_KEY=S3 "
            'x_api_key="S4"'
        ),
        "short": "sig=S5 auth: S6 authorization=S7",
        "headers": "X-Api-Key: S8; Ocp-Apim-Subscription-Key: S9",
        "json_escaped": r'{\"api_key\": \"S10\", \"primary_key\": [\"ok\"]}',
        "json_prefixed": '{"ENTSOE_API_KEY": "S11"}',
        "query": "url https://x.test/a?subscription-key=S12&ok=1",
        "camel": "securityToken=S13",
        "diag": "primary_key: [codice]; and key=IT1:0001",
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    assert changed is True
    dumped = json.dumps(sanitized)
    for i in range(1, 14):
        assert f"S{i}" not in dumped.replace(f"S1{0}", "")
    assert "ENTSOE_API_KEY=REDACTED" in sanitized["prefissi"]
    assert "GITHUB_TOKEN=REDACTED" in sanitized["prefissi"]
    assert "AWS_SECRET_ACCESS_KEY=REDACTED" in sanitized["prefissi"]
    assert 'x_api_key="REDACTED"' in sanitized["prefissi"]
    assert sanitized["short"] == "sig=REDACTED auth: REDACTED authorization=REDACTED"
    assert "X-Api-Key: REDACTED" in sanitized["headers"]
    assert "Ocp-Apim-Subscription-Key: REDACTED" in sanitized["headers"]
    assert "S10" not in sanitized["json_escaped"]
    assert "primary_key" in sanitized["json_escaped"]
    assert sanitized["json_prefixed"] == '{"ENTSOE_API_KEY": "[REDACTED]"}'
    assert "subscription-key=REDACTED" in sanitized["query"]
    assert sanitized["camel"] == "securityToken=REDACTED"
    assert sanitized["diag"] == payload["diag"]
    archive._validate_sanitized_payload(sanitized)


@pytest.mark.policy
def test_sanitizer_json_apici_singoli_escape_key_bare_e_appid() -> None:
    payload = {
        "single": "{'api_key': 'SECRET1', 'token': 'SECRET2'}",
        "escaped_internal": r'{"password": "a\"bSECRET3"}',
        "escaped_json": r'{\"api_key\": \"SECRET4\"}',
        "key": '{"key": "SECRET5"}',
        "bare": '{"api_key": 12345}',
        "url": "https://x.test/a?appid=SECRET6&ok=1",
        "diag": "primary_key: [codice] and key=IT1:0001",
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    assert changed is True
    dumped = json.dumps(sanitized)
    for i in range(1, 7):
        assert f"SECRET{i}" not in dumped
    assert sanitized["single"] == "{'api_key': '[REDACTED]', 'token': '[REDACTED]'}"
    assert sanitized["escaped_internal"] == '{"password": "[REDACTED]"}'
    assert sanitized["escaped_json"] == r'{\"api_key\": \"[REDACTED]\"}'
    assert sanitized["key"] == '{"key": "[REDACTED]"}'
    assert sanitized["bare"] == '{"api_key": "[REDACTED]"}'
    assert sanitized["url"] == "https://x.test/a?appid=REDACTED&ok=1"
    assert sanitized["diag"] == payload["diag"]
    archive._validate_sanitized_payload(sanitized)


@pytest.mark.policy
def test_validazione_payload_non_scarta_quote_o_newline_dopo_serializzazione(tmp_path: Path) -> None:
    payload = {
        "error": 'key="abc" and key=\nnext line',
    }
    sanitized, changed = archive.sanitize_payload(payload, "/ws")
    # key=... in testo libero resta diagnostica (non e' un segreto riconosciuto)
    assert changed is False
    assert sanitized["error"] == payload["error"]
    archive._validate_sanitized_payload(sanitized)
    raw_path = tmp_path / "raw.json"
    raw_path.write_text(json.dumps(payload), encoding="utf-8")
    prepared = archive._prepare_json(raw_path, "/ws")
    assert "next line" in json.dumps(prepared["object"])


@pytest.mark.policy
def test_upload_remote_disconnected_retry_e_412_recuperato(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    import io
    import urllib.error

    src = tmp_path / "payload.json"
    src.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(archive, "_ACCESS_TOKEN", "fake-token")
    monkeypatch.setattr(archive.time, "sleep", lambda _seconds: None)
    calls: list[str] = []

    def fake_urlopen(request, timeout=60):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise http.client.RemoteDisconnected("closed without response")
        raise urllib.error.HTTPError(
            request.full_url,
            412,
            "Precondition Failed",
            {},
            io.BytesIO(b'{"error":{"message":"Precondition Failed"}}'),
        )

    monkeypatch.setattr(archive.urllib.request, "urlopen", fake_urlopen)
    status = archive._upload_gcloud(
        "gcloud",
        src,
        "dataciviclab-runs",
        "prefix/run.json",
        precondition=True,
        backoff_seconds=0,
    )
    assert status == "recovered_after_network_error"
    assert len(calls) == 2


@pytest.mark.policy
def test_upload_remote_disconnected_fallisce_dopo_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client

    src = tmp_path / "payload.json"
    src.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(archive, "_ACCESS_TOKEN", "fake-token")
    monkeypatch.setattr(archive.time, "sleep", lambda _seconds: None)
    calls: list[str] = []

    def fake_urlopen(request, timeout=60):
        calls.append(request.full_url)
        raise http.client.RemoteDisconnected("closed")

    monkeypatch.setattr(archive.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(archive.UploadError):
        archive._upload_gcloud(
            "gcloud",
            src,
            "dataciviclab-runs",
            "prefix/run.json",
            precondition=True,
            backoff_seconds=0,
        )
    assert len(calls) == 3


@pytest.mark.policy
def test_upload_412_al_primo_tentativo_resta_errore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error

    src = tmp_path / "payload.json"
    src.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(archive, "_ACCESS_TOKEN", "fake-token")
    monkeypatch.setattr(archive.time, "sleep", lambda _seconds: None)
    calls: list[str] = []

    def fake_urlopen(request, timeout=60):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(
            request.full_url,
            412,
            "Precondition Failed",
            {},
            io.BytesIO(b'{"error":{"message":"Precondition Failed"}}'),
        )

    monkeypatch.setattr(archive.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(archive.UploadError):
        archive._upload_gcloud(
            "gcloud",
            src,
            "dataciviclab-runs",
            "prefix/run.json",
            precondition=True,
            backoff_seconds=0,
        )
    assert len(calls) == 1


@pytest.mark.contract
def test_nessun_nuovo_artefatto_registra_comunque_il_riassunto(tmp_path: Path, fake_gcs) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    _snapshot(out_dir, snapshot_dir)
    gcloud_path = _fake_gcloud(tmp_path)
    gcs_root = fake_gcs.root

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=tmp_path / "publication.json",
        workspace=workspace,
        api_base=fake_gcs.api_base,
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


@pytest.mark.contract
def test_build_publication_riporta_motivo_esclusione_dal_manifest(tmp_path: Path) -> None:
    state = {
        "sync_ok": True,
        "status": "synced",
        "manifest_present": True,
        "layers": {},
        "excluded": [
            {
                "scope": "dataset_year",
                "dataset": DATASET,
                "year": YEAR,
                "reason": "run record FAILED",
            },
            {
                "scope": "dataset_year",
                "dataset": "altro",
                "year": YEAR,
                "reason": "run record ABORTED",
            },
            {
                "scope": "mart_multi_year",
                "dataset": DATASET,
                "year": None,
                "reason": "validation.passed=false",
                "files": ["mart_trend.parquet"],
            },
        ],
    }
    publication = archive._build_publication(
        DATASET,
        str(YEAR),
        out_dir=tmp_path,
        prefix=PREFIX,
        state=state,
    )
    assert [entry["reason"] for entry in publication["excluded"]] == [
        "run record FAILED",
        "validation.passed=false",
    ]
    assert publication["clean"]["synced"] is False
    assert publication["mart"]["synced"] is False

@pytest.mark.contract
def test_pipeline_run_records_archiviati_in_namespace_separato(
    tmp_path: Path, fake_gcs
) -> None:
    """I PipelineRun in _runs/<dataset>/_pipeline/ vanno in _pipeline/, non nei YearRun."""
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    manifest_path = tmp_path / "publication.json"
    old_pipeline = out_dir / "_runs" / DATASET / "_pipeline" / "old-pipeline.json"
    _write_json(old_pipeline, {"record_type": "pipeline_run", "pipeline_run_id": "old-pipeline"})
    archive.snapshot_inputs(out_dir, snapshot_dir)
    before = json.loads((snapshot_dir / "before.json").read_text(encoding="utf-8"))
    assert "_runs/titoli_studio/_pipeline/old-pipeline.json" in before["runs"]

    _create_run_artifacts(out_dir, workspace=str(workspace))
    new_payload = {
        "record_type": "pipeline_run",
        "pipeline_run_id": "new-pipeline",
        "dataset": DATASET,
        "status": "SUCCESS",
        "steps": ["all"],
        "children": [],
        "stages": [],
    }
    _write_json(
        out_dir / "_runs" / DATASET / "_pipeline" / "new-pipeline.json",
        new_payload,
    )
    _write_json(manifest_path, _manifest())
    gcloud_path = _fake_gcloud(tmp_path)

    result = _archive_cli(
        tmp_path,
        out_dir=out_dir,
        snapshot_dir=snapshot_dir,
        manifest_path=manifest_path,
        workspace=workspace,
        api_base=fake_gcs.api_base,
        gcloud_path=gcloud_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "runs=1/1" in result.stdout
    assert "pipeline_runs=1/1" in result.stdout
    assert "PipelineRun archiviato" in result.stdout

    summary_path = (
        fake_gcs.root
        / "dataciviclab-runs"
        / PREFIX
        / "_workflows"
        / f"{GH_RUN_ID}.json"
    )
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert len(summary["runs"]) == 1
    assert all("_pipeline" not in item["record_path"] for item in summary["runs"])
    assert len(summary["pipeline_runs"]) == 1
    pipeline_entry = summary["pipeline_runs"][0]
    assert pipeline_entry["uploaded"] is True
    assert pipeline_entry["pipeline_run_id"] == "new-pipeline"

    uploaded_path = (
        fake_gcs.root
        / "dataciviclab-runs"
        / PREFIX
        / DATASET
        / "_pipeline"
        / f"{GH_RUN_ID}-new-pipeline.json"
    )
    assert uploaded_path.is_file()
    uploaded = json.loads(uploaded_path.read_text(encoding="utf-8"))
    assert uploaded["record_type"] == "pipeline_run"
    assert uploaded["github"]["run_id"] == RUN_ID
    assert uploaded["archive"]["schema_version"] == 1
    assert "raw" not in uploaded
    assert "publication" not in uploaded
    assert not (
        fake_gcs.root
        / "dataciviclab-runs"
        / PREFIX
        / DATASET
        / "_pipeline"
        / f"{GH_RUN_ID}-old-pipeline.json"
    ).exists()
