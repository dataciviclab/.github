"""Test del guard CI dashboard CLEAN (stdlib, nessun repo reale)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dashboard_clean_guard.py"
_spec = importlib.util.spec_from_file_location("dashboard_clean_guard", _SCRIPT)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _repo(tmp_path: Path, body: str) -> Path:
    root = tmp_path / "repo"
    (root / "dashboard").mkdir(parents=True)
    (root / "dashboard" / "sources.py").write_text(body, encoding="utf-8")
    return root


@pytest.mark.policy
def test_nuovo_accesso_clean_fallisce(tmp_path: Path) -> None:
    root = _repo(tmp_path, "from lab_connectors.duckdb.queries import query_clean\n")
    ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert not ok
    assert [(f["path"], f["pattern"]) for f in bad] == [
        ("dashboard/sources.py", "query_clean")
    ]


@pytest.mark.policy
def test_eccezione_allowlist_motivata_passa(tmp_path: Path) -> None:
    root = _repo(tmp_path, 'url = https_url("clean", "clean_parquet", slug="x")\n')
    allow = {
        "exceptions": [
            {
                "repo": "dataciviclab/demo",
                "path": "dashboard/sources.py",
                "pattern": "https_url_clean",
                "reason": "migrazione dashboard in corso",
                "kind": "temporary",
                "exit_criterion": "dashboard migrata a MART o deprecata",
            },
            {
                "repo": "dataciviclab/demo",
                "path": "dashboard/sources.py",
                "pattern": "clean_parquet",
                "reason": "migrazione dashboard in corso",
                "kind": "temporary",
                "exit_criterion": "dashboard migrata a MART o deprecata",
            },
        ]
    }
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert not bad
    assert len(ok) == 2


@pytest.mark.policy
def test_allowlist_non_copre_altro_repo_o_file(tmp_path: Path) -> None:
    root = _repo(tmp_path, "from lab_connectors.duckdb.queries import load_clean\n")
    allow = {
        "exceptions": [
            {
                "repo": "dataciviclab/altro",
                "path": "dashboard/sources.py",
                "pattern": "load_clean",
                "reason": "x",
                "kind": "temporary",
                "exit_criterion": "dashboard deprecata",
            }
        ]
    }
    _ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert [f["pattern"] for f in bad] == ["load_clean"]
    new_file = root / "dashboard" / "pages.py"
    new_file.write_text("query_clean()\n", encoding="utf-8")
    allow["exceptions"][0]["repo"] = "dataciviclab/demo"
    allow["exceptions"][0]["pattern"] = "load_clean"
    _ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert [f["path"] for f in bad] == ["dashboard/pages.py"]


@pytest.mark.policy
def test_test_file_e_commenti_ignorati(tmp_path: Path) -> None:
    root = _repo(tmp_path, '# query_clean in commento\nx = 1\n')
    (root / "dashboard" / "tests").mkdir()
    (root / "dashboard" / "tests" / "test_x.py").write_text("query_clean()\n", encoding="utf-8")
    ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert not ok and not bad


@pytest.mark.contract
def test_lab_dashboard_root_scan(tmp_path: Path) -> None:
    root = tmp_path / "lab"
    (root / "pages").mkdir(parents=True)
    (root / "sources.py").write_text('https_url("clean", "clean_parquet", slug="x")\n')
    (root / "pages" / "01.py").write_text("query_clean()\n")
    files = guard.dashboard_files(root)
    assert {p.name for p in files} == {"sources.py", "01.py"}


@pytest.mark.contract
def test_allowlist_json_non_valida(tmp_path: Path) -> None:
    p = tmp_path / "allow.json"
    p.write_text(json.dumps({"foo": 1}))
    with pytest.raises(TypeError):
        guard.load_allowlist(p)


@pytest.mark.policy
def test_alias_import_e_chiamata_alias_vietati(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "from lab_connectors.duckdb.queries import query_clean as _qc\n"
        "def q():\n    return _qc(\"x\", \"select 1\", [2026])\n",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert {f["pattern"] for f in bad} >= {"query_clean"}
    assert any(f["line"] == 3 for f in bad)


@pytest.mark.policy
def test_wrapper_indiretto_da_sources_con_alias(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "dashboard" / "pages").mkdir(parents=True)
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.duckdb.queries import query_clean, load_mart_table\n"
        "def query(sql):\n    return query_clean(\"x\", sql, [2026])\n"
        "def mart_query(sql):\n    return load_mart_table(\"x\", sql, 2026)\n",
        encoding="utf-8",
    )
    page = root / "dashboard" / "pages" / "01.py"
    page.write_text("from sources import query as q\nq(\"select 1\")\n", encoding="utf-8")
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert any(f["path"] == "dashboard/pages/01.py" and f["pattern"] == "clean_wrapper" for f in bad)

    (root / "dashboard" / "pages" / "02.py").write_text(
        "from sources import mart_query as mq\nmq(\"select 1\")\n", encoding="utf-8"
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert not any(f["path"] == "dashboard/pages/02.py" for f in bad)


@pytest.mark.contract
def test_allowlist_richiede_kind_ed_exit_criterion(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        "repo": "dataciviclab/demo",
                        "path": "dashboard/sources.py",
                        "pattern": "query_clean",
                        "reason": "x",
                        "kind": "temporary",
                    }
                ]
            }
        )
    )
    with pytest.raises(ValueError, match="exit_criterion"):
        guard.load_allowlist(bad)
    ok = tmp_path / "ok.json"
    ok.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        "repo": "dataciviclab/demo",
                        "path": "dashboard/sources.py",
                        "pattern": "signed_url",
                        "reason": "accesso autorizzato SQL condivisa",
                        "kind": "authorized",
                    }
                ]
            }
        )
    )
    assert guard.load_allowlist(ok)["exceptions"]


@pytest.mark.policy
def test_alias_helper_https_url_e_gs_url(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "from lab_connectors.gcs.paths import https_url as hu, gs_url\n"
        "def f():\n"
        "    a = hu('clean', 'clean_parquet', slug='x')\n"
        "    b = gs_url('clean', 'clean_parquet', slug='x')\n"
        "    return a, b\n",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    patterns = {f["pattern"] for f in bad}
    assert {"https_url_clean", "clean_parquet"} <= patterns
    assert any(f["line"] == 3 for f in bad)
    assert any(f["line"] == 4 for f in bad)


@pytest.mark.policy
def test_gs_url_mart_pubblico_non_segnalato(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "from lab_connectors.gcs.paths import gs_url as gu\n"
        "def f():\n    return gu('mart', 'mart_parquet', slug='x', year=2026, table='t')\n",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert not bad


@pytest.mark.policy
def test_alias_location_urls_segnalato(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "from lab_connectors.gcs.paths import location_urls as lu\n"
        "def f(location):\n    return lu(location)\n",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert [f["pattern"] for f in bad] == ["location_urls"]


@pytest.mark.policy
def test_docstring_non_segnalato_ma_stringa_codice_si(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        '"""https://storage.googleapis.com/dataciviclab-clean/doc.parquet"""\n'
        "def f():\n"
        '    """gs://dataciviclab-clean/doc-interna.parquet"""\n'
        "    return 1\n",
    )
    ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert not ok and not bad
    (root / "dashboard" / "sources.py").write_text(
        'URL = "https://storage.googleapis.com/dataciviclab-clean/reale.parquet"\n',
        encoding="utf-8",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert [f["pattern"] for f in bad] == ["dataciviclab-clean"]


@pytest.mark.policy
def test_wrapper_in_sources_con_alias_helper_propaga_alla_pagina(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "dashboard" / "pages").mkdir(parents=True)
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.gcs.paths import https_url as hu\n"
        "def query(sql):\n"
        "    return hu('clean', 'clean_parquet', slug='x')\n",
        encoding="utf-8",
    )
    (root / "dashboard" / "pages" / "01.py").write_text(
        "from sources import query\nquery('select 1')\n", encoding="utf-8"
    )
    assert guard.clean_exports(root) == {"query"}
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert any(
        f["path"] == "dashboard/pages/01.py" and f["pattern"] == "clean_wrapper"
        for f in bad
    )
