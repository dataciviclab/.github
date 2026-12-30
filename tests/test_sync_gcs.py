"""Test di regressione/contratto per l'action sync-gcs.

Nessun network: gsutil e' un fake che registra gli argv e puo' fallire su
match. Verifica comandi/bucket/percorsi equivalenti agli step storici e il
manifest di pubblicazione consumato da archive-raw-runs.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "actions" / "sync-gcs" / "sync_gcs.py"
_spec = importlib.util.spec_from_file_location("sync_gcs", _SCRIPT)
assert _spec and _spec.loader
sync_gcs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync_gcs)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_gsutil(tmp_path: Path) -> Path:
    script = tmp_path / "bin" / "gsutil"
    script.parent.mkdir(parents=True)
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['FAKE_GSUTIL_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "match = os.environ.get('FAKE_GSUTIL_FAIL_MATCH', '')\n"
        "if match and match in ' '.join(sys.argv[1:]):\n"
        "    print('simulated gsutil failure', file=sys.stderr)\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _commands(log_path: Path) -> list[list[str]]:
    if not log_path.is_file():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def _make_year(
    out_dir: Path,
    layer: str,
    dataset: str,
    year: int,
    *,
    parquet_name: str,
    payload: bytes,
    run_id: str = "20261229T100000Z_abcd1234",
    include_sql: bool = False,
) -> None:
    year_dir = out_dir / layer / dataset / str(year)
    year_dir.mkdir(parents=True, exist_ok=True)
    parquet = year_dir / parquet_name
    parquet.write_bytes(payload)
    metadata = {
        "layer": layer,
        "dataset": dataset,
        "year": year,
        "run_id": run_id,
        "config_hash": "cfg-" + dataset,
        "outputs": [
            {"file": parquet_name, "sha256": _sha(payload), "bytes": len(payload)}
        ],
    }
    (year_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    if include_sql:
        sql_dir = year_dir / "_run"
        sql_dir.mkdir(exist_ok=True)
        (sql_dir / "rendered.sql").write_text("SELECT 1;", encoding="utf-8")


def _make_mart_dataset_table(
    out_dir: Path,
    dataset: str,
    *,
    payload: bytes,
    filename: str = "mart_trend.parquet",
) -> None:
    dataset_dir = out_dir / "mart" / dataset
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / filename).write_bytes(payload)
    metadata = {
        "layer": "mart_multi_year",
        "dataset": dataset,
        "config_hash": "cfg-multi",
        "outputs": [{"file": filename, "sha256": _sha(payload), "bytes": len(payload)}],
    }
    (dataset_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs):
    log = tmp_path / "gsutil.log"
    monkeypatch.setenv("FAKE_GSUTIL_LOG", str(log))
    gsutil = _fake_gsutil(tmp_path)
    manifest_path = tmp_path / "publication.json"
    code = sync_gcs.run_sync(
        out_dir=tmp_path / "out" / "data",
        manifest_path=manifest_path,
        gsutil=str(gsutil),
        **kwargs,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return code, manifest, _commands(log)


@pytest.mark.contract
def test_flat_sync_preserva_comandi_e_scrive_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    clean_payload = b"clean-parquet"
    mart_payload = b"mart-parquet"
    trend_payload = b"trend-parquet"
    _make_year(
        out_dir,
        "clean",
        "titoli_studio",
        2020,
        parquet_name="titoli_studio_2020_clean.parquet",
        payload=clean_payload,
        include_sql=True,
    )
    _make_year(
        out_dir,
        "mart",
        "titoli_studio",
        2020,
        parquet_name="titoli_studio_comparti.parquet",
        payload=mart_payload,
    )
    _make_mart_dataset_table(out_dir, "titoli_studio", payload=trend_payload)

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="conto-annuale",
        pattern="flat",
    )

    assert code == 0
    assert manifest["sync_ok"] is True
    assert manifest["prefix"] == "conto-annuale"
    assert manifest["sync_pattern"] == "flat"
    assert [layer["status"] for layer in manifest["layers"].values()] == ["synced", "synced"]

    # Stesso ordine e stessi comandi storici: mart poi clean, dir con slash.
    assert commands == [
        [
            "-m",
            "rsync",
            "-r",
            f"{out_dir}/mart/",
            "gs://dataciviclab-mart/conto-annuale/",
        ],
        [
            "-m",
            "rsync",
            "-r",
            f"{out_dir}/clean/",
            "gs://dataciviclab-clean/conto-annuale/",
        ],
    ]

    clean = manifest["layers"]["clean"]
    mart = manifest["layers"]["mart"]
    assert clean["partitions"][0]["dataset"] == "titoli_studio"
    assert clean["partitions"][0]["year"] == 2020
    assert clean["partitions"][0]["objects"] == [
        {
            "path": "conto-annuale/titoli_studio/2020/titoli_studio_2020_clean.parquet",
            "sha256": _sha(clean_payload),
            "bytes": len(clean_payload),
        }
    ]
    assert clean["partitions"][0]["files_count"] == 3  # parquet + metadata + sql
    assert clean["partitions"][0]["metadata_sha256"] is not None
    assert mart["partitions"][0]["objects"][0]["sha256"] == _sha(mart_payload)
    assert len(mart["dataset_tables"]) == 1
    table = mart["dataset_tables"][0]
    assert table["dataset"] == "titoli_studio"
    assert table["metadata_synced"] is True
    assert table["objects"] == [
        {
            "path": "conto-annuale/titoli_studio/mart_trend.parquet",
            "sha256": _sha(trend_payload),
            "bytes": len(trend_payload),
        }
    ]
    assert mart["objects_count"] == 2
    assert mart["bytes_total"] == len(mart_payload) + len(trend_payload)


@pytest.mark.contract
def test_flat_mart_only_salta_clean_senza_errore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(
        out_dir,
        "mart",
        "compose_dataset",
        2024,
        parquet_name="compose_dataset_2024.parquet",
        payload=b"mart",
    )

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="",
        pattern="flat",
    )

    assert code == 0
    assert manifest["layers"]["clean"]["status"] == "skipped_no_data"
    assert manifest["layers"]["mart"]["status"] == "synced"
    assert manifest["sync_ok"] is True
    assert len(commands) == 1
    assert commands[0][-1] == "gs://dataciviclab-mart/"


@pytest.mark.contract
def test_flat_senza_parquet_fallisce_e_scrive_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="flat",
    )

    assert code == 1
    assert manifest["sync_ok"] is False
    assert "nessun parquet" in manifest["error"]
    assert commands == []
    assert manifest["layers"]["clean"]["status"] == "skipped_no_data"
    assert manifest["layers"]["mart"]["status"] == "skipped_no_data"


@pytest.mark.contract
def test_flat_fallimento_layer_registra_parziale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(
        out_dir,
        "clean",
        "demo",
        2020,
        parquet_name="demo.parquet",
        payload=b"clean",
    )
    _make_year(
        out_dir,
        "mart",
        "demo",
        2020,
        parquet_name="demo.parquet",
        payload=b"mart",
    )
    monkeypatch.setenv("FAKE_GSUTIL_FAIL_MATCH", "dataciviclab-clean")

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="flat",
    )

    assert code == 1
    assert manifest["sync_ok"] is False
    assert manifest["layers"]["mart"]["status"] == "synced"
    assert manifest["layers"]["clean"]["status"] == "failed"
    assert "gsutil fallito" in manifest["layers"]["clean"]["error"]
    assert len(commands) == 2  # mart ok, clean tentato e fallito


@pytest.mark.contract
def test_per_dataset_preserva_comandi_e_dataset_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    clean_payload = b"clean"
    mart_payload = b"mart"
    trend_payload = b"trend"
    _make_year(
        out_dir,
        "clean",
        "titoli_studio",
        2020,
        parquet_name="titoli_studio_2020_clean.parquet",
        payload=clean_payload,
    )
    _make_year(
        out_dir,
        "mart",
        "titoli_studio",
        2020,
        parquet_name="titoli_studio_comparti.parquet",
        payload=mart_payload,
    )
    _make_mart_dataset_table(out_dir, "titoli_studio", payload=trend_payload)

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="conto-annuale",
        pattern="per-dataset",
    )

    assert code == 0
    assert manifest["sync_ok"] is True
    assert commands == [
        [
            "-m",
            "rsync",
            "-r",
            f"{out_dir}/clean/titoli_studio/2020/",
            "gs://dataciviclab-clean/conto-annuale/titoli_studio/2020/",
        ],
        [
            "-m",
            "rsync",
            "-r",
            f"{out_dir}/mart/titoli_studio/2020/",
            "gs://dataciviclab-mart/conto-annuale/titoli_studio/2020/",
        ],
        [
            "-m",
            "cp",
            f"{out_dir}/mart/titoli_studio/mart_trend.parquet",
            "gs://dataciviclab-mart/conto-annuale/titoli_studio/",
        ],
    ]
    # Il metadata multi-anno non viene copiato in per-dataset (come prima).
    assert all("metadata.json" not in " ".join(cmd) for cmd in commands)
    mart = manifest["layers"]["mart"]
    assert mart["status"] == "synced"
    assert len(mart["partitions"]) == 1
    assert len(mart["dataset_tables"]) == 1
    table = mart["dataset_tables"][0]
    assert table["metadata_synced"] is False
    assert table["objects"][0]["path"] == "conto-annuale/titoli_studio/mart_trend.parquet"
    assert table["objects"][0]["sha256"] == _sha(trend_payload)


@pytest.mark.contract
def test_per_dataset_mart_solo_anni_senza_tabelle_dataset_e_synced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(out_dir, "clean", "demo", 2020, parquet_name="demo_clean.parquet", payload=b"clean")
    _make_year(out_dir, "mart", "demo", 2020, parquet_name="demo_mart.parquet", payload=b"mart")

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="per-dataset",
    )

    assert code == 0
    assert manifest["layers"]["clean"]["status"] == "synced"
    assert manifest["layers"]["mart"]["status"] == "synced"
    assert len(manifest["layers"]["mart"]["partitions"]) == 1
    assert manifest["layers"]["mart"]["dataset_tables"] == []
    assert len(commands) == 2  # solo rsync dei due anni, nessun cp top-level


@pytest.mark.contract
def test_per_dataset_clean_fallito_non_sincronizza_mart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(out_dir, "clean", "demo", 2020, parquet_name="demo.parquet", payload=b"clean")
    _make_year(out_dir, "mart", "demo", 2020, parquet_name="demo.parquet", payload=b"mart")
    monkeypatch.setenv("FAKE_GSUTIL_FAIL_MATCH", "dataciviclab-clean")

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="",
        pattern="per-dataset",
    )

    assert code == 1
    assert manifest["layers"]["clean"]["status"] == "failed"
    assert manifest["layers"]["mart"]["status"] == "not_run"
    assert len(commands) == 1


@pytest.mark.contract
def test_manifest_hash_dal_file_parquet_non_dal_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    payload = b"contenuto-reale"
    _make_year(out_dir, "clean", "demo", 2020, parquet_name="demo.parquet", payload=payload)
    meta_path = out_dir / "clean" / "demo" / "2020" / "metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["outputs"][0]["sha256"] = "0" * 64
    meta["outputs"][0]["bytes"] = 1
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    code, manifest, _commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="flat",
    )

    assert code == 0
    obj = manifest["layers"]["clean"]["partitions"][0]["objects"][0]
    assert obj["sha256"] == _sha(payload)
    assert obj["bytes"] == len(payload)


@pytest.mark.contract
def test_sync_pattern_non_valido_fallisce_col_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(out_dir, "clean", "demo", 2020, parquet_name="demo.parquet", payload=b"clean")
    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="",
        pattern="boh",
    )
    assert code == 1
    assert manifest["sync_ok"] is False
    assert "sync-pattern non valido" in manifest["error"]
    assert commands == []


def _write_run_record(
    out_dir: Path,
    dataset: str,
    year: int,
    *,
    status: str = "SUCCESS",
    run_id: str = "20261230T090000Z_abcd1234",
    started_at: str = "2026-12-30T09:00:00+00:00",
    validations: dict | None = None,
    layers: dict | None = None,
) -> None:
    path = out_dir / "_runs" / dataset / str(year) / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "dataset": dataset,
        "year": year,
        "run_id": run_id,
        "started_at": started_at,
        "status": status,
        "layers": layers
        or {
            "raw": {"status": "SUCCESS"},
            "clean": {"status": "SUCCESS"},
            "mart": {"status": "SUCCESS"},
        },
        "validations": validations or {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_multiyear_mart(
    out_dir: Path,
    dataset: str,
    *,
    passed: bool,
    files: dict[str, bytes],
    extra_parquet: dict[str, bytes] | None = None,
) -> None:
    dataset_dir = out_dir / "mart" / dataset
    dataset_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for name, payload in files.items():
        (dataset_dir / name).write_bytes(payload)
        outputs.append({"file": name, "sha256": _sha(payload), "bytes": len(payload)})
    for name, payload in (extra_parquet or {}).items():
        (dataset_dir / name).write_bytes(payload)
    metadata = {
        "layer": "mart_multi_year",
        "dataset": dataset,
        "config_hash": "cfg-multi",
        "outputs": outputs,
        "validation": {"passed": passed, "errors_count": 0 if passed else 1},
    }
    (dataset_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")


@pytest.mark.contract
def test_flat_esclude_dataset_fallito_in_mezzo_ai_buoni_e_lascia_senza_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = tmp_path / "out" / "data"
    for year in (2019, 2020, 2021):
        for layer in ("clean", "mart"):
            _make_year(
                out_dir,
                layer,
                "demo",
                year,
                parquet_name=f"demo_{year}.parquet",
                payload=f"{layer}-{year}".encode(),
            )
    _write_run_record(out_dir, "demo", 2019, status="SUCCESS")
    # record vecchio SUCCESS e record nuovo FAILED: vince il piu' recente
    _write_run_record(
        out_dir,
        "demo",
        2020,
        status="SUCCESS",
        run_id="20261230T080000Z_oldold00",
        started_at="2026-12-30T08:00:00+00:00",
    )
    _write_run_record(
        out_dir,
        "demo",
        2020,
        status="FAILED",
        run_id="20261230T090000Z_failed00",
        started_at="2026-12-30T09:00:00+00:00",
    )
    _write_run_record(out_dir, "demo", 2021, status="SUCCESS_WITH_WARNINGS")
    # Dataset senza run record (script fuori toolkit): va pubblicato come oggi.
    _make_year(
        out_dir,
        "clean",
        "script_only",
        2024,
        parquet_name="script.parquet",
        payload=b"script-clean",
    )
    _make_year(
        out_dir,
        "mart",
        "script_only",
        2024,
        parquet_name="script.parquet",
        payload=b"script-mart",
    )

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="flat",
    )

    assert code == 0
    assert manifest["sync_ok"] is True
    assert manifest["excluded"] == [
        {
            "scope": "dataset_year",
            "dataset": "demo",
            "year": 2020,
            "reason": "run record FAILED",
        }
    ]
    assert "escluso demo/2020" in capsys.readouterr().out
    for layer in ("clean", "mart"):
        years = sorted(p["year"] for p in manifest["layers"][layer]["partitions"])
        assert years == [2019, 2021, 2024]
        assert all(p["dataset"] != "demo" or p["year"] != 2020 for p in manifest["layers"][layer]["partitions"])
    # Nessuna directory di staging lasciata in out/
    assert not list((tmp_path / "out").glob(".dcl-sync-*"))
    assert [cmd[-1] for cmd in commands] == [
        "gs://dataciviclab-mart/repo/",
        "gs://dataciviclab-clean/repo/",
    ]


@pytest.mark.contract
def test_flat_esclude_multiyear_non_valido_ma_tiene_output_fuori_toolkit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(out_dir, "clean", "multi", 2020, parquet_name="clean.parquet", payload=b"clean")
    _make_year(out_dir, "mart", "multi", 2020, parquet_name="mart.parquet", payload=b"mart")
    _write_run_record(out_dir, "multi", 2020, status="SUCCESS")
    _make_multiyear_mart(
        out_dir,
        "multi",
        passed=False,
        files={"mart_trend.parquet": b"trend-invalid"},
        extra_parquet={"custom.parquet": b"custom-extra"},
    )

    code, manifest, _commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="flat",
    )

    assert code == 0
    mart = manifest["layers"]["mart"]
    assert [p["year"] for p in mart["partitions"]] == [2020]
    tables = mart["dataset_tables"]
    assert len(tables) == 1
    assert [obj["path"].rsplit("/", 1)[-1] for obj in tables[0]["objects"]] == ["custom.parquet"]
    assert mart["dataset_tables"][0]["metadata_sha256"] is None
    assert any(
        ex["scope"] == "mart_multi_year"
        and ex["dataset"] == "multi"
        and "mart_trend.parquet" in ex["files"]
        for ex in manifest["excluded"]
    )


@pytest.mark.contract
def test_per_dataset_esclude_unita_fallita_e_multiyear_non_valido(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "out" / "data"
    for dataset, year, status in (("buono", 2020, "SUCCESS"), ("fallito", 2020, "FAILED"), ("buono", 2021, "SUCCESS")):
        for layer in ("clean", "mart"):
            _make_year(out_dir, layer, dataset, year, parquet_name="data.parquet", payload=b"x")
        _write_run_record(out_dir, dataset, year, status=status)
    # anche un record SUCCESS ma con validazione fallita va escluso
    _make_year(out_dir, "clean", "validfail", 2020, parquet_name="data.parquet", payload=b"x")
    _make_year(out_dir, "mart", "validfail", 2020, parquet_name="data.parquet", payload=b"x")
    _write_run_record(
        out_dir,
        "validfail",
        2020,
        status="SUCCESS",
        validations={"mart": {"passed": False, "errors_count": 1}},
    )
    _make_multiyear_mart(
        out_dir,
        "buono",
        passed=False,
        files={"trend.parquet": b"trend-invalid"},
        extra_parquet={"extra.parquet": b"extra-ok"},
    )

    code, manifest, commands = _run(
        tmp_path,
        monkeypatch,
        prefix="repo",
        pattern="per-dataset",
    )

    assert code == 0
    assert manifest["sync_ok"] is True
    clean_years = [(p["dataset"], p["year"]) for p in manifest["layers"]["clean"]["partitions"]]
    mart_years = [(p["dataset"], p["year"]) for p in manifest["layers"]["mart"]["partitions"]]
    expected = [("buono", 2020), ("buono", 2021)]
    assert clean_years == expected
    assert mart_years == expected
    assert {ex["dataset"] for ex in manifest["excluded"] if ex["scope"] == "dataset_year"} == {
        "fallito",
        "validfail",
    }
    # Il cp top-level copia solo extra.parquet, non trend.parquet
    cp_calls = [cmd for cmd in commands if "-m" in cmd and "cp" in cmd]
    assert len(cp_calls) == 1
    assert cp_calls[0][2].endswith("extra.parquet")
    assert cp_calls[0][3] == "gs://dataciviclab-mart/repo/buono/"
    tables = manifest["layers"]["mart"]["dataset_tables"]
    assert [o["path"].rsplit("/", 1)[-1] for o in tables[0]["objects"]] == ["extra.parquet"]
    # Le rsync eseguite sono solo per le unita' non escluse
    rsync_dests = [cmd[-1] for cmd in commands if "rsync" in cmd]
    assert rsync_dests == [
        "gs://dataciviclab-clean/repo/buono/2020/",
        "gs://dataciviclab-clean/repo/buono/2021/",
        "gs://dataciviclab-mart/repo/buono/2020/",
        "gs://dataciviclab-mart/repo/buono/2021/",
    ]


@pytest.mark.contract
def test_multiyear_interrotto_senza_metadata_escluso_in_flat_e_per_dataset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for pattern in ("flat", "per-dataset"):
        root = tmp_path / pattern
        root.mkdir()
        out_dir = root / "out" / "data"
        _make_year(out_dir, "clean", "demo", 2020, parquet_name="clean.parquet", payload=b"clean")
        _make_year(out_dir, "mart", "demo", 2020, parquet_name="mart.parquet", payload=b"mart")
        _write_run_record(out_dir, "demo", 2020, status="SUCCESS")
        multi_dir = out_dir / "mart" / "demo"
        (multi_dir / "prima.parquet").write_bytes(b"interrupted-1")
        (multi_dir / "seconda.parquet").write_bytes(b"interrupted-2")
        run_dir = multi_dir / "_run"
        run_dir.mkdir()
        (run_dir / "01_prima.sql").write_text("SELECT 1;", encoding="utf-8")

        code, manifest, commands = _run(root, monkeypatch, prefix="repo", pattern=pattern)

        assert code == 0, pattern
        assert manifest["sync_ok"] is True
        multi_ex = [ex for ex in manifest["excluded"] if ex["scope"] == "mart_multi_year"]
        assert len(multi_ex) == 1
        assert multi_ex[0]["dataset"] == "demo"
        assert "interrotto" in multi_ex[0]["reason"]
        assert multi_ex[0]["files"] == ["prima.parquet", "seconda.parquet"]
        assert manifest["layers"]["mart"]["dataset_tables"] == []
        # Gli anni singoli restano pubblicati
        assert [p["year"] for p in manifest["layers"]["mart"]["partitions"]] == [2020]
        if pattern == "per-dataset":
            assert not any("cp" in cmd[:3] for cmd in commands)


@pytest.mark.contract
def test_run_record_corrotto_avvisa_e_non_esclude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = tmp_path / "out" / "data"
    _make_year(out_dir, "clean", "demo", 2020, parquet_name="clean.parquet", payload=b"clean")
    _make_year(out_dir, "mart", "demo", 2020, parquet_name="mart.parquet", payload=b"mart")
    bad = out_dir / "_runs" / "demo" / "2020" / "broken.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not-json", encoding="utf-8")

    code, manifest, _commands = _run(tmp_path, monkeypatch, prefix="repo", pattern="flat")

    assert code == 0
    assert manifest["excluded"] == []
    assert [p["year"] for p in manifest["layers"]["clean"]["partitions"]] == [2020]
    out = capsys.readouterr().out
    assert "::warning::sync-gcs: run record non leggibile" in out
    assert str(bad) in out


@pytest.mark.contract
def test_flat_solo_run_record_fallito_senza_parquet_fallisce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "out" / "data"
    _write_run_record(out_dir, "ds", 2026, status="FAILED")

    code, manifest, commands = _run(tmp_path, monkeypatch, prefix="repo", pattern="flat")

    assert code == 1
    assert manifest["sync_ok"] is False
    assert "nessun parquet" in manifest["error"]
    assert commands == []
    assert manifest["excluded"] == [
        {
            "scope": "dataset_year",
            "dataset": "ds",
            "year": 2026,
            "reason": "run record FAILED",
        }
    ]
