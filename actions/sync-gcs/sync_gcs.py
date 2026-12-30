#!/usr/bin/env python3
"""Sync clean/mart su GCS e scrive il manifest di pubblicazione.

Estrae il comportamento degli step inline ``Sync to GCS (flat)`` e
``Sync to GCS (per-dataset)`` di ``pipeline-reusable.yml`` senza cambiare
bucket, comandi, log o condizioni di skip. In piu' produce un manifest JSON
(letto poi da ``archive-raw-runs``) con cosa e' stato confermato pubblicato.

Solo stdlib: l'action viene eseguita con il Python del runner e chiama
``gsutil`` (gia' autenticato dagli step WIF del workflow).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = 1
SUCCESS_RUN_STATUSES = {"SUCCESS", "SUCCESS_WITH_WARNINGS"}


class SyncError(RuntimeError):
    """Errore durante il sync: il manifest viene comunque scritto."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _join_path(*parts: str) -> str:
    cleaned = [part.strip("/") for part in parts if part and part.strip("/")]
    return "/".join(cleaned)


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _parquet_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(path for path in root.rglob("*.parquet") if path.is_file())


def _files_count(root: Path) -> int:
    if not root.is_dir():
        return 0
    return sum(1 for path in root.rglob("*") if path.is_file())


def _objects_for_dir(
    local_dir: Path,
    *,
    prefix: str,
    dataset: str,
    year: str | None,
    recurse: bool,
    exclude_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    if recurse:
        parquets = sorted(path for path in local_dir.rglob("*.parquet") if path.is_file())
    else:
        parquets = sorted(path for path in local_dir.glob("*.parquet") if path.is_file())
    excluded = exclude_names or set()

    objects: list[dict[str, Any]] = []
    for parquet in parquets:
        rel = parquet.relative_to(local_dir).as_posix()
        if parquet.name in excluded or rel in excluded:
            continue
        # Hash del file che finisce davvero sul bucket, non solo del metadata.
        sha = _sha256_file(parquet)
        size = parquet.stat().st_size
        parts = [prefix, dataset]
        if year is not None:
            parts.append(year)
        parts.append(rel)
        objects.append({"path": _join_path(*parts), "sha256": sha, "bytes": size})
    return objects


def _partition_entry(
    *,
    prefix: str,
    dataset: str,
    year: str,
    local_dir: Path,
    metadata_synced: bool = True,
) -> dict[str, Any]:
    meta_path = local_dir / "metadata.json"
    meta = _load_json(meta_path) if meta_path.is_file() else {}
    year_value: int | str = int(year) if str(year).isdigit() else year
    objects = _objects_for_dir(
        local_dir,
        prefix=prefix,
        dataset=dataset,
        year=str(year),
        recurse=True,
    )
    entry: dict[str, Any] = {
        "dataset": dataset,
        "year": year_value,
        "path": _join_path(prefix, dataset, str(year)),
        "objects": objects,
        "files_count": _files_count(local_dir),
        "metadata_synced": metadata_synced,
        "metadata_sha256": _sha256_file(meta_path) if metadata_synced and meta_path.is_file() else None,
        "run_id": meta.get("run_id"),
        "config_hash": meta.get("config_hash"),
        "max_date": None,
    }
    if not metadata_synced and meta_path.is_file():
        entry["local_metadata_sha256"] = _sha256_file(meta_path)
    return entry


def _dataset_tables_entry(
    *,
    prefix: str,
    dataset: str,
    local_dir: Path,
    metadata_synced: bool,
    require_parquet: bool,
    exclude_files: set[str] | None = None,
) -> dict[str, Any] | None:
    meta_path = local_dir / "metadata.json"
    meta = _load_json(meta_path) if meta_path.is_file() else {}
    objects = _objects_for_dir(
        local_dir,
        prefix=prefix,
        dataset=dataset,
        year=None,
        recurse=False,
        exclude_names=exclude_files,
    )
    if require_parquet and not objects:
        return None
    if not require_parquet and not objects and not meta_path.is_file():
        return None
    entry: dict[str, Any] = {
        "dataset": dataset,
        "path": _join_path(prefix, dataset),
        "objects": objects,
        "metadata_synced": metadata_synced,
        "metadata_sha256": _sha256_file(meta_path) if metadata_synced and meta_path.is_file() else None,
        "run_id": meta.get("run_id"),
        "config_hash": meta.get("config_hash"),
    }
    if not metadata_synced and meta_path.is_file():
        entry["local_metadata_sha256"] = _sha256_file(meta_path)
    return entry


def _latest_run_records(out_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Ultimo run record per dataset-anno (per started_at, poi mtime)."""
    runs_dir = out_dir / "_runs"
    if not runs_dir.is_dir():
        return {}
    latest: dict[tuple[str, str], tuple[tuple[str, float, str], dict[str, Any]]] = {}
    for path in sorted(runs_dir.glob("*/*/*.json")):
        if not path.is_file():
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"::warning::sync-gcs: run record non leggibile ignorato: {path}: {exc}")
            continue
        if not isinstance(rec, dict) or not rec:
            print(f"::warning::sync-gcs: run record vuoto/non oggetto ignorato: {path}")
            continue
        dataset = str(rec.get("dataset") or path.parent.parent.name)
        year = str(rec.get("year") or path.parent.name)
        started = str(rec.get("started_at") or "")
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        rank = (started, mtime, path.name)
        key = (dataset, year)
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, rec)
    return {key: value[1] for key, value in latest.items()}


def _validation_failure(rec: dict[str, Any]) -> str | None:
    validations = rec.get("validations")
    if isinstance(validations, dict):
        for layer, info in validations.items():
            if isinstance(info, dict) and info.get("passed") is False:
                return f"validazione {layer} fallita"
    layers = rec.get("layers")
    if isinstance(layers, dict):
        for layer, info in layers.items():
            if isinstance(info, dict) and str(info.get("status")) in {"FAILED", "ABORTED"}:
                return f"layer {layer} {info.get('status')}"
    return None


def _excluded_units(out_dir: Path) -> dict[tuple[str, str], str]:
    excluded: dict[tuple[str, str], str] = {}
    for key, rec in _latest_run_records(out_dir).items():
        status = str(rec.get("status") or "")
        if status not in SUCCESS_RUN_STATUSES:
            excluded[key] = f"run record {status or 'sconosciuto'}"
            continue
        reason = _validation_failure(rec)
        if reason:
            excluded[key] = reason
    return excluded


def _excluded_multiyear_mart(out_dir: Path) -> dict[str, dict[str, Any]]:
    """File flat del mart multi-anno da escludere (validazione fallita o interrotto)."""
    result: dict[str, dict[str, Any]] = {}
    mart_dir = out_dir / "mart"
    if not mart_dir.is_dir():
        return result
    for dataset_dir in sorted((p for p in mart_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
        meta_path = dataset_dir / "metadata.json"
        if not meta_path.is_file():
            # Il toolkit crea mart/<ds>/_run prima dei parquet multi-anno e
            # scrive metadata.json solo a validazione conclusa: _run senza
            # metadata = mart interrotto, mai validato.
            names = {p.name for p in dataset_dir.glob("*.parquet") if p.is_file()}
            if names and (dataset_dir / "_run").is_dir():
                result[dataset_dir.name] = {
                    "files": names,
                    "reason": "mart multi-anno interrotto (_run senza metadata.json)",
                }
            continue
        meta = _load_json(meta_path)
        if meta.get("layer") != "mart_multi_year":
            continue
        validation = meta.get("validation")
        if not isinstance(validation, dict) or validation.get("passed") is not False:
            continue
        names = {"metadata.json"}
        outputs = meta.get("outputs")
        if isinstance(outputs, list):
            for item in outputs:
                if isinstance(item, dict) and isinstance(item.get("file"), str):
                    names.add(Path(item["file"]).name)
        output_paths = meta.get("output_paths")
        if isinstance(output_paths, list):
            for item in output_paths:
                if isinstance(item, str):
                    names.add(Path(item).name)
        result[dataset_dir.name] = {"files": names, "reason": "validation.passed=false"}
    return result


def _record_exclusions(
    manifest: dict[str, Any],
    excluded_units: dict[tuple[str, str], str],
    excluded_multi: dict[str, dict[str, Any]],
) -> None:
    entries: list[dict[str, Any]] = []
    for (dataset, year), reason in sorted(excluded_units.items()):
        entries.append(
            {
                "scope": "dataset_year",
                "dataset": dataset,
                "year": int(year) if str(year).isdigit() else year,
                "reason": reason,
            }
        )
        print(
            f"::notice::sync-gcs: escluso {dataset}/{year} ({reason}) — "
            "resta online la versione precedente"
        )
    for dataset, info in sorted(excluded_multi.items()):
        files = info["files"]
        reason = info["reason"]
        entries.append(
            {
                "scope": "mart_multi_year",
                "dataset": dataset,
                "year": None,
                "reason": reason,
                "files": sorted(files),
            }
        )
        print(
            f"::notice::sync-gcs: escluso mart multi-anno {dataset} ({reason}; "
            f"{', '.join(sorted(files))}) — resta online la versione precedente"
        )
    manifest["excluded"] = entries


def _link_or_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def _copy_tree_links(src: Path, dest: Path) -> None:
    for root, _dirs, files in os.walk(src):
        root_path = Path(root)
        rel = root_path.relative_to(src)
        target_dir = dest / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            _link_or_copy(root_path / name, target_dir / name)


def _stage_flat_layer(
    layer_dir: Path,
    *,
    layer_key: str,
    out_dir: Path,
    excluded_units: dict[tuple[str, str], str],
    excluded_multi: dict[str, dict[str, Any]],
) -> tuple[Path, Path | None]:
    present_units = {
        (dataset, year)
        for (dataset, year) in excluded_units
        if (layer_dir / dataset / year).is_dir()
    }
    present_multi: dict[str, set[str]] = {}
    if layer_key == "mart":
        for dataset, info in excluded_multi.items():
            names = info["files"]
            dataset_dir = layer_dir / dataset
            if dataset_dir.is_dir() and any((dataset_dir / name).exists() for name in names):
                present_multi[dataset] = names
    if not present_units and not present_multi:
        return layer_dir, None

    parent = out_dir.parent if out_dir.parent.is_dir() else None
    stage_root = Path(
        tempfile.mkdtemp(
            prefix=f".dcl-sync-{layer_key}-",
            dir=str(parent) if parent is not None else None,
        )
    )
    stage_layer = stage_root / layer_key
    stage_layer.mkdir(parents=True, exist_ok=True)
    for entry in sorted(layer_dir.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            _link_or_copy(entry, stage_layer / entry.name)
            continue
        if not entry.is_dir():
            continue
        dataset = entry.name
        dataset_stage = stage_layer / dataset
        for child in sorted(entry.iterdir(), key=lambda p: p.name):
            if child.is_dir():
                if (dataset, child.name) in present_units:
                    continue
                if layer_key == "mart" and dataset in present_multi and child.name == "_run":
                    continue
                _copy_tree_links(child, dataset_stage / child.name)
            elif child.is_file():
                if layer_key == "mart" and dataset in present_multi and child.name in present_multi[dataset]:
                    continue
                _link_or_copy(child, dataset_stage / child.name)
    return stage_layer, stage_root


def _run_gsutil(gsutil: str, args: list[str]) -> None:
    command = [gsutil, *args]
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError as exc:
        raise SyncError(f"gsutil non trovato: {gsutil}") from exc
    except subprocess.CalledProcessError as exc:
        raise SyncError(f"gsutil fallito (exit {exc.returncode}): {' '.join(command)}") from exc


def _empty_layer() -> dict[str, Any]:
    return {
        "status": "not_run",
        "error": None,
        "partitions": [],
        "dataset_tables": [],
        "objects_count": 0,
        "bytes_total": 0,
    }


def _refresh_counts(layer: dict[str, Any]) -> None:
    objects = [obj for part in layer.get("partitions", []) for obj in part.get("objects", [])]
    objects += [obj for table in layer.get("dataset_tables", []) for obj in table.get("objects", [])]
    layer["objects_count"] = len(objects)
    layer["bytes_total"] = sum(int(obj.get("bytes") or 0) for obj in objects)


def _collect_flat_layer(
    layer: dict[str, Any],
    *,
    local_dir: Path,
    prefix: str,
) -> None:
    if not local_dir.is_dir():
        return
    for dataset_dir in sorted((p for p in local_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
        dataset = dataset_dir.name
        for child in sorted((p for p in dataset_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            if not child.name.isdigit():
                continue
            layer["partitions"].append(
                _partition_entry(
                    prefix=prefix,
                    dataset=dataset,
                    year=child.name,
                    local_dir=child,
                    metadata_synced=True,
                )
            )
        top_files = [p for p in dataset_dir.iterdir() if p.is_file()]
        if top_files:
            entry = _dataset_tables_entry(
                prefix=prefix,
                dataset=dataset,
                local_dir=dataset_dir,
                metadata_synced=True,
                require_parquet=False,
            )
            if entry is not None:
                layer["dataset_tables"].append(entry)


def _sync_flat(
    manifest: dict[str, Any],
    *,
    out_dir: Path,
    prefix: str,
    gsutil: str,
    clean_bucket: str,
    mart_bucket: str,
    excluded_units: dict[tuple[str, str], str],
    excluded_multi: dict[str, dict[str, Any]],
) -> None:
    seg = f"{prefix}/" if prefix else ""
    synced = 0
    for layer_key in ("mart", "clean"):
        layer = manifest["layers"][layer_key]
        layer_dir = out_dir / layer_key
        if not _parquet_files(layer_dir):
            print(f"::notice::{layer_key}: nessun parquet in out/ (run senza quel layer) — skip")
            layer["status"] = "skipped_no_data"
            continue
        source_dir, stage_root = _stage_flat_layer(
            layer_dir,
            layer_key=layer_key,
            out_dir=out_dir,
            excluded_units=excluded_units,
            excluded_multi=excluded_multi,
        )
        try:
            if not _parquet_files(source_dir):
                layer["status"] = "skipped_excluded"
                print(f"::notice::{layer_key}: tutti i parquet esclusi — nessun upload")
                continue
            layer["status"] = "started"
            bucket = mart_bucket if layer_key == "mart" else clean_bucket
            destination = f"gs://{bucket}/{seg}"
            try:
                _run_gsutil(gsutil, ["-m", "rsync", "-r", f"{source_dir}/", destination])
            except SyncError as exc:
                layer["status"] = "failed"
                layer["error"] = str(exc)
                raise
            synced += 1
            layer["status"] = "synced"
            print(f"✅ Synced {layer_key} → gs://{bucket}/{seg}")
            _collect_flat_layer(layer, local_dir=source_dir, prefix=prefix)
        finally:
            if stage_root is not None:
                shutil.rmtree(stage_root, ignore_errors=True)
    if synced == 0 and not any(_parquet_files(out_dir / key) for key in ("mart", "clean")):
        raise SyncError("nessun parquet da sincronizzare in out/data/ (né mart né clean)")


def _sync_per_dataset(
    manifest: dict[str, Any],
    *,
    out_dir: Path,
    prefix: str,
    gsutil: str,
    clean_bucket: str,
    mart_bucket: str,
    excluded_units: dict[tuple[str, str], str],
    excluded_multi: dict[str, dict[str, Any]],
) -> None:
    seg = f"{prefix}/" if prefix else ""

    clean_layer = manifest["layers"]["clean"]
    clean_dir = out_dir / "clean"
    clean_entries = 0
    clean_excluded_present = False
    if clean_dir.is_dir():
        for slug_dir in sorted((p for p in clean_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            slug = slug_dir.name
            slug_synced = 0
            for year_dir in sorted((p for p in slug_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                year = year_dir.name
                if not year.isdigit():
                    continue
                if (slug, year) in excluded_units:
                    clean_excluded_present = True
                    continue
                destination = f"gs://{clean_bucket}/{seg}{slug}/{year}/"
                try:
                    _run_gsutil(gsutil, ["-m", "rsync", "-r", f"{year_dir}/", destination])
                except SyncError as exc:
                    clean_layer["status"] = "failed"
                    clean_layer["error"] = str(exc)
                    raise
                clean_layer["partitions"].append(
                    _partition_entry(
                        prefix=prefix,
                        dataset=slug,
                        year=year,
                        local_dir=year_dir,
                        metadata_synced=True,
                    )
                )
                clean_entries += 1
                slug_synced += 1
            if slug_synced:
                print(f"✅ {slug} clean synced")
        if clean_entries > 0:
            clean_layer["status"] = "synced"
        elif clean_excluded_present:
            clean_layer["status"] = "skipped_excluded"
        else:
            clean_layer["status"] = "skipped_no_data"
    else:
        clean_layer["status"] = "skipped_no_data"

    mart_layer = manifest["layers"]["mart"]
    mart_dir = out_dir / "mart"
    mart_commands = 0
    mart_excluded_present = False
    if mart_dir.is_dir():
        for slug_dir in sorted((p for p in mart_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            slug = slug_dir.name
            slug_synced = 0
            for year_dir in sorted((p for p in slug_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                year = year_dir.name
                if not year.isdigit():
                    continue
                if (slug, year) in excluded_units:
                    mart_excluded_present = True
                    continue
                destination = f"gs://{mart_bucket}/{seg}{slug}/{year}/"
                try:
                    _run_gsutil(gsutil, ["-m", "rsync", "-r", f"{year_dir}/", destination])
                except SyncError as exc:
                    mart_layer["status"] = "failed"
                    mart_layer["error"] = str(exc)
                    raise
                mart_layer["partitions"].append(
                    _partition_entry(
                        prefix=prefix,
                        dataset=slug,
                        year=year,
                        local_dir=year_dir,
                        metadata_synced=True,
                    )
                )
                mart_commands += 1
                slug_synced += 1
            excluded_files = set(excluded_multi.get(slug, {}).get("files", set()))
            all_top_parquets = sorted(path for path in slug_dir.glob("*.parquet") if path.is_file())
            top_parquets = [path for path in all_top_parquets if path.name not in excluded_files]
            if len(top_parquets) != len(all_top_parquets):
                mart_excluded_present = True
            if top_parquets:
                destination = f"gs://{mart_bucket}/{seg}{slug}/"
                try:
                    _run_gsutil(
                        gsutil,
                        ["-m", "cp", *[str(path) for path in top_parquets], destination],
                    )
                except SyncError as exc:
                    mart_layer["status"] = "failed"
                    mart_layer["error"] = str(exc)
                    raise
                mart_commands += 1
                slug_synced += 1
                entry = _dataset_tables_entry(
                    prefix=prefix,
                    dataset=slug,
                    local_dir=slug_dir,
                    metadata_synced=False,
                    require_parquet=True,
                    exclude_files=excluded_files,
                )
                if entry is not None:
                    mart_layer["dataset_tables"].append(entry)
            if slug_synced:
                print(f"✅ {slug} mart synced")
        if mart_commands > 0:
            mart_layer["status"] = "synced"
        elif mart_excluded_present:
            mart_layer["status"] = "skipped_excluded"
        else:
            mart_layer["status"] = "skipped_no_data"
    else:
        mart_layer["status"] = "skipped_no_data"

    # Stessa regola dello step storico: se non c'e' nessun parquet in
    # out/data il run non ha prodotto nulla ed e' rosso.
    if not any(out_dir.rglob("*.parquet")):
        raise SyncError("nessun parquet da sincronizzare in out/data/ (né mart né clean)")


def run_sync(
    *,
    prefix: str,
    pattern: str,
    out_dir: Path,
    manifest_path: Path,
    clean_bucket: str = "dataciviclab-clean",
    mart_bucket: str = "dataciviclab-mart",
    gsutil: str = "gsutil",
) -> int:
    prefix = prefix.strip("/")
    manifest: dict[str, Any] = {
        "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "prefix": prefix,
        "sync_pattern": pattern,
        "sync_ok": False,
        "error": None,
        "excluded": [],
        "layers": {"clean": _empty_layer(), "mart": _empty_layer()},
    }
    exit_code = 0
    try:
        if pattern in {"flat", "per-dataset"}:
            excluded_units = _excluded_units(out_dir)
            excluded_multi = _excluded_multiyear_mart(out_dir)
            _record_exclusions(manifest, excluded_units, excluded_multi)
        if pattern == "flat":
            _sync_flat(
                manifest,
                out_dir=out_dir,
                prefix=prefix,
                gsutil=gsutil,
                clean_bucket=clean_bucket,
                mart_bucket=mart_bucket,
                excluded_units=excluded_units,
                excluded_multi=excluded_multi,
            )
        elif pattern == "per-dataset":
            _sync_per_dataset(
                manifest,
                out_dir=out_dir,
                prefix=prefix,
                gsutil=gsutil,
                clean_bucket=clean_bucket,
                mart_bucket=mart_bucket,
                excluded_units=excluded_units,
                excluded_multi=excluded_multi,
            )
        else:
            raise SyncError(f"sync-pattern non valido: {pattern!r} (usa flat o per-dataset)")
    except SyncError as exc:
        manifest["error"] = str(exc)
        print(f"::error::{exc}")
        exit_code = 1
    except Exception as exc:  # pragma: no cover - difesa: il manifest va comunque scritto
        manifest["error"] = f"errore inatteso: {exc}"
        print(f"::error::{manifest['error']}")
        exit_code = 1
    finally:
        for layer in manifest["layers"].values():
            _refresh_counts(layer)
        manifest["generated_at"] = _now_iso()
        manifest["sync_ok"] = exit_code == 0
        _write_manifest(manifest_path, manifest)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--pattern", required=True)
    parser.add_argument("--out-dir", default="out/data")
    parser.add_argument("--manifest-path", required=True)
    parser.add_argument("--clean-bucket", default="dataciviclab-clean")
    parser.add_argument("--mart-bucket", default="dataciviclab-mart")
    parser.add_argument("--gsutil", default="gsutil")
    args = parser.parse_args(argv)
    return run_sync(
        prefix=args.prefix,
        pattern=args.pattern,
        out_dir=Path(args.out_dir),
        manifest_path=Path(args.manifest_path),
        clean_bucket=args.clean_bucket,
        mart_bucket=args.mart_bucket,
        gsutil=args.gsutil,
    )


if __name__ == "__main__":
    sys.exit(main())
