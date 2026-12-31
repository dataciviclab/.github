#!/usr/bin/env python3
"""Archivia su GCS i JSON RAW latest e i run record arricchiti.

Due modalita':

- ``snapshot`` (prima del run): registra i file gia' presenti in ``out/data``
  (path dei run record + hash dei JSON raw) perche' a fine run si archivino
  solo gli artefatti prodotti da questa esecuzione (anche su runner persistenti).
- ``archive`` (dopo sync/registry): legge lo snapshot e il manifest prodotto da
  ``sync-gcs``, sanifica e carica i JSON raw latest su ``dataciviclab-raw`` e i
  run record arricchiti su ``dataciviclab-runs`` (con ``ifGenerationMatch=0``
  via API Storage JSON diretta), poi carica il riassunto della run GitHub.

Solo stdlib. Usa ``gcloud auth print-access-token`` (gia' autenticato
dall'action con WIF/SA dedicato) e poi l'API Storage JSON: ``gcloud storage cp``
richiederebbe permessi di lettura sul bucket incompatibili con ``objectCreator``.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_GCS_API_BASE = "https://storage.googleapis.com"

ARCHIVE_SCHEMA_VERSION = 1
SANITIZER_VERSION = 1

_SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"authorization|cookie|credential|private[_-]?key|client[_-]?secret)"
)
_SENSITIVE_PARAM_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"subscription[_-]?key|security[_-]?token|"
    r"credential|signature|^sig$|^appid$|^expires$|^auth$|^authorization$|^key$|"
    r"^x-goog-signature$|^x-goog-credential$|"
    r"^x-amz-signature$|^x-amz-credential$|^x-amz-security-token$)"
)
_SENSITIVE_PARAM_NAMES = (
    r"(?:access_token|client_secret|refresh_token|id_token|"
    r"subscription[_-]?key|security[_-]?token|"
    r"token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"credential|signature|sig|expires|auth|authorization|key|"
    r"x-goog-signature|x-goog-credential|x-amz-signature|"
    r"x-amz-credential|x-amz-security-token)"
)
_JSON_SECRET_NAMES = (
    r"(?:access_token|client_secret|refresh_token|id_token|private[_-]?key|"
    r"client[_-]?secret|api[_-]?key|access[_-]?key|subscription[_-]?key|"
    r"security[_-]?token|token|secret|password|passwd|credential|signature|"
    r"sig|expires|authorization|auth|"
    r"x-goog-signature|x-goog-credential|x-amz-signature|"
    r"x-amz-credential|x-amz-security-token)"
)
_FREETEXT_SECRET_NAMES = (
    r"(?:access_token|client_secret|refresh_token|id_token|private[_-]?key|"
    r"client[_-]?secret|api[_-]?key|access[_-]?key|subscription[_-]?key|"
    r"security[_-]?token|token|secret|password|passwd|"
    r"credential|signature|sig|authorization|auth|"
    r"x-goog-signature|x-goog-credential|x-amz-signature|"
    r"x-amz-credential|x-amz-security-token)"
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_QUERY_PAIR_RE = re.compile(r"([?&])([^=&#\s\"'<>]+)=([^&#\s\"'<>]*)")
_ENCODED_QUERY_PAIR_RE = re.compile(
    r"(?i)(%3F|%26)([A-Za-z0-9_.%-]+?)(%3D)((?:(?!%26|%3F)[^\s\"'<>])*)"
)
_FREETEXT_SECRET_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])({_FREETEXT_SECRET_NAMES})([ \t]*[=:][ \t]*)"
    r"(?:([\"'])([^\r\n\"']*?)\3|([^\s\"'<>;,&]+))"
)
_JSON_SECRET_PAIR_RE = re.compile(
    rf"(?i)(?P<q>\\*[\"'])(?P<k>(?:[A-Za-z0-9_\-]*[_\-])?{_JSON_SECRET_NAMES}|key)(?P=q)"
    r"(?P<s>[ \t]*:[ \t]*)(?:(?P<vq>\\*[\"'])(?P<v>.*?)(?P=vq)(?=[ \t]*(?:[,}\]]|$|[\r\n]))"
    r"|(?P<b>[^\s\"'\\,}\[\]{]+)(?=[ \t]*(?:[,}\]]|$|[\r\n])))"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_AUTH_HEADER_RE = re.compile(r"(?i)(Authorization\s*:\s*)(?!\s*\[REDACTED\])[^\r\n,;]+")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)",
    re.DOTALL,
)
_FORBIDDEN_TEXT_RE = re.compile(
    r"(?i)(Authorization\s*:\s*(?!\[REDACTED\])\S+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+(?!\[REDACTED\])\S+)"
)
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class ArchiveError(RuntimeError):
    """Errore bloccante di configurazione/input."""


class UploadError(RuntimeError):
    """Errore di upload su GCS."""


class _RetryableUploadError(RuntimeError):
    """Errore transitorio (rete/5xx): il tentativo puo' essere ripetuto."""


class _PreconditionConflict(RuntimeError):
    """HTTP 412 su upload con ifGenerationMatch=0."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dump_json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(_dump_json_bytes(payload))
    tmp.replace(path)


def _join_path(*parts: str) -> str:
    cleaned = [part.strip("/") for part in parts if part and part.strip("/")]
    return "/".join(cleaned)


def _safe_component(value: str, field: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise ArchiveError(f"{field} non valido: {value!r}")
    if not _SAFE_COMPONENT_RE.fullmatch(value):
        raise ArchiveError(f"{field} contiene caratteri non sicuri: {value!r}")
    return value


def _normalize_year(year: Any) -> str:
    text = str(year)
    if not text.isdigit():
        raise ArchiveError(f"anno non valido: {year!r}")
    return text


# ---------------------------------------------------------------------------
# Sanificazione
# ---------------------------------------------------------------------------


def _is_sensitive_param(name: str) -> bool:
    decoded = urllib.parse.unquote(name)
    return bool(_SENSITIVE_PARAM_RE.search(decoded))


def _is_sanitized_value(value: str) -> bool:
    return value in ("REDACTED", "[REDACTED]")


def _sanitize_embedded_value(raw_value: str, workspace: str, depth: int) -> tuple[str, bool]:
    """Sanifica un valore che puo' essere un URL/query codificato piu' volte."""
    if depth <= 0 or not raw_value:
        return raw_value, False
    decoded = raw_value
    had_encoding = "%" in raw_value
    for _ in range(4):
        if "%" not in decoded:
            break
        candidate = urllib.parse.unquote(decoded)
        if candidate == decoded:
            break
        decoded = candidate
    sanitized, changed = _sanitize_string_core(decoded, workspace, depth - 1)
    if not changed:
        return raw_value, False
    if had_encoding:
        return urllib.parse.quote(sanitized, safe=""), True
    return sanitized, True


def _sanitize_url(url: str, workspace: str, depth: int) -> tuple[str, bool]:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url, False
    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
        changed = True
    query = parts.query
    if query:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        sanitized_pairs: list[tuple[str, str]] = []
        query_changed = False
        for key, value in pairs:
            if _is_sensitive_param(key):
                sanitized_pairs.append((key, "REDACTED"))
                if not _is_sanitized_value(value):
                    query_changed = True
                continue
            if depth > 0 and value and any(ch in value for ch in ("://", "?", "=", "%")):
                inner_value, inner_changed = _sanitize_embedded_value(value, workspace, depth - 1)
                if inner_changed:
                    sanitized_pairs.append((key, inner_value))
                    query_changed = True
                    continue
            sanitized_pairs.append((key, value))
        if query_changed:
            query = urllib.parse.urlencode(sanitized_pairs, doseq=True)
            changed = True
    if not changed:
        return url, False
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment)), True


def _sanitize_string_core(value: str, workspace: str, depth: int) -> tuple[str, bool]:
    changed = False
    result = value
    if workspace:
        ws = workspace.rstrip("/")
        if ws:
            if result == ws:
                result = "."
                changed = True
            elif ws + "/" in result:
                result = result.replace(ws + "/", "")
                changed = True

    def _url_repl(match: re.Match[str]) -> str:
        nonlocal changed
        sanitized, url_changed = _sanitize_url(match.group(0), workspace, depth)
        if url_changed:
            changed = True
        return sanitized

    result = _URL_RE.sub(_url_repl, result)

    def _query_repl(match: re.Match[str]) -> str:
        nonlocal changed
        sep, key, value = match.groups()
        if _is_sensitive_param(key):
            if not _is_sanitized_value(value):
                changed = True
                return f"{sep}{key}=REDACTED"
            return match.group(0)
        if depth > 0 and value and any(ch in value for ch in ("://", "?", "=", "%")):
            inner_value, inner_changed = _sanitize_embedded_value(value, workspace, depth - 1)
            if inner_changed:
                changed = True
                return f"{sep}{key}={inner_value}"
        return match.group(0)

    result = _QUERY_PAIR_RE.sub(_query_repl, result)

    def _encoded_query_repl(match: re.Match[str]) -> str:
        nonlocal changed
        sep, key, eq, value = match.groups()
        if _is_sensitive_param(key):
            if not _is_sanitized_value(value):
                changed = True
                return f"{sep}{key}{eq}REDACTED"
            return match.group(0)
        return match.group(0)

    result = _ENCODED_QUERY_PAIR_RE.sub(_encoded_query_repl, result)

    def _sub(pattern: re.Pattern[str], repl: Any, text: str) -> str:
        nonlocal changed
        new_text, count = pattern.subn(repl, text)
        if count:
            changed = True
        return new_text

    result = _sub(_PRIVATE_KEY_RE, "[REDACTED_PRIVATE_KEY]", result)
    result = _sub(_AUTH_HEADER_RE, r"\1[REDACTED]", result)
    result = _sub(_BEARER_RE, r"\1[REDACTED]", result)

    def _json_secret_repl(match: re.Match[str]) -> str:
        nonlocal changed
        value = match["v"] if match["b"] is None else match["b"]
        if _is_sanitized_value(value) or value.lower() in ("null", "none", "true", "false"):
            return match.group(0)
        changed = True
        q, vq = match["q"], match["vq"] or match["q"]
        return f"{q}{match['k']}{q}{match['s']}{vq}[REDACTED]{vq}"

    result = _JSON_SECRET_PAIR_RE.sub(_json_secret_repl, result)

    def _freetext_repl(match: re.Match[str]) -> str:
        nonlocal changed
        key, sep, quote, quoted_value, bare_value = match.groups()
        value = quoted_value if quote else bare_value
        if value is None or _is_sanitized_value(value):
            return match.group(0)
        changed = True
        if quote:
            return f"{key}{sep}{quote}REDACTED{quote}"
        return f"{key}{sep}REDACTED"

    result = _FREETEXT_SECRET_RE.sub(_freetext_repl, result)

    # Fallback per URL/query codificati piu' volte (es. %253F... o URL relativo).
    if depth > 0 and "%" in result:
        decoded = result
        for _ in range(4):
            if "%" not in decoded:
                break
            candidate = urllib.parse.unquote(decoded)
            if candidate == decoded:
                break
            decoded = candidate
        if decoded != result:
            nested, nested_changed = _sanitize_string_core(decoded, workspace, depth - 1)
            if nested_changed:
                result = nested
                changed = True
    return result, changed


def _sanitize_string(value: str, workspace: str) -> tuple[str, bool]:
    return _sanitize_string_core(value, workspace, 3)


def sanitize_payload(value: Any, workspace: str) -> tuple[Any, bool]:
    """Ritorna (payload sanificato, modificato)."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        changed = False
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key):
                result[key] = "[REDACTED]"
                changed = True
            else:
                new_item, item_changed = sanitize_payload(item, workspace)
                result[key] = new_item
                changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        result_list = []
        changed = False
        for item in value:
            new_item, item_changed = sanitize_payload(item, workspace)
            result_list.append(new_item)
            changed = changed or item_changed
        return result_list, changed
    if isinstance(value, str):
        return _sanitize_string(value, workspace)
    return value, False


def _validate_sanitized_string(value: str) -> None:
    if _FORBIDDEN_TEXT_RE.search(value):
        raise ArchiveError("payload sanificato contiene ancora un pattern sensibile")
    # Fail-closed: se il sanitizer cambierebbe ancora qualcosa, la stringa non e' pulita.
    _, would_change = _sanitize_string_core(value, "", 3)
    if would_change:
        raise ArchiveError("payload sanificato contiene ancora un valore sensibile")


def _validate_sanitized_payload(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key) and item != "[REDACTED]":
                raise ArchiveError("payload sanificato contiene ancora una chiave sensibile")
            _validate_sanitized_payload(item)
        return
    if isinstance(value, list):
        for item in value:
            _validate_sanitized_payload(item)
        return
    if isinstance(value, str):
        _validate_sanitized_string(value)


def _validate_sanitized_text(text: str) -> None:
    _validate_sanitized_string(text)


def _prepare_json(path: Path, workspace: str) -> dict[str, Any]:
    original_bytes = path.read_bytes()
    source_sha = _sha256_bytes(original_bytes)
    try:
        obj = json.loads(original_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"JSON non valido: {path}: {exc}") from exc
    if not isinstance(obj, dict):
        raise ArchiveError(f"JSON non oggetto: {path}")
    sanitized, changed = sanitize_payload(obj, workspace)
    uploaded_bytes = _dump_json_bytes(sanitized) if changed else original_bytes
    _validate_sanitized_payload(sanitized)
    return {
        "object": sanitized,
        "source_sha256": source_sha,
        "uploaded_bytes": uploaded_bytes,
        "sha256": _sha256_bytes(uploaded_bytes),
        "bytes": len(uploaded_bytes),
        "sanitized": changed,
    }


# ---------------------------------------------------------------------------
# Snapshot pre-run
# ---------------------------------------------------------------------------


def _run_record_paths(runs_dir: Path) -> list[Path]:
    """Tutti i record in ``_runs``: YearRun e PipelineRun (``_pipeline``)."""
    return sorted(path for path in runs_dir.rglob("*.json") if path.is_file())


def snapshot_inputs(out_dir: Path, snapshot_dir: Path) -> Path:
    before: dict[str, Any] = {"schema_version": 1, "runs": [], "raw": {}}
    if out_dir.is_dir():
        runs_dir = out_dir / "_runs"
        if runs_dir.is_dir():
            before["runs"] = sorted(
                path.relative_to(out_dir).as_posix()
                for path in _run_record_paths(runs_dir)
            )
        raw_dir = out_dir / "raw"
        if raw_dir.is_dir():
            for meta in sorted(raw_dir.glob("*/*/metadata.json")):
                if meta.is_file():
                    before["raw"][meta.relative_to(out_dir).as_posix()] = _sha256_file(meta)
            for profile in sorted(raw_dir.glob("*/*/_profile/raw_profile.json")):
                if profile.is_file():
                    before["raw"][profile.relative_to(out_dir).as_posix()] = _sha256_file(profile)
    snapshot_path = snapshot_dir / "before.json"
    _write_json_atomic(snapshot_path, before)
    print(
        f"📸 Snapshot archive: {len(before['runs'])} run record, "
        f"{len(before['raw'])} JSON raw gia' presenti"
    )
    return snapshot_path


# ---------------------------------------------------------------------------
# Upload GCS
# ---------------------------------------------------------------------------

_ACCESS_TOKEN: str | None = None


def _access_token(gcloud: str) -> str:
    """Legge un access token dall'ADC preparato da google-github-actions/auth.

    Non usiamo ``gcloud storage cp``: sul bucket runs (solo objectCreator)
    richiederebbe anche storage.objects.get/list/buckets.get. L'upload JSON
    diretto usa solo storage.objects.create + precondition ifGenerationMatch=0.
    """
    global _ACCESS_TOKEN
    if _ACCESS_TOKEN:
        return _ACCESS_TOKEN
    try:
        result = subprocess.run(
            [gcloud, "auth", "print-access-token"],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise UploadError(f"gcloud non trovato: {gcloud}") from exc
    except subprocess.CalledProcessError as exc:
        raise UploadError(f"gcloud auth print-access-token fallito (exit {exc.returncode})") from exc
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise UploadError("gcloud auth print-access-token non ha restituito un token")
    _ACCESS_TOKEN = lines[-1]
    return _ACCESS_TOKEN


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8", "replace"))
    except (ValueError, OSError):
        return ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or "")
    return ""


def _upload_once(
    token: str,
    payload: bytes,
    bucket: str,
    dest_path: str,
    *,
    precondition: bool,
    api_base: str,
) -> None:
    query = urllib.parse.urlencode(
        {
            "uploadType": "media",
            "name": dest_path,
            **({"ifGenerationMatch": "0"} if precondition else {}),
        }
    )
    url = f"{api_base.rstrip('/')}/upload/storage/v1/b/{urllib.parse.quote(bucket, safe='')}/o?{query}"
    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if response.status not in (200, 201):
                raise _RetryableUploadError(f"HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        detail = _error_detail(exc)
        suffix = f": {detail[:240]}" if detail else ""
        if exc.code == 412 and precondition:
            raise _PreconditionConflict(detail) from exc
        if exc.code == 429 or 500 <= exc.code < 600:
            raise _RetryableUploadError(f"HTTP {exc.code}{suffix}") from exc
        raise UploadError(
            f"upload GCS fallito (HTTP {exc.code}) per gs://{bucket}/{dest_path}{suffix}"
        ) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise _RetryableUploadError(f"errore di rete: {reason}") from exc


def _upload_gcloud(
    gcloud: str,
    src: Path,
    bucket: str,
    dest_path: str,
    *,
    precondition: bool,
    api_base: str = DEFAULT_GCS_API_BASE,
    max_attempts: int = 3,
    backoff_seconds: float = 0.5,
) -> str:
    """Carica il file e ritorna ``uploaded`` o ``recovered_after_network_error``.

    In caso di errore transitorio (rete/5xx) ritenta. Su ``runs`` un 412 al
    retry dopo un tentativo ambiguo viene trattato come oggetto gia' scritto
    dal primo tentativo (il path include run id + attempt + toolkit run id,
    quindi e' unico per questa esecuzione); un 412 al primo tentativo resta
    un errore di collisione.
    """
    token = _access_token(gcloud)
    payload = src.read_bytes()
    last_error: _RetryableUploadError | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            _upload_once(
                token,
                payload,
                bucket,
                dest_path,
                precondition=precondition,
                api_base=api_base,
            )
            return "recovered_after_network_error" if attempt > 1 else "uploaded"
        except _PreconditionConflict as exc:
            if precondition and attempt > 1:
                print(
                    "::warning::412 al retry dopo errore transitorio: "
                    f"oggetto presumibilmente gia' scritto dal primo tentativo ({dest_path})"
                )
                return "recovered_after_network_error"
            suffix = f": {str(exc)[:240]}" if str(exc) else ""
            raise UploadError(
                f"upload GCS fallito (HTTP 412) per gs://{bucket}/{dest_path}{suffix}"
            ) from exc
        except _RetryableUploadError as exc:
            last_error = exc
            if attempt < max_attempts:
                time.sleep(backoff_seconds * attempt)
                continue
            raise UploadError(
                f"upload GCS fallito dopo {max_attempts} tentativi per "
                f"gs://{bucket}/{dest_path}: {exc}"
            ) from exc
    raise UploadError(
        f"upload GCS fallito per gs://{bucket}/{dest_path}: {last_error or 'errore sconosciuto'}"
    )


def _materialize(payload: dict[str, Any], original: Path, tmp_dir: Path, name: str) -> Path:
    if not payload["sanitized"]:
        return original
    target = tmp_dir / name
    target.write_bytes(payload["uploaded_bytes"])
    return target


def _compact_hashes(entries: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(entries, list):
        return result
    for item in entries:
        if not isinstance(item, dict):
            continue
        row: dict[str, Any] = {}
        if "file" in item:
            row["file"] = item["file"]
        if "sha256" in item:
            row["sha256"] = item["sha256"]
        if "bytes" in item:
            row["bytes"] = item["bytes"]
        result.append(row)
    return result


def _raw_block_from_prep(
    meta_prep: dict[str, Any],
    *,
    uploaded: bool,
    upload_error: str | None,
    object_path: str,
    record_run_id: Any,
    profile_prep: dict[str, Any] | None,
    profile_uploaded: bool,
    profile_error: str | None,
    profile_object_path: str | None,
) -> dict[str, Any]:
    obj = meta_prep["object"]
    block: dict[str, Any] = {
        "present": True,
        "uploaded": bool(uploaded),
        "metadata_sha256": meta_prep["sha256"],
        "source_sha256": meta_prep["source_sha256"],
        "bytes": meta_prep["bytes"],
        "sanitized": meta_prep["sanitized"],
        "run_id": obj.get("run_id"),
        "config_hash": obj.get("config_hash"),
        "same_run": obj.get("run_id") == record_run_id,
        "inputs": _compact_hashes(obj.get("inputs")),
        "outputs": _compact_hashes(obj.get("outputs")),
        "object_path": object_path,
        "profile": None,
    }
    if upload_error:
        block["upload_error"] = upload_error
    if profile_prep is not None:
        profile_block: dict[str, Any] = {
            "sha256": profile_prep["sha256"],
            "source_sha256": profile_prep["source_sha256"],
            "bytes": profile_prep["bytes"],
            "sanitized": profile_prep["sanitized"],
            "uploaded": bool(profile_uploaded),
            "object_path": profile_object_path,
        }
        if profile_error:
            profile_block["upload_error"] = profile_error
        block["profile"] = profile_block
    return block


# ---------------------------------------------------------------------------
# Manifest / publication
# ---------------------------------------------------------------------------


def _load_manifest(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"manifest non leggibile: {exc}"
    if not isinstance(data, dict):
        return None, "manifest non e' un oggetto JSON"
    return data, None


def _derive_sync_state(
    manifest: dict[str, Any] | None,
    manifest_error: str | None,
    outcomes: dict[str, str],
) -> dict[str, Any]:
    if manifest is not None:
        state = dict(manifest)
        state["manifest_present"] = True
        state.setdefault("sync_ok", False)
        state["status"] = "synced" if state.get("sync_ok") else "failed"
        if manifest_error:
            state["manifest_error"] = manifest_error
        return state

    if outcomes.get("verify") == "failure":
        status = "blocked_verify"
        error = "verify fallito: sync bloccato"
    elif outcomes.get("sync") == "failure":
        status = "failed"
        error = "sync-gcs fallito senza manifest"
    else:
        status = "not_run"
        error = "sync non eseguito"
    if manifest_error:
        error = manifest_error
    layers = {
        layer: {
            "status": status,
            "error": error,
            "partitions": [],
            "dataset_tables": [],
            "objects_count": 0,
            "bytes_total": 0,
        }
        for layer in ("clean", "mart")
    }
    return {
        "manifest_present": False,
        "sync_ok": False,
        "status": status,
        "error": error,
        "sync_pattern": None,
        "prefix": None,
        "layers": layers,
    }


def _layer_block(
    layer_key: str,
    *,
    dataset: str,
    year: str,
    out_dir: Path,
    prefix: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    layer_manifest = (state.get("layers") or {}).get(layer_key)
    if not isinstance(layer_manifest, dict):
        layer_manifest = {}
    layer_status = layer_manifest.get("status", "not_run")
    partition: dict[str, Any] | None = None
    for candidate in layer_manifest.get("partitions", []) or []:
        if not isinstance(candidate, dict):
            continue
        if str(candidate.get("dataset")) == dataset and str(candidate.get("year")) == year:
            partition = candidate
            break

    local_meta_path = out_dir / layer_key / dataset / year / "metadata.json"
    meta: dict[str, Any] | None = None
    metadata_sha: str | None = None
    if local_meta_path.is_file():
        try:
            loaded = json.loads(local_meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
                metadata_sha = _sha256_file(local_meta_path)
        except (OSError, json.JSONDecodeError):
            meta = None

    block: dict[str, Any] = {
        "present": meta is not None or partition is not None,
        "synced": partition is not None,
        "layer_status": layer_status,
        "object_prefix": _join_path(prefix, dataset, year),
        "metadata_sha256": metadata_sha,
        "run_id": meta.get("run_id") if meta else None,
        "config_hash": meta.get("config_hash") if meta else None,
        "outputs": _compact_hashes(meta.get("outputs")) if meta else [],
        "max_date": None,
    }
    if meta is None and partition is not None:
        block["metadata_sha256"] = partition.get("metadata_sha256")
        block["run_id"] = partition.get("run_id")
        block["config_hash"] = partition.get("config_hash")
        block["outputs"] = [
            {
                "file": Path(str(obj.get("path", ""))).name,
                "sha256": obj.get("sha256"),
                "bytes": obj.get("bytes"),
            }
            for obj in partition.get("objects", []) or []
            if isinstance(obj, dict)
        ]

    if layer_key == "mart":
        tables = [
            entry
            for entry in (layer_manifest.get("dataset_tables", []) or [])
            if isinstance(entry, dict) and str(entry.get("dataset")) == dataset
        ]
        block["dataset_tables"] = tables

    return block


def _build_publication(
    dataset: str,
    year: str,
    *,
    out_dir: Path,
    prefix: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    excluded: list[dict[str, Any]] = []
    raw_excluded = state.get("excluded")
    if isinstance(raw_excluded, list):
        for item in raw_excluded:
            if not isinstance(item, dict) or str(item.get("dataset")) != dataset:
                continue
            scope = item.get("scope")
            if scope == "mart_multi_year" or (scope == "dataset_year" and str(item.get("year")) == year):
                excluded.append(item)
    return {
        "sync_ok": bool(state.get("sync_ok")),
        "sync_status": state.get("status", "not_run"),
        "manifest_present": bool(state.get("manifest_present")),
        "sync_error": state.get("error"),
        "excluded": excluded,
        "clean": _layer_block("clean", dataset=dataset, year=year, out_dir=out_dir, prefix=prefix, state=state),
        "mart": _layer_block("mart", dataset=dataset, year=year, out_dir=out_dir, prefix=prefix, state=state),
    }


def _github_context(run_id: str, run_attempt: str) -> dict[str, Any]:
    context: dict[str, Any] = {
        "repository": os.environ.get("GITHUB_REPOSITORY", ""),
        "workflow": os.environ.get("GITHUB_WORKFLOW", ""),
        "job": os.environ.get("GITHUB_JOB", ""),
        "event": os.environ.get("GITHUB_EVENT_NAME", ""),
        "ref": os.environ.get("GITHUB_REF", ""),
        "sha": os.environ.get("GITHUB_SHA", ""),
        "run_id": run_id,
        "run_attempt": run_attempt,
        "actor": os.environ.get("GITHUB_ACTOR", ""),
        "server_url": os.environ.get("GITHUB_SERVER_URL", ""),
    }
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path and Path(event_path).is_file():
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
            pull_request = event.get("pull_request") if isinstance(event, dict) else None
            if isinstance(pull_request, dict):
                context["pull_request"] = {
                    "number": pull_request.get("number"),
                    "merged": pull_request.get("merged"),
                    "action": event.get("action"),
                }
        except (OSError, json.JSONDecodeError):
            pass
    return {key: value for key, value in context.items() if value not in (None, "")}


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------


def archive_outputs(
    *,
    out_dir: Path,
    snapshot_dir: Path,
    manifest_path: Path,
    prefix: str,
    raw_bucket: str,
    runs_bucket: str,
    workspace: str,
    gcloud: str,
    run_id: str,
    run_attempt: str,
    outcomes: dict[str, str],
    gcs_api_base: str = DEFAULT_GCS_API_BASE,
) -> int:
    prefix = prefix.strip("/")
    try:
        _safe_component(run_id, "GITHUB_RUN_ID")
        _safe_component(run_attempt, "GITHUB_RUN_ATTEMPT")
    except ArchiveError as exc:
        print(f"::error::{exc}")
        return 1

    snapshot_path = snapshot_dir / "before.json"
    if not snapshot_path.is_file():
        print(
            f"::error::snapshot pre-run mancante ({snapshot_path}); "
            "impossibile distinguere gli artefatti di questa run — archivio annullato"
        )
        return 1
    try:
        before = json.loads(snapshot_path.read_text(encoding="utf-8"))
        if not isinstance(before, dict):
            raise ValueError("snapshot non oggetto")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"::error::snapshot pre-run non valido: {exc}")
        return 1

    before_runs = {str(item) for item in before.get("runs", []) or []}
    before_raw = before.get("raw", {}) if isinstance(before.get("raw"), dict) else {}
    manifest, manifest_error = _load_manifest(manifest_path)
    sync_state = _derive_sync_state(manifest, manifest_error, outcomes)
    archived_at = _now_iso()
    github = _github_context(run_id, run_attempt)

    raw_results: dict[tuple[str, str], dict[str, Any]] = {}
    raw_uploaded: list[dict[str, Any]] = []
    raw_errors: list[dict[str, Any]] = []
    run_results: list[dict[str, Any]] = []
    pipeline_results: list[dict[str, Any]] = []
    global_errors: list[dict[str, Any]] = []

    tmp_root = Path(tempfile.mkdtemp(prefix=".archive-", dir=str(snapshot_dir)))
    try:
        # ── 1. RAW JSON nuovi/modificati in questa run ──────────────────
        raw_dir = out_dir / "raw"
        if raw_dir.is_dir():
            for meta_path in sorted(raw_dir.glob("*/*/metadata.json")):
                if not meta_path.is_file():
                    continue
                rel = meta_path.relative_to(out_dir).as_posix()
                current_sha = _sha256_file(meta_path)
                if before_raw.get(rel) == current_sha:
                    continue
                parts = meta_path.relative_to(raw_dir).parts
                if len(parts) != 3 or parts[2] != "metadata.json":
                    raw_errors.append({"path": rel, "error": "layout raw inatteso"})
                    continue
                dataset, year = parts[0], parts[1]
                try:
                    dataset = _safe_component(dataset, "dataset")
                    year = _normalize_year(year)
                    meta_prep = _prepare_json(meta_path, workspace)
                    meta_obj = meta_prep["object"]
                    if meta_obj.get("layer") != "raw":
                        raise ArchiveError(f"metadata raw con layer inatteso: {meta_obj.get('layer')!r}")
                    if str(meta_obj.get("dataset")) != dataset or str(meta_obj.get("year")) != year:
                        raise ArchiveError("dataset/anno nel metadata raw non corrispondono al path")
                except ArchiveError as exc:
                    raw_errors.append({"path": rel, "error": str(exc)})
                    raw_results[(dataset, year)] = {"error": str(exc)}
                    continue

                dest_meta = _join_path(prefix, dataset, year, "metadata.json")
                meta_src = _materialize(meta_prep, meta_path, tmp_root, f"raw-{dataset}-{year}-metadata.json")
                uploaded_meta = False
                error_meta: str | None = None
                try:
                    _upload_gcloud(
                        gcloud,
                        meta_src,
                        raw_bucket,
                        dest_meta,
                        precondition=False,
                        api_base=gcs_api_base,
                    )
                    uploaded_meta = True
                except UploadError as exc:
                    error_meta = str(exc)
                    raw_errors.append({"object": dest_meta, "error": error_meta})

                profile_info: dict[str, Any] | None = None
                profile_uploaded = False
                profile_error: str | None = None
                profile_object_path: str | None = None
                profile_path = meta_path.parent / "_profile" / "raw_profile.json"
                if profile_path.is_file():
                    try:
                        profile_prep = _prepare_json(profile_path, workspace)
                        profile_object_path = _join_path(
                            prefix, dataset, year, "_profile", "raw_profile.json"
                        )
                        if uploaded_meta:
                            profile_src = _materialize(
                                profile_prep,
                                profile_path,
                                tmp_root,
                                f"raw-{dataset}-{year}-profile.json",
                            )
                            try:
                                _upload_gcloud(
                                    gcloud,
                                    profile_src,
                                    raw_bucket,
                                    profile_object_path,
                                    precondition=False,
                                    api_base=gcs_api_base,
                                )
                                profile_uploaded = True
                            except UploadError as exc:
                                profile_error = str(exc)
                                raw_errors.append({"object": profile_object_path, "error": profile_error})
                        profile_info = profile_prep
                    except ArchiveError as exc:
                        profile_error = str(exc)
                        raw_errors.append({"path": str(profile_path), "error": profile_error})

                raw_results[(dataset, year)] = {
                    "metadata": meta_prep,
                    "uploaded": uploaded_meta,
                    "error": error_meta,
                    "object_path": dest_meta,
                    "profile": profile_info,
                    "profile_uploaded": profile_uploaded,
                    "profile_error": profile_error,
                    "profile_object_path": profile_object_path,
                }
                if uploaded_meta:
                    raw_uploaded.append(
                        {
                            "kind": "metadata",
                            "dataset": dataset,
                            "year": int(year),
                            "object": dest_meta,
                            "sha256": meta_prep["sha256"],
                            "source_sha256": meta_prep["source_sha256"],
                            "bytes": meta_prep["bytes"],
                            "sanitized": meta_prep["sanitized"],
                        }
                    )
                if profile_uploaded and profile_info is not None:
                    raw_uploaded.append(
                        {
                            "kind": "profile",
                            "dataset": dataset,
                            "year": int(year),
                            "object": profile_object_path,
                            "sha256": profile_info["sha256"],
                            "source_sha256": profile_info["source_sha256"],
                            "bytes": profile_info["bytes"],
                            "sanitized": profile_info["sanitized"],
                        }
                    )

        # ── 2. Run record toolkit nuovi ─────────────────────────────────
        runs_dir = out_dir / "_runs"
        record_paths: list[Path] = []
        if runs_dir.is_dir():
            record_paths = _run_record_paths(runs_dir)
        for record_path in record_paths:
            rel = record_path.relative_to(out_dir).as_posix()
            if rel in before_runs:
                continue
            parts = record_path.relative_to(runs_dir).parts
            if len(parts) != 3:
                error = "layout run record inatteso"
                global_errors.append({"path": rel, "error": error})
                bucket_results = (
                    pipeline_results
                    if len(parts) > 1 and parts[1] == "_pipeline"
                    else run_results
                )
                bucket_results.append(
                    {"record_path": rel, "uploaded": False, "error": error}
                )
                continue
            if parts[1] == "_pipeline":
                try:
                    original_bytes = record_path.read_bytes()
                    source_record_sha = _sha256_bytes(original_bytes)
                    record = json.loads(original_bytes.decode("utf-8"))
                    if not isinstance(record, dict):
                        raise ArchiveError("pipeline run record non oggetto JSON")
                    record_type = record.get("record_type")
                    if record_type is not None and record_type != "pipeline_run":
                        raise ArchiveError(
                            f"record_type inatteso in _pipeline: {record_type!r}"
                        )
                    dataset = _safe_component(
                        str(record.get("dataset") or parts[0]), "dataset"
                    )
                    pipeline_run_id = _safe_component(
                        str(record.get("pipeline_run_id") or record_path.stem),
                        "pipeline_run_id",
                    )
                except (
                    OSError,
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    ArchiveError,
                ) as exc:
                    global_errors.append({"path": rel, "error": str(exc)})
                    pipeline_results.append(
                        {"record_path": rel, "uploaded": False, "error": str(exc)}
                    )
                    continue
                enriched = dict(record)
                enriched["github"] = github
                enriched["archive"] = {
                    "schema_version": ARCHIVE_SCHEMA_VERSION,
                    "sanitizer_version": SANITIZER_VERSION,
                    "archived_at": archived_at,
                    "source_record_sha256": source_record_sha,
                }
                try:
                    sanitized_record, _ = sanitize_payload(enriched, workspace)
                    payload_bytes = _dump_json_bytes(sanitized_record)
                    _validate_sanitized_payload(sanitized_record)
                except ArchiveError as exc:
                    global_errors.append({"path": rel, "error": str(exc)})
                    pipeline_results.append(
                        {
                            "dataset": dataset,
                            "pipeline_run_id": pipeline_run_id,
                            "record_path": rel,
                            "uploaded": False,
                            "error": str(exc),
                        }
                    )
                    continue
                dest_path = _join_path(
                    prefix,
                    dataset,
                    "_pipeline",
                    f"{run_id}-{run_attempt}-{pipeline_run_id}.json",
                )
                tmp_record = tmp_root / f"pipeline-{len(pipeline_results)}.json"
                tmp_record.write_bytes(payload_bytes)
                uploaded = False
                upload_error: str | None = None
                try:
                    _upload_gcloud(
                        gcloud,
                        tmp_record,
                        runs_bucket,
                        dest_path,
                        precondition=True,
                        api_base=gcs_api_base,
                    )
                    uploaded = True
                except UploadError as exc:
                    upload_error = str(exc)
                    global_errors.append({"object": dest_path, "error": upload_error})
                pipeline_results.append(
                    {
                        "dataset": dataset,
                        "pipeline_run_id": pipeline_run_id,
                        "status": record.get("status"),
                        "record_path": rel,
                        "object": dest_path,
                        "sha256": _sha256_bytes(payload_bytes),
                        "bytes": len(payload_bytes),
                        "uploaded": uploaded,
                        **({"error": upload_error} if upload_error else {}),
                    }
                )
                if uploaded:
                    print(f"✅ PipelineRun archiviato: gs://{runs_bucket}/{dest_path}")
                continue
            path_dataset, path_year = parts[0], parts[1]
            try:
                original_bytes = record_path.read_bytes()
                source_record_sha = _sha256_bytes(original_bytes)
                record = json.loads(original_bytes.decode("utf-8"))
                if not isinstance(record, dict):
                    raise ArchiveError("run record non oggetto JSON")
                dataset = _safe_component(str(record.get("dataset") or path_dataset), "dataset")
                year = _normalize_year(record.get("year", path_year))
                toolkit_run_id = _safe_component(
                    str(record.get("run_id") or record_path.stem), "toolkit_run_id"
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ArchiveError) as exc:
                global_errors.append({"path": rel, "error": str(exc)})
                run_results.append({"record_path": rel, "uploaded": False, "error": str(exc)})
                continue

            # RAW block: usa quanto caricato in questa run oppure, se il raw
            # non e' stato rigenerato, l'ultimo metadata presente in locale.
            raw_block: dict[str, Any] | None = None
            raw_key = (dataset, year)
            raw_path = out_dir / "raw" / dataset / year / "metadata.json"
            profile_path = out_dir / "raw" / dataset / year / "_profile" / "raw_profile.json"
            if raw_key in raw_results and "metadata" in raw_results[raw_key]:
                rr = raw_results[raw_key]
                raw_block = _raw_block_from_prep(
                    rr["metadata"],
                    uploaded=rr["uploaded"],
                    upload_error=rr.get("error"),
                    object_path=rr["object_path"],
                    record_run_id=record.get("run_id"),
                    profile_prep=rr.get("profile"),
                    profile_uploaded=bool(rr.get("profile_uploaded")),
                    profile_error=rr.get("profile_error"),
                    profile_object_path=rr.get("profile_object_path"),
                )
            elif raw_path.is_file():
                try:
                    meta_prep = _prepare_json(raw_path, workspace)
                    profile_prep = None
                    profile_error = None
                    if profile_path.is_file():
                        try:
                            profile_prep = _prepare_json(profile_path, workspace)
                        except ArchiveError as exc:
                            profile_error = str(exc)
                    raw_block = _raw_block_from_prep(
                        meta_prep,
                        uploaded=False,
                        upload_error=None,
                        object_path=_join_path(prefix, dataset, year, "metadata.json"),
                        record_run_id=record.get("run_id"),
                        profile_prep=profile_prep,
                        profile_uploaded=False,
                        profile_error=profile_error,
                        profile_object_path=(
                            _join_path(prefix, dataset, year, "_profile", "raw_profile.json")
                            if profile_path.is_file()
                            else None
                        ),
                    )
                except ArchiveError as exc:
                    global_errors.append({"path": raw_path.as_posix(), "error": str(exc)})

            publication = _build_publication(
                dataset,
                year,
                out_dir=out_dir,
                prefix=prefix,
                state=sync_state,
            )
            enriched = dict(record)
            enriched["github"] = github
            enriched["archive"] = {
                "schema_version": ARCHIVE_SCHEMA_VERSION,
                "sanitizer_version": SANITIZER_VERSION,
                "archived_at": archived_at,
                "source_record_sha256": source_record_sha,
            }
            enriched["raw"] = raw_block
            enriched["publication"] = publication

            try:
                sanitized_record, _ = sanitize_payload(enriched, workspace)
                payload_bytes = _dump_json_bytes(sanitized_record)
                _validate_sanitized_payload(sanitized_record)
            except ArchiveError as exc:
                global_errors.append({"path": rel, "error": str(exc)})
                run_results.append(
                    {
                        "dataset": dataset,
                        "year": int(year),
                        "toolkit_run_id": toolkit_run_id,
                        "record_path": rel,
                        "uploaded": False,
                        "error": str(exc),
                    }
                )
                continue

            dest_path = _join_path(
                prefix,
                dataset,
                year,
                f"{run_id}-{run_attempt}-{toolkit_run_id}.json",
            )
            tmp_record = tmp_root / f"run-{len(run_results)}.json"
            tmp_record.write_bytes(payload_bytes)
            uploaded = False
            upload_error: str | None = None
            try:
                _upload_gcloud(
                    gcloud,
                    tmp_record,
                    runs_bucket,
                    dest_path,
                    precondition=True,
                    api_base=gcs_api_base,
                )
                uploaded = True
            except UploadError as exc:
                upload_error = str(exc)
                global_errors.append({"object": dest_path, "error": upload_error})

            run_results.append(
                {
                    "dataset": dataset,
                    "year": int(year),
                    "toolkit_run_id": toolkit_run_id,
                    "status": record.get("status"),
                    "record_path": rel,
                    "object": dest_path,
                    "sha256": _sha256_bytes(payload_bytes),
                    "bytes": len(payload_bytes),
                    "uploaded": uploaded,
                    **({"error": upload_error} if upload_error else {}),
                }
            )
            if uploaded:
                print(f"✅ Run record archiviato: gs://{runs_bucket}/{dest_path}")

        # ── 3. Riassunto run GitHub ─────────────────────────────────────
        summary = {
            "archive_schema_version": ARCHIVE_SCHEMA_VERSION,
            "sanitizer_version": SANITIZER_VERSION,
            "archived_at": archived_at,
            "github": github,
            "prefix": prefix,
            "outcomes": {
                key: outcomes.get(key)
                for key in sorted(outcomes)
            },
            "sync": sync_state,
            "raw": {"uploaded": raw_uploaded, "errors": raw_errors},
            "runs": run_results,
            "pipeline_runs": pipeline_results,
            "errors": list(global_errors),
        }
        try:
            sanitized_summary, _ = sanitize_payload(summary, workspace)
            summary_bytes = _dump_json_bytes(sanitized_summary)
            _validate_sanitized_payload(sanitized_summary)
        except ArchiveError as exc:
            print(f"::error::riassunto non sanificabile: {exc}")
            return 1
        summary_dest = _join_path(prefix, "_workflows", f"{run_id}-{run_attempt}.json")
        summary_file = tmp_root / "workflow-summary.json"
        summary_file.write_bytes(summary_bytes)
        summary_uploaded = False
        try:
            _upload_gcloud(
                gcloud,
                summary_file,
                runs_bucket,
                summary_dest,
                precondition=True,
                api_base=gcs_api_base,
            )
            summary_uploaded = True
            print(f"✅ Workflow summary archiviato: gs://{runs_bucket}/{summary_dest}")
        except UploadError as exc:
            global_errors.append({"object": summary_dest, "error": str(exc)})
            print(f"::error::{exc}")

        print(
            "Archive completato: "
            f"raw={len(raw_uploaded)} oggetti, "
            f"runs={sum(1 for item in run_results if item.get('uploaded'))}/{len(run_results)}, "
            f"pipeline_runs={sum(1 for item in pipeline_results if item.get('uploaded'))}/{len(pipeline_results)}, "
            f"summary={'ok' if summary_uploaded else 'errore'}"
        )
        if global_errors or raw_errors or not summary_uploaded:
            return 1
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    snapshot_parser = subparsers.add_parser("snapshot")
    snapshot_parser.add_argument("--out-dir", default="out/data")
    snapshot_parser.add_argument("--snapshot-dir", required=True)

    archive_parser = subparsers.add_parser("archive")
    archive_parser.add_argument("--out-dir", default="out/data")
    archive_parser.add_argument("--snapshot-dir", required=True)
    archive_parser.add_argument("--manifest-path", required=True)
    archive_parser.add_argument("--prefix", default="")
    archive_parser.add_argument("--raw-bucket", default="dataciviclab-raw")
    archive_parser.add_argument("--runs-bucket", default="dataciviclab-runs")
    archive_parser.add_argument("--workspace", default=os.environ.get("GITHUB_WORKSPACE", "."))
    archive_parser.add_argument("--gcloud", default="gcloud")
    archive_parser.add_argument(
        "--gcs-api-base",
        default=os.environ.get("DCL_GCS_API_BASE", DEFAULT_GCS_API_BASE),
    )
    archive_parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    archive_parser.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", ""))
    archive_parser.add_argument("--run-outcome", default="")
    archive_parser.add_argument("--verify-outcome", default="")
    archive_parser.add_argument("--sync-outcome", default="")
    archive_parser.add_argument("--registry-outcome", default="")
    archive_parser.add_argument("--run-cmd-outcome", default="")

    args = parser.parse_args(argv)
    if args.command == "snapshot":
        snapshot_inputs(Path(args.out_dir), Path(args.snapshot_dir))
        return 0

    outcomes = {
        "run": args.run_outcome,
        "verify": args.verify_outcome,
        "sync": args.sync_outcome,
        "registry": args.registry_outcome,
        "run_cmd": args.run_cmd_outcome,
    }
    return archive_outputs(
        out_dir=Path(args.out_dir),
        snapshot_dir=Path(args.snapshot_dir),
        manifest_path=Path(args.manifest_path),
        prefix=args.prefix,
        raw_bucket=args.raw_bucket,
        runs_bucket=args.runs_bucket,
        workspace=args.workspace,
        gcloud=args.gcloud,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        outcomes=outcomes,
        gcs_api_base=args.gcs_api_base,
    )


if __name__ == "__main__":
    sys.exit(main())
