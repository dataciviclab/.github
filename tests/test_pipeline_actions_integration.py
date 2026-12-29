"""Test end-to-end locale: snapshot -> sync-gcs -> archive-raw-runs.

Usa i CLI reali delle due action con fake gsutil/gcloud e un GCS locale.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SYNC = _ROOT / "actions" / "sync-gcs" / "sync_gcs.py"
_ARCHIVE = _ROOT / "actions" / "archive-raw-runs" / "archive_raw_runs.py"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _fake_bins(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gsutil = bin_dir / "gsutil"
    gsutil.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['FAKE_GSUTIL_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    gsutil.chmod(0o755)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        "#!/usr/bin/env python3\n"
        "import os, shutil, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "rest = [a for a in args[2:] if a != '--if-generation-match=0']\n"
        "src, dest = rest\n"
        "bucket, _, key = dest[5:].partition('/')\n"
        "target = Path(os.environ['FAKE_GCS_ROOT']) / bucket / key\n"
        "target.parent.mkdir(parents=True, exist_ok=True)\n"
        "shutil.copyfile(src, target)\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    return gsutil, gcloud, tmp_path / "gsutil.log", tmp_path / "gcs"


@pytest.mark.contract
def test_pipeline_actions_end_to_end_locale(tmp_path: Path) -> None:
    out_dir = tmp_path / "out" / "data"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    snapshot_dir = tmp_path / "snapshot"
    manifest_path = tmp_path / "publication.json"
    gsutil, gcloud, gsutil_log, gcs_root = _fake_bins(tmp_path)

    env = os.environ.copy()
    env.update(
        {
            "FAKE_GSUTIL_LOG": str(gsutil_log),
            "FAKE_GCS_ROOT": str(gcs_root),
            "GITHUB_REPOSITORY": "dataciviclab/demo",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "abc",
        }
    )

    # 1. Snapshot pre-run: gira PRIMA del run, quando out/data e' ancora vuoto.
    snap = subprocess.run(
        [
            sys.executable,
            str(_ARCHIVE),
            "snapshot",
            "--out-dir",
            str(out_dir),
            "--snapshot-dir",
            str(snapshot_dir),
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    assert snap.returncode == 0, snap.stdout + snap.stderr

    run_id = "20261229T110000Z_beef1234"
    raw_meta = {
        "layer": "raw",
        "dataset": "demo",
        "year": 2024,
        "run_id": run_id,
        "config_hash": "cfg",
        "inputs": [{"file": "src", "sha256": "1" * 64, "bytes": 1, "origin": f"{workspace}/seed/a.csv"}],
        "outputs": [{"file": "out.csv", "sha256": "2" * 64, "bytes": 2}],
    }
    _write_json(out_dir / "raw" / "demo" / "2024" / "metadata.json", raw_meta)
    _write_json(
        out_dir / "raw" / "demo" / "2024" / "_profile" / "raw_profile.json",
        {"dataset": "demo", "year": 2024, "columns_raw": ["col"]},
    )
    clean_parquet = tmp_path / "clean.parquet"
    clean_bytes = b"clean-payload"
    clean_parquet.write_bytes(clean_bytes)
    mart_parquet = tmp_path / "mart.parquet"
    mart_bytes = b"mart-payload"
    mart_parquet.write_bytes(mart_bytes)
    clean_meta = {
        "layer": "clean",
        "dataset": "demo",
        "year": 2024,
        "run_id": run_id,
        "config_hash": "cfg",
        "outputs": [
            {"file": "demo_2024_clean.parquet", "sha256": _sha(clean_bytes), "bytes": len(clean_bytes)}
        ],
    }
    mart_meta = {
        "layer": "mart",
        "dataset": "demo",
        "year": 2024,
        "run_id": run_id,
        "config_hash": "cfg",
        "outputs": [{"file": "demo.parquet", "sha256": _sha(mart_bytes), "bytes": len(mart_bytes)}],
    }
    _write_json(out_dir / "clean" / "demo" / "2024" / "metadata.json", clean_meta)
    (out_dir / "clean" / "demo" / "2024" / "demo_2024_clean.parquet").write_bytes(clean_bytes)
    _write_json(out_dir / "mart" / "demo" / "2024" / "metadata.json", mart_meta)
    (out_dir / "mart" / "demo" / "2024" / "demo.parquet").write_bytes(mart_bytes)
    run_record = {
        "dataset": "demo",
        "year": 2024,
        "run_id": run_id,
        "status": "SUCCESS",
        "layers": {"raw": {"status": "SUCCESS"}, "clean": {"status": "SUCCESS"}, "mart": {"status": "SUCCESS"}},
        "validations": {},
        "error": None,
    }
    record_source = out_dir / "_runs" / "demo" / "2024" / f"{run_id}.json"
    _write_json(record_source, run_record)

    # 2. Sync + manifest
    sync = subprocess.run(
        [
            sys.executable,
            str(_SYNC),
            "--prefix",
            "repo-demo",
            "--pattern",
            "flat",
            "--out-dir",
            str(out_dir),
            "--manifest-path",
            str(manifest_path),
            "--gsutil",
            str(gsutil),
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    assert sync.returncode == 0, sync.stdout + sync.stderr
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["sync_ok"] is True
    assert manifest["layers"]["clean"]["status"] == "synced"
    assert manifest["layers"]["mart"]["status"] == "synced"

    # 3. Archive (consuma il manifest)
    archive_run = subprocess.run(
        [
            sys.executable,
            str(_ARCHIVE),
            "archive",
            "--out-dir",
            str(out_dir),
            "--snapshot-dir",
            str(snapshot_dir),
            "--manifest-path",
            str(manifest_path),
            "--prefix",
            "repo-demo",
            "--workspace",
            str(workspace),
            "--gcloud",
            str(gcloud),
            "--run-id",
            "999",
            "--run-attempt",
            "1",
            "--run-outcome",
            "success",
            "--verify-outcome",
            "success",
            "--sync-outcome",
            "success",
            "--registry-outcome",
            "success",
            "--run-cmd-outcome",
            "success",
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    assert archive_run.returncode == 0, archive_run.stdout + archive_run.stderr

    record_path = (
        gcs_root
        / "dataciviclab-runs"
        / "repo-demo"
        / "demo"
        / "2024"
        / f"999-1-{run_id}.json"
    )
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["publication"]["sync_ok"] is True
    assert record["publication"]["clean"]["synced"] is True
    assert record["publication"]["clean"]["metadata_sha256"] == _sha(
        (out_dir / "clean" / "demo" / "2024" / "metadata.json").read_bytes()
    )
    assert record["publication"]["mart"]["outputs"][0]["sha256"] == _sha(mart_bytes)
    assert record["raw"]["uploaded"] is True
    raw_uploaded = (
        gcs_root / "dataciviclab-raw" / "repo-demo" / "demo" / "2024" / "metadata.json"
    )
    assert record["raw"]["metadata_sha256"] == _sha(raw_uploaded.read_bytes())
    assert json.loads(raw_uploaded.read_text(encoding="utf-8"))["inputs"][0]["origin"] == "seed/a.csv"

    summary_path = gcs_root / "dataciviclab-runs" / "repo-demo" / "_workflows" / "999-1.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["sync"]["manifest_present"] is True
    assert summary["sync"]["layers"]["clean"]["partitions"][0]["dataset"] == "demo"
    assert summary["runs"][0]["uploaded"] is True
