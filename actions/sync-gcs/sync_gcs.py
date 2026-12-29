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
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = 1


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
    outputs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if recurse:
        parquets = sorted(path for path in local_dir.rglob("*.parquet") if path.is_file())
    else:
        parquets = sorted(path for path in local_dir.glob("*.parquet") if path.is_file())

    by_rel: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for out in outputs:
        if not isinstance(out, dict):
            continue
        fname = out.get("file")
        if not isinstance(fname, str) or not fname:
            continue
        by_rel[fname] = out
        by_name[Path(fname).name] = out

    objects: list[dict[str, Any]] = []
    for parquet in parquets:
        rel = parquet.relative_to(local_dir).as_posix()
        out = by_rel.get(rel) or by_name.get(parquet.name)
        if out and out.get("sha256"):
            sha = str(out["sha256"])
            size = int(out.get("bytes", parquet.stat().st_size))
        else:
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
    outputs = meta.get("outputs") if isinstance(meta.get("outputs"), list) else []
    year_value: int | str = int(year) if str(year).isdigit() else year
    objects = _objects_for_dir(
        local_dir,
        prefix=prefix,
        dataset=dataset,
        year=str(year),
        recurse=True,
        outputs=outputs,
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
) -> dict[str, Any] | None:
    meta_path = local_dir / "metadata.json"
    meta = _load_json(meta_path) if meta_path.is_file() else {}
    outputs = meta.get("outputs") if isinstance(meta.get("outputs"), list) else []
    objects = _objects_for_dir(
        local_dir,
        prefix=prefix,
        dataset=dataset,
        year=None,
        recurse=False,
        outputs=outputs,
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
        layer["status"] = "started"
        bucket = mart_bucket if layer_key == "mart" else clean_bucket
        destination = f"gs://{bucket}/{seg}"
        try:
            _run_gsutil(gsutil, ["-m", "rsync", "-r", f"{layer_dir}/", destination])
        except SyncError as exc:
            layer["status"] = "failed"
            layer["error"] = str(exc)
            raise
        synced += 1
        layer["status"] = "synced"
        print(f"✅ Synced {layer_key} → gs://{bucket}/{seg}")
        _collect_flat_layer(layer, local_dir=layer_dir, prefix=prefix)
    if synced == 0:
        raise SyncError("nessun parquet da sincronizzare in out/data/ (né mart né clean)")


def _sync_per_dataset(
    manifest: dict[str, Any],
    *,
    out_dir: Path,
    prefix: str,
    gsutil: str,
    clean_bucket: str,
    mart_bucket: str,
) -> None:
    seg = f"{prefix}/" if prefix else ""

    clean_layer = manifest["layers"]["clean"]
    clean_dir = out_dir / "clean"
    clean_entries = 0
    if clean_dir.is_dir():
        for slug_dir in sorted((p for p in clean_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            slug = slug_dir.name
            for year_dir in sorted((p for p in slug_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                year = year_dir.name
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
            print(f"✅ {slug} clean synced")
        if clean_entries > 0:
            clean_layer["status"] = "synced"
        else:
            clean_layer["status"] = "skipped_no_data"
    else:
        clean_layer["status"] = "skipped_no_data"

    mart_layer = manifest["layers"]["mart"]
    mart_dir = out_dir / "mart"
    mart_commands = 0
    if mart_dir.is_dir():
        for slug_dir in sorted((p for p in mart_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            slug = slug_dir.name
            for year_dir in sorted((p for p in slug_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                year = year_dir.name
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
            top_parquets = sorted(path for path in slug_dir.glob("*.parquet") if path.is_file())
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
                entry = _dataset_tables_entry(
                    prefix=prefix,
                    dataset=slug,
                    local_dir=slug_dir,
                    metadata_synced=False,
                    require_parquet=True,
                )
                if entry is not None:
                    mart_layer["dataset_tables"].append(entry)
            print(f"✅ {slug} mart synced")
        mart_layer["status"] = "synced" if mart_commands > 0 else "skipped_no_data"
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
        "layers": {"clean": _empty_layer(), "mart": _empty_layer()},
    }
    exit_code = 0
    try:
        if pattern == "flat":
            _sync_flat(
                manifest,
                out_dir=out_dir,
                prefix=prefix,
                gsutil=gsutil,
                clean_bucket=clean_bucket,
                mart_bucket=mart_bucket,
            )
        elif pattern == "per-dataset":
            _sync_per_dataset(
                manifest,
                out_dir=out_dir,
                prefix=prefix,
                gsutil=gsutil,
                clean_bucket=clean_bucket,
                mart_bucket=mart_bucket,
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
