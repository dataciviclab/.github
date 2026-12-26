#!/usr/bin/env python3
"""Guard CI: congela nuove dipendenze CLEAN nelle dashboard Streamlit.

Scansiona il codice delle dashboard (``dashboard/**/*.py``; per lab-dashboard
``sources.py`` + ``pages/**/*.py`` + ``app.py``) e segnala accessi diretti o
indiretti a CLEAN non ammessi dall'allowlist centrale.

Riconosce:
- import diretti e aliasati da ``lab_connectors.duckdb.queries``;
- ``https_url("clean")`` / ``resolve("clean_parquet")`` e URL diretti;
- wrapper CLEAN locali (es. ``sources.query``) anche importati con alias.

Le eccezioni sono esplicite in ``dashboard_clean_allowlist.json``. Ogni voce
deve avere ``kind: temporary|authorized``; le temporanee richiedono
``exit_criterion``. Un nuovo file o pattern non in allowlist fa fallire il job.

Limiti dichiarati: analisi statica AST; valori calcolati a runtime (variabili
locali, cicli, parametri, f-string dinamiche, alias indiretti) possono non
essere determinabili e non vengono seguiti.

Uso:
    python dashboard_clean_guard.py --root . --repo dataciviclab/<repo> \\
        [--allowlist dashboard_clean_allowlist.json]
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

_FORBIDDEN_NAMES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("query_clean", re.compile(r"query_clean")),
    ("load_clean", re.compile(r"load_clean")),
    ("count_rows", re.compile(r"count_rows")),
    ("clean_parquet", re.compile(r"clean_parquet")),
    ("CLEAN_BUCKET", re.compile(r"\bCLEAN_BUCKET\b")),
    ("clean_url", re.compile(r"clean_url")),
    ("signed_url", re.compile(r"\bsigned_url\b")),
)
_DIRECT_CLEAN_URL = re.compile(r"(?:https?://|gs://)[^\"'\s]*dataciviclab-clean")
_CLEAN_BUCKET_RE = re.compile(r"(?:^|://)dataciviclab-clean(?:/|$)")
_HELPER_FUNCS = frozenset({"https_url", "gs_url", "resolve", "location_urls", "clean_url", "signed_url"})
_SKIP_PARTS = {"tests", "__pycache__", ".venv", "node_modules"}


def _forbidden_label(name: str) -> str | None:
    for label, rx in _FORBIDDEN_NAMES:
        if rx.search(name):
            return label
    return None


def _is_test_path(path: Path) -> bool:
    return any(part in _SKIP_PARTS for part in path.parts) or path.name.startswith("test_")


def _iter_code_nodes(node: ast.AST) -> Any:
    """Nodi AST esclusi i valori dei docstring (Constant stringa)."""
    doc_ids: set[int] = set()
    for n in ast.walk(node):
        if (
            isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
            and isinstance(n.body[0].value.value, str)
        ):
            doc_ids.add(id(n.body[0].value))
    for n in ast.walk(node):
        if id(n) not in doc_ids:
            yield n


def _helper_aliases(tree: ast.AST) -> dict[str, str]:
    """Alias locale → nome canonico degli helper di path GCS."""
    aliases: dict[str, str] = {}
    for node in _iter_code_nodes(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _HELPER_FUNCS:
                    aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = node.value
            raw = value.id if isinstance(value, ast.Name) else (
                value.attr if isinstance(value, ast.Attribute) else ""
            )
            canonical = aliases.get(raw, raw)
            if canonical in _HELPER_FUNCS:
                aliases[node.targets[0].id] = canonical
    return aliases


def _canonical_call_name(node: ast.Call, helper_aliases: dict[str, str]) -> str:
    if isinstance(node.func, ast.Name):
        raw = node.func.id
    elif isinstance(node.func, ast.Attribute):
        raw = node.func.attr
    else:
        raw = ""
    return helper_aliases.get(raw, raw)


def _symbol_of(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    """Nome della funzione/classe che contiene il nodo (o ``<module>``)."""
    cur = node
    while cur in parents:
        parent = parents[cur]
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return parent.name
        if isinstance(parent, ast.Module):
            break
        cur = parent
    return "<module>"


def _context_of(node: ast.AST) -> str:
    """Rappresentazione AST stabile del nodo, senza numeri di riga."""
    try:
        return ast.unparse(node)
    except (AttributeError, RecursionError, TypeError, ValueError):
        return ""


_CONTEXT_SUFFIX_RE = re.compile(r"( # [^\W\d]\w*=[^\n]*)$")


def _normalize_context(context: str) -> str:
    """Normalizza il testo del contesto con ``ast.parse``/``ast.unparse``.

    ``ast.unparse`` può cambiare tra versioni correttive di Python (es.
    f-string): rigenerare il contesto dal codice rende il confronto
    indipendente dalla versione. Il suffisso ``# NOME='valore'`` delle
    costanti modulo viene preservato.
    """
    suffix = ""
    base = context
    match = _CONTEXT_SUFFIX_RE.search(context)
    if match:
        suffix = match.group(1)
        base = context[: match.start()]
    try:
        normalized = ast.unparse(ast.parse(base))
    except SyntaxError:
        return context
    return f"{normalized}{suffix}"


def _module_constants(tree: ast.AST) -> dict[str, str]:
    """Costanti stringa top-level semplici (slug/valori senza spazi)."""
    consts: dict[str, str] = {}
    for node in getattr(tree, "body", []):
        value: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            value = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value = node.value
            targets = [node.target]
        if (
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and value.value
            and " " not in value.value
            and "\n" not in value.value
            and len(value.value) <= 160
        ):
            for target in targets:
                if isinstance(target, ast.Name):
                    consts[target.id] = value.value
    return consts


def _enclosing_call(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.Call | None:
    cur = node
    while cur in parents:
        parent = parents[cur]
        if isinstance(parent, ast.Call):
            return parent
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            break
        cur = parent
    return None


def _call_context(call: ast.Call, constants: dict[str, str]) -> str:
    base = _context_of(call)
    names = sorted(
        {n.id for n in ast.walk(call) if isinstance(n, ast.Name) and n.id in constants}
    )
    if not names:
        return base
    hints = ", ".join(f"{name}={constants[name]!r}" for name in names)
    return f"{base} # {hints}"


def _import_context(node: ast.AST, alias: ast.alias) -> str:
    alias_part = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
    if isinstance(node, ast.ImportFrom):
        return f"from {node.module or '.'} import {alias_part}"
    return f"import {alias_part}"


def dashboard_files(root: Path) -> list[Path]:
    """File Python delle dashboard del repo (senza test)."""
    dash = root / "dashboard"
    if dash.is_dir():
        files = list(dash.rglob("*.py"))
    elif (root / "sources.py").is_file() and (root / "pages").is_dir():
        files = [root / "sources.py", root / "app.py", *(root / "pages").rglob("*.py")]
    else:
        return []
    return sorted(p for p in files if p.is_file() and not _is_test_path(p.relative_to(root)))


def _sources_file(root: Path) -> Path | None:
    for candidate in (root / "dashboard" / "sources.py", root / "sources.py"):
        if candidate.is_file():
            return candidate
    return None


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Alias locale → pattern vietato (import diretti o aliasati)."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                label = _forbidden_label(alias.name) or _forbidden_label(alias.asname or "")
                if label:
                    aliases[alias.asname or alias.name] = label
    return aliases


def _body_has_clean(
    node: ast.AST,
    aliases: dict[str, str],
    clean_funcs: set[str],
    module_helpers: dict[str, str] | None = None,
) -> bool:
    helpers = {**(module_helpers or {}), **_helper_aliases(node)}
    for child in _iter_code_nodes(node):
        if isinstance(child, ast.Name):
            canonical = helpers.get(child.id)
            if (
                child.id in aliases
                or child.id in clean_funcs
                or _forbidden_label(child.id)
                or (canonical is not None and _forbidden_label(canonical))
            ):
                return True
        elif isinstance(child, ast.Attribute):
            if _forbidden_label(child.attr):
                return True
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            if _DIRECT_CLEAN_URL.search(child.value) or _CLEAN_BUCKET_RE.search(child.value):
                return True
        elif isinstance(child, ast.Call):
            fname = _canonical_call_name(child, helpers)
            args = [*child.args, *(kw.value for kw in child.keywords)]
            consts = [a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if fname in ("https_url", "gs_url") and any(c == "clean" for c in consts):
                return True
            if fname in ("https_url", "gs_url", "resolve") and any(
                "clean_parquet" in c for c in consts
            ):
                return True
            if fname == "location_urls":
                return True
    return False

def clean_exports(root: Path) -> set[str]:
    """Nomi top-level di sources.py (funzioni e variabili) che raggiungono CLEAN."""
    sp = _sources_file(root)
    if sp is None:
        return set()
    try:
        tree = ast.parse(sp.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return set()
    aliases = _import_aliases(tree)
    helpers = _helper_aliases(tree)
    funcs = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assigns: list[tuple[list[str], ast.AST]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [n.id for n in node.targets if isinstance(n, ast.Name)]
            if targets:
                assigns.append((targets, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assigns.append(([node.target.id], node.value))
    clean: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, fn in funcs.items():
            if name in clean:
                continue
            if _body_has_clean(fn, aliases, clean, helpers):
                clean.add(name)
                changed = True
        for targets, value in assigns:
            if all(target in clean for target in targets):
                continue
            if _body_has_clean(value, aliases, clean, helpers):
                clean.update(targets)
                changed = True
    return clean

def _is_sources_module(module: str | None) -> bool:
    return bool(module) and (module == "sources" or module.endswith(".sources"))


def _local_source_imports(
    tree: ast.AST, clean_funcs: set[str]
) -> tuple[dict[str, str], set[str]]:
    """Alias di symbol/moduli ``sources`` che puntano a wrapper CLEAN."""
    symbol_aliases: dict[str, str] = {}
    module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and _is_sources_module(node.module):
            for alias in node.names:
                if alias.name in clean_funcs:
                    symbol_aliases[alias.asname or alias.name] = "clean_wrapper"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_sources_module(alias.name):
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = node.value
            if (isinstance(value, ast.Name) and value.id in symbol_aliases) or (
                isinstance(value, ast.Attribute)
                and value.attr in clean_funcs
                and isinstance(value.value, ast.Name)
                and value.value.id in module_aliases
            ):
                symbol_aliases[node.targets[0].id] = "clean_wrapper"
    return symbol_aliases, module_aliases


def scan_file(
    path: Path,
    root: Path,
    *,
    clean_funcs: set[str] | None = None,
    is_sources: bool = False,
) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        line = exc.lineno or 1
        return [
            {
                "path": path.relative_to(root).as_posix(),
                "line": line,
                "pattern": "syntax_error",
                "text": f"SyntaxError: {exc.msg}",
            }
        ]
    lines = text.splitlines()
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    aliases = _import_aliases(tree)
    helper_aliases = _helper_aliases(tree)
    constants = _module_constants(tree)
    clean_funcs = clean_funcs or set()
    if is_sources:
        # In sources.py le chiamate tra wrapper CLEAN locali sono accessi
        # indiretti: vanno registrate con lo stesso contesto delle pagine.
        local_symbols = {name: "clean_wrapper" for name in clean_funcs}
        source_modules: set[str] = set()
    else:
        local_symbols, source_modules = _local_source_imports(tree, clean_funcs)
    seen: set[tuple[int, int, str, str]] = set()
    findings: list[dict[str, Any]] = []

    def add(node: ast.AST, label: str, *, context_override: str | None = None) -> None:
        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        if context_override is not None:
            context = context_override
        else:
            context_node = node
            if isinstance(node, (ast.Name, ast.Attribute)):
                call = _enclosing_call(node, parents)
                if call is not None:
                    context_node = call
            if isinstance(context_node, ast.Call):
                context = _call_context(context_node, constants)
            else:
                context = _context_of(context_node)
        context = _normalize_context(context)
        key = (lineno, col, label, context)
        if key in seen:
            return
        seen.add(key)
        raw = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        findings.append(
            {
                "path": path.relative_to(root).as_posix(),
                "line": lineno,
                "pattern": label,
                "text": raw[:160],
                "symbol": _symbol_of(node, parents),
                "context": context,
            }
        )

    for node in _iter_code_nodes(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                label = _forbidden_label(alias.name) or _forbidden_label(alias.asname or "")
                if label:
                    add(node, label, context_override=_import_context(node, alias))
                if (
                    not is_sources
                    and _is_sources_module(node.module)
                    and (alias.name in clean_funcs or (alias.name == "*" and clean_funcs))
                ):
                    add(node, "clean_wrapper", context_override=_import_context(node, alias))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                label = _forbidden_label(alias.name) or _forbidden_label(alias.asname or "")
                if label:
                    add(node, label, context_override=_import_context(node, alias))
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                label = aliases.get(node.id) or _forbidden_label(node.id)
                if not label and node.id in helper_aliases:
                    label = _forbidden_label(helper_aliases[node.id])
                if label:
                    add(node, label)
                if node.id in local_symbols:
                    add(node, local_symbols[node.id])
        elif isinstance(node, ast.Attribute):
            label = _forbidden_label(node.attr)
            if label:
                add(node, label)
            if (
                not is_sources
                and isinstance(node.value, ast.Name)
                and node.value.id in source_modules
                and node.attr in clean_funcs
            ):
                add(node, "clean_wrapper")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _DIRECT_CLEAN_URL.search(node.value) or _CLEAN_BUCKET_RE.search(node.value):
                add(node, "dataciviclab-clean")
        elif isinstance(node, ast.Call):
            fname = _canonical_call_name(node, helper_aliases)
            args = [*node.args, *(kw.value for kw in node.keywords)]
            consts = [a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if fname in ("https_url", "gs_url") and any(c == "clean" for c in consts):
                add(node, "https_url_clean")
            if fname in ("https_url", "gs_url", "resolve") and any(
                "clean_parquet" in c for c in consts
            ):
                add(node, "clean_parquet")
            if fname == "location_urls":
                add(node, "location_urls")
    return findings


def _entry_matches(entry: dict[str, Any], finding: dict[str, Any], repo: str) -> bool:
    return (
        entry.get("repo") in ("", "*", repo)
        and entry.get("path") in ("*", finding["path"])
        and entry.get("pattern") in ("*", finding["pattern"])
        and entry.get("symbol") in ("*", finding["symbol"])
        and entry.get("context") in ("*", finding["context"])
    )


def scan(
    root: Path,
    *,
    repo: str = "",
    allowlist: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Ritorna ``(ammessi, vietati)``."""
    exceptions = []
    for raw_entry in (allowlist or {}).get("exceptions") or []:
        if not isinstance(raw_entry, dict):
            continue
        entry = dict(raw_entry)
        if isinstance(entry.get("context"), str):
            entry["context"] = _normalize_context(entry["context"])
        exceptions.append(entry)
    remaining: dict[int, int] = {}
    for index, entry in enumerate(exceptions):
        count = entry.get("occurrences", 1)
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            remaining[index] = count

    def allowed(finding: dict[str, Any]) -> bool:
        for index, entry in enumerate(exceptions):
            if remaining.get(index, 0) <= 0:
                continue
            if not _entry_matches(entry, finding, repo):
                continue
            remaining[index] -= 1
            return True
        return False

    exports = clean_exports(root)
    sources = _sources_file(root)
    ok: list[dict[str, Any]] = []
    bad: list[dict[str, Any]] = []
    for path in dashboard_files(root):
        is_sources = sources is not None and path.resolve() == sources.resolve()
        for finding in scan_file(
            path, root, clean_funcs=exports, is_sources=is_sources
        ):
            (ok if allowed(finding) else bad).append(finding)
    return ok, bad


def load_allowlist(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"exceptions": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        raise TypeError(f"allowlist non valida: {path}")
    for index, entry in enumerate(data["exceptions"]):
        if not isinstance(entry, dict):
            raise TypeError(f"allowlist non valida: exceptions[{index}] non oggetto")
        for key in ("repo", "path", "pattern", "symbol", "context", "reason"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f"allowlist non valida: exceptions[{index}] manca {key}")
        occurrences = entry.get("occurrences")
        if (
            not isinstance(occurrences, int)
            or isinstance(occurrences, bool)
            or occurrences < 1
        ):
            raise ValueError(
                f"allowlist non valida: exceptions[{index}] occurrences deve essere int >= 1"
            )
        kind = entry.get("kind")
        if kind not in ("temporary", "authorized"):
            raise ValueError(
                f"allowlist non valida: exceptions[{index}] kind deve essere temporary|authorized"
            )
        if kind == "temporary" and (
            not isinstance(entry.get("exit_criterion"), str)
            or not entry["exit_criterion"].strip()
        ):
            raise ValueError(
                f"allowlist non valida: exceptions[{index}] temporanea senza exit_criterion"
            )
    data = dict(data)
    data["exceptions"] = [
        {
            **entry,
            "context": _normalize_context(entry["context"]),
        }
        for entry in data["exceptions"]
    ]
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guard CLEAN nelle dashboard")
    parser.add_argument("--root", default=".", help="radice del repo consumer")
    parser.add_argument("--repo", default="", help="full repo name (es. dataciviclab/x)")
    parser.add_argument("--allowlist", default="", help="file JSON eccezioni")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    allowlist_path = Path(args.allowlist) if args.allowlist else None
    try:
        allowlist = load_allowlist(allowlist_path)
    except Exception as exc:  # noqa: BLE001
        print(f"::error::dashboard clean guard: {exc}", file=sys.stderr)
        return 2

    files = dashboard_files(root)
    if not files:
        print("dashboard clean guard: nessuna dashboard nel repo, skip")
        return 0

    ok, bad = scan(root, repo=args.repo, allowlist=allowlist)
    if bad:
        print(
            f"dashboard clean guard: {len(bad)} accessi CLEAN non ammessi "
            f"(repo={args.repo or root.name})",
            file=sys.stderr,
        )
        for f in bad:
            print(
                f"  {f['path']}:{f['line']} [{f['pattern']}] {f['text']}",
                file=sys.stderr,
            )
        print(
            "Usa registry/MART o signed URL; se è un'eccezione transitoria "
            "aggiungila a dashboard_clean_allowlist.json con kind/exit_criterion.",
            file=sys.stderr,
        )
        return 1
    print(
        f"dashboard clean guard: OK ({len(files)} file, "
        f"{len(ok)} accessi CLEAN coperti da allowlist)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
