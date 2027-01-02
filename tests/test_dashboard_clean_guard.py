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
    base_findings = guard.scan(root, repo="dataciviclab/demo")[1]
    allow = {
        "exceptions": [
            {
                "repo": "dataciviclab/demo",
                "path": f["path"],
                "pattern": f["pattern"],
                "symbol": f["symbol"],
                "context": f["context"],
                "occurrences": 1,
                "reason": "migrazione dashboard in corso",
                "kind": "temporary",
                "exit_criterion": "dashboard migrata a MART o deprecata",
            }
            for f in base_findings
        ]
    }
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert not bad
    assert len(ok) == len(base_findings) == 2


@pytest.mark.policy
def test_allowlist_non_copre_altro_repo_o_file(tmp_path: Path) -> None:
    root = _repo(tmp_path, "from lab_connectors.duckdb.queries import load_clean\n")
    finding = guard.scan(root, repo="dataciviclab/demo")[1][0]
    entry = {
        "repo": "dataciviclab/altro",
        "path": finding["path"],
        "pattern": finding["pattern"],
        "symbol": finding["symbol"],
        "context": finding["context"],
        "occurrences": 1,
        "reason": "x",
        "kind": "temporary",
        "exit_criterion": "dashboard deprecata",
    }
    allow = {"exceptions": [entry]}
    _ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert [f["pattern"] for f in bad] == ["load_clean"]
    new_file = root / "dashboard" / "pages.py"
    new_file.write_text("query_clean()\n", encoding="utf-8")
    entry["repo"] = "dataciviclab/demo"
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
    common = {
        "repo": "dataciviclab/demo",
        "path": "dashboard/sources.py",
        "pattern": "query_clean",
        "symbol": "<module>",
        "context": "from x import query_clean",
        "occurrences": 1,
        "reason": "x",
    }
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"exceptions": [{**common, "kind": "temporary"}]}))
    with pytest.raises(ValueError, match="exit_criterion"):
        guard.load_allowlist(bad)
    missing_context = tmp_path / "missing.json"
    entry = {k: v for k, v in common.items() if k != "context"}
    missing_context.write_text(
        json.dumps({"exceptions": [{**entry, "kind": "authorized"}]})
    )
    with pytest.raises(ValueError, match="context"):
        guard.load_allowlist(missing_context)
    ok = tmp_path / "ok.json"
    ok.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        **common,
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


@pytest.mark.policy
def test_allowlist_non_ammette_nuovo_accesso_stesso_pattern(tmp_path: Path) -> None:
    root = _repo(tmp_path, "from lab_connectors.duckdb.queries import query_clean\n")
    finding = guard.scan(root, repo="dataciviclab/demo")[1][0]
    entry = {
        "repo": "dataciviclab/demo",
        "path": finding["path"],
        "pattern": finding["pattern"],
        "symbol": finding["symbol"],
        "context": finding["context"],
        "occurrences": 1,
        "reason": "x",
        "kind": "temporary",
        "exit_criterion": "dashboard deprecata",
    }
    allow = {"exceptions": [entry]}
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == 1 and not bad

    # nuovo accesso per un altro dataset nello stesso file/pattern
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.duckdb.queries import query_clean\n"
        "X = query_clean('altro_dataset', 'select 1', [2026])\n",
        encoding="utf-8",
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(bad) == 1
    assert bad[0]["pattern"] == "query_clean"


@pytest.mark.policy
def test_allowlist_occurrences_blocca_duplicato_identico(tmp_path: Path) -> None:
    body = "from lab_connectors.duckdb.queries import query_clean\n"
    root = _repo(tmp_path, body)
    finding = guard.scan(root, repo="dataciviclab/demo")[1][0]
    allow = {
        "exceptions": [
            {
                "repo": "dataciviclab/demo",
                "path": finding["path"],
                "pattern": finding["pattern"],
                "symbol": finding["symbol"],
                "context": finding["context"],
                "occurrences": 1,
                "reason": "x",
                "kind": "temporary",
                "exit_criterion": "dashboard deprecata",
            }
        ]
    }
    (root / "dashboard" / "sources.py").write_text(body + body, encoding="utf-8")
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == 1 and len(bad) == 1


@pytest.mark.policy
def test_clean_exports_segue_variabile_modulo_e_pagina(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "dashboard" / "pages").mkdir(parents=True)
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.gcs.paths import https_url\n"
        "URL = https_url('clean', 'clean_parquet', slug='x')\n"
        "def q():\n"
        "    return URL\n",
        encoding="utf-8",
    )
    page = root / "dashboard" / "pages" / "nuova.py"
    page.write_text("from sources import URL\nX = URL\n", encoding="utf-8")
    assert guard.clean_exports(root) == {"URL", "q"}
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert any(
        f["path"] == "dashboard/pages/nuova.py" and f["pattern"] == "clean_wrapper"
        for f in bad
    )


def _allowlist_from_findings(findings: list[dict]) -> dict:
    return {
        "exceptions": [
            {
                "repo": "dataciviclab/demo",
                "path": f["path"],
                "pattern": f["pattern"],
                "symbol": f["symbol"],
                "context": f["context"],
                "occurrences": 1,
                "reason": "test baseline",
                "kind": "temporary",
                "exit_criterion": "dashboard deprecata",
            }
            for f in findings
        ]
    }


@pytest.mark.policy
def test_contesto_chiamata_distingue_dataset_e_costanti_modulo(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "from lab_connectors.duckdb.queries import query_clean\n"
        'SLUG = "ds_a"\n'
        "def query(sql):\n"
        "    return query_clean(SLUG, sql, [2026])\n",
    )
    findings = guard.scan(root, repo="dataciviclab/demo")[1]
    call = next(f for f in findings if f["symbol"] == "query" and f["line"] == 4)
    assert "query_clean(SLUG, sql, [2026])" in call["context"]
    assert "SLUG='ds_a'" in call["context"]
    # Sostituzione della costante → contesto diverso
    root2 = _repo(
        tmp_path / "b",
        "from lab_connectors.duckdb.queries import query_clean\n"
        'SLUG = "ds_b"\n'
        "def query(sql):\n"
        "    return query_clean(SLUG, sql, [2026])\n",
    )
    call2 = next(
        f
        for f in guard.scan(root2, repo="dataciviclab/demo")[1]
        if f["symbol"] == "query" and f["line"] == 4
    )
    assert call2["context"] != call["context"]


@pytest.mark.policy
def test_allowlist_chiamata_ammessa_ma_dataset_sostituito_vietato(tmp_path: Path) -> None:
    body = (
        "from lab_connectors.duckdb.queries import query_clean\n"
        "X = query_clean('ds_a', 'select 1', [2026])\n"
    )
    root = _repo(tmp_path, body)
    base = guard.scan(root, repo="dataciviclab/demo")[1]
    allow = _allowlist_from_findings(base)
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == len(base) and not bad

    (root / "dashboard" / "sources.py").write_text(
        body.replace("'ds_a'", "'ds_b'"), encoding="utf-8"
    )
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert [f["pattern"] for f in bad] == ["query_clean"]
    assert "ds_b" in bad[0]["context"]


@pytest.mark.policy
def test_due_chiamate_identiche_sulla_stessa_riga_contano_due(tmp_path: Path) -> None:
    base_line = "X = query_clean('ds_a', 'select 1', [2026])\n"
    root = _repo(
        tmp_path,
        "from lab_connectors.duckdb.queries import query_clean\n" + base_line,
    )
    allow = _allowlist_from_findings(guard.scan(root, repo="dataciviclab/demo")[1])
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.duckdb.queries import query_clean\n"
        "X = query_clean('ds_a', 'select 1', [2026]); "
        "Y = query_clean('ds_a', 'select 1', [2026])\n",
        encoding="utf-8",
    )
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == 2 and len(bad) == 1
    assert bad[0]["pattern"] == "query_clean"


@pytest.mark.policy
def test_wrapper_pagina_dataset_diverso_vietato(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "dashboard" / "pages").mkdir(parents=True)
    (root / "dashboard" / "sources.py").write_text(
        "from lab_connectors.duckdb.queries import query_clean\n"
        "def query(slug):\n"
        "    return query_clean(slug, 'select 1', [2026])\n",
        encoding="utf-8",
    )
    page = root / "dashboard" / "pages" / "01.py"
    base_body = 'from sources import query\nquery("ds_a")\n'
    page.write_text(base_body, encoding="utf-8")
    base = guard.scan(root, repo="dataciviclab/demo")[1]
    allow = _allowlist_from_findings(base)
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == len(base) and not bad

    page.write_text(base_body.replace("ds_a", "ds_b"), encoding="utf-8")
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert any(
        f["path"] == "dashboard/pages/01.py"
        and f["pattern"] == "clean_wrapper"
        and "ds_b" in f["context"]
        for f in bad
    )


@pytest.mark.policy
def test_chiamate_wrapper_dentro_sources_controllate(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "dashboard" / "pages").mkdir(parents=True)
    sources = root / "dashboard" / "sources.py"
    base_body = (
        "from lab_connectors.duckdb.queries import query_clean\n"
        "PREFIX = 'x/'\n"
        "def query(slug, sql, years):\n"
        "    return query_clean(slug, sql, years, prefix=PREFIX)\n"
        "def search_cig(cig):\n"
        "    return query('ds_a', 'select 1', [2026])\n"
    )
    sources.write_text(base_body, encoding="utf-8")
    (root / "dashboard" / "pages" / "Scheda_CIG.py").write_text(
        "from sources import search_cig\nsearch_cig('x')\n", encoding="utf-8"
    )
    base = guard.scan(root, repo="dataciviclab/demo")[1]
    allow = _allowlist_from_findings(base)
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == len(base) and not bad

    sources.write_text(base_body.replace("'ds_a'", "'ds_b'"), encoding="utf-8")
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert any(
        f["path"] == "dashboard/sources.py"
        and f["pattern"] == "clean_wrapper"
        and "ds_b" in f["context"]
        for f in bad
    )

    sources.write_text(
        base_body.replace(
            "    return query('ds_a', 'select 1', [2026])\n",
            "    return query('ds_a', 'select 1', [2026]) + query('ds_b', 'select 1', [2026])\n",
        ),
        encoding="utf-8",
    )
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert any(
        f["path"] == "dashboard/sources.py"
        and f["pattern"] == "clean_wrapper"
        and "ds_b" in f["context"]
        for f in bad
    )


@pytest.mark.policy
def test_normalizzazione_contesto_indipendente_da_formattazione(tmp_path: Path) -> None:
    body = (
        "from lab_connectors.duckdb.queries import query_clean\n"
        "SLUG = 'ds_a'\n"
        "X = query_clean(  SLUG ,  'select 1' , [2026] )\n"
    )
    root = _repo(tmp_path, body)
    finding = next(
        f
        for f in guard.scan(root, repo="dataciviclab/demo")[1]
        if f["pattern"] == "query_clean" and f["line"] == 3
    )
    assert finding["context"].startswith("query_clean(SLUG, 'select 1', [2026])")

    # Il contesto in allowlist può arrivare con spazi/quote differenti o
    # da un'altra versione di ast.unparse: viene normalizzato al confronto.
    entry = {
        "repo": "dataciviclab/demo",
        "path": finding["path"],
        "pattern": finding["pattern"],
        "symbol": finding["symbol"],
        "context": 'query_clean( SLUG , "select 1" , [ 2026 ] ) # SLUG=\'ds_a\'',
        "occurrences": 1,
        "reason": "x",
        "kind": "temporary",
        "exit_criterion": "dashboard deprecata",
    }
    allow = {"exceptions": [entry]}
    # il finding del modulo è la chiamata, l'import resta non autorizzato:
    # autorizziamo anche l'import per isolare il test del contesto
    imp = next(f for f in guard.scan(root, repo="dataciviclab/demo")[1] if f is not finding)
    allow["exceptions"].append(
        {
            **entry,
            "pattern": imp["pattern"],
            "context": imp["context"],
        }
    )
    ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist=allow)
    assert len(ok) == 2 and not bad


@pytest.mark.policy
def test_symbol_sbagliato_non_corrisponde(tmp_path: Path) -> None:
    root = _repo(tmp_path, "from lab_connectors.duckdb.queries import query_clean\n")
    finding = guard.scan(root, repo="dataciviclab/demo")[1][0]
    entry = {
        "repo": "dataciviclab/demo",
        "path": finding["path"],
        "pattern": finding["pattern"],
        "symbol": "altro_symbol",
        "context": finding["context"],
        "occurrences": 1,
        "reason": "x",
        "kind": "temporary",
        "exit_criterion": "dashboard deprecata",
    }
    _ok, bad = guard.scan(root, repo="dataciviclab/demo", allowlist={"exceptions": [entry]})
    assert len(bad) == 1


@pytest.mark.policy
@pytest.mark.parametrize(
    "literal",
    [
        "dataciviclab-clean",
        "dataciviclab-clean/",
        "s3://dataciviclab-clean/x.parquet",
    ],
)
def test_bucket_in_variabile_segnalato(tmp_path: Path, literal: str) -> None:
    root = _repo(
        tmp_path,
        f'B = "{literal}"\nURL = f"https://storage.googleapis.com/{{B}}/x.parquet"\n',
    )
    _ok, bad = guard.scan(root, repo="dataciviclab/demo")
    assert any(f["pattern"] == "dataciviclab-clean" for f in bad)


@pytest.mark.policy
def test_suffisso_con_nome_accentato_preservato(tmp_path: Path) -> None:
    body = (
        "from lab_connectors.duckdb.queries import query_clean\n"
        'CITTÀ = "ds_a"\n'
        'X = query_clean(CITTÀ, "select 1", [2026])\n'
    )
    root = _repo(tmp_path, body)
    findings = guard.scan(root, repo="dataciviclab/demo")[1]
    call = next(f for f in findings if f["line"] == 3)
    assert call["context"].endswith(" # CITTÀ='ds_a'")
    normalized = guard._normalize_context(call["context"])
    assert normalized.endswith(" # CITTÀ='ds_a'")

    # Sostituire il valore della costante resta vietato.
    root_b = _repo(tmp_path / "b", body.replace("ds_a", "ds_b"))
    _ok, bad = guard.scan(root_b, repo="dataciviclab/demo", allowlist={"exceptions": []})
    assert bad


@pytest.mark.contract
def test_normalizzazione_contesto_idempotente_e_suffisso() -> None:
    a = 'query_clean(  SLUG , "select 1" , [2026] )'
    normalized = guard._normalize_context(a)
    assert normalized == "query_clean(SLUG, 'select 1', [2026])"
    assert guard._normalize_context(normalized) == normalized
    with_suffix = guard._normalize_context(a + " # SLUG='ds_a'")
    assert with_suffix == normalized + " # SLUG='ds_a'"


@pytest.mark.contract
def test_allowlist_reale_normalizza_i_contesti() -> None:
    allowlist_path = Path(__file__).resolve().parents[1] / "scripts" / "dashboard_clean_allowlist.json"
    allow = guard.load_allowlist(allowlist_path)
    assert allow["exceptions"]
    for entry in allow["exceptions"]:
        assert guard._normalize_context(entry["context"]) == entry["context"]


@pytest.mark.policy
def test_allowlist_reale_blocca_run_sql_in_overview_rna(tmp_path: Path) -> None:
    """L'import di run_sql tolto da rna-aiuti-stato#45 non può rientrare in Overview."""
    root = _repo(
        tmp_path,
        "from lab_connectors.duckdb.queries import query_clean as _query_clean\n"
        "def run_sql(sql, years):\n"
        "    return _query_clean('rna_aiuti_stato', sql, list(years))\n",
    )
    page = root / "dashboard" / "pages" / "01_Overview.py"
    page.parent.mkdir()
    page.write_text("from sources import run_sql\n", encoding="utf-8")
    allowlist_path = Path(__file__).resolve().parents[1] / "scripts" / "dashboard_clean_allowlist.json"
    _ok, bad = guard.scan(
        root, repo="dataciviclab/rna-aiuti-stato", allowlist=guard.load_allowlist(allowlist_path)
    )
    assert ("dashboard/pages/01_Overview.py", "clean_wrapper") in {
        (f["path"], f["pattern"]) for f in bad
    }
