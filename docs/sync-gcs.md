# Sync GCS condiviso (`actions/sync-gcs`)

Pubblica clean/mart in `flat` o `per-dataset` e scrive il manifest di
pubblicazione (`publication.json`) usato da `archive-raw-runs`.

## Filtro unità fallite/invalide

Il sync pubblica tutto ciò che è riuscito e validato; esclude solo:

- **dataset-anno** il cui ultimo run record (`out/data/_runs/<dataset>/<anno>/*.json`,
  il più recente per `started_at`, poi mtime) ha:
  - `status` diverso da `SUCCESS`/`SUCCESS_WITH_WARNINGS` (`FAILED`, `ABORTED`,
    `RUNNING`, `DRY_RUN`…);
  - una validazione con `passed=false` o un layer `FAILED`/`ABORTED`;
  l'esclusione copre l'unità intera (clean e mart).
- **mart multi-anno** in `out/data/mart/<dataset>/`:
  - `metadata.json` con `layer: mart_multi_year` e `validation.passed=false`:
    esclusi `metadata.json` e i file dichiarati in `outputs`/`output_paths`;
  - `_run/` presente senza `metadata.json`: mart interrotto prima della
    validazione; esclusi i `*.parquet` top-level e `_run/`.

Unità/output senza run record (script fuori toolkit) sono pubblicati come
prima. Per le unità escluse non viene fatto upload: su GCS resta la versione
precedente (`rsync` senza `-d`). Le esclusioni sono stampate con
`::notice::` e riportate in `manifest.excluded[]`.

## `flat` e `per-dataset`

- `flat`: se ci sono esclusioni, costruisce uno staging temporaneo con hardlink
  (solo unità ammesse), fa `rsync` dello staging verso gli stessi bucket/path e
  rimuove lo staging. Senza esclusioni usa direttamente `out/data`, con comandi
  invariati.
- `per-dataset`: salta le unità escluse; dal mart top-level copia solo i file
  non esclusi.
- Se tutti i layer sono esclusi ma esisteva del parquet, il sync termina con
  `sync_ok=true` e zero upload (la run resta rossa e il registry non viene
  aggiornato).

## Limiti dichiarati (prima versione)

- I dataset derivati/compose possono risultare `SUCCESS` pur leggendo un
  dataset escluso.
- Su run fallita `verify-command` non gira: il filtro usa le validazioni del
  toolkit nei run record.
- `sync_ok` significa "sync terminato", non "run riuscita"; l'esito run è nei
  run record / manifest `outcomes` (vedi follow-up `.github#68`).
- Un run record non leggibile/vuoto viene ignorato con `::warning::` e l'unità
  viene pubblicata come senza record.

## Rollback

Revert della PR su `main` (via PR con approvazione) e nuova esecuzione manuale
(`workflow_dispatch`); nessun dato da ripristinare per le unità escluse.
