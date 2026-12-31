# Archivio RAW/runs su GCS (operativo)

`archive-raw-runs` archivia, dopo sync/registry, i JSON RAW latest e i run
record arricchiti:

- `dataciviclab-raw`: `metadata.json` + `_profile/raw_profile.json` per
  dataset/anno (latest-only, sovrascritti);
- `dataciviclab-runs`: un record per YearRun toolkit arricchito
  (`<prefix>/<dataset>/<year>/<gh_run>-<attempt>-<year_run_id>.json`), i
  PipelineRun dataset-level in un namespace separato
  (`<prefix>/<dataset>/_pipeline/<gh_run>-<attempt>-<pipeline_run_id>.json`)
  e un riassunto per run GitHub
  (append-only; il publisher non può sovrascrivere grazie a `ifGenerationMatch=0`
  e ai permessi). Il riassunto `_workflows/<run>-<attempt>.json` espone
  `runs` (YearRun) e `pipeline_runs` (PipelineRun) separati; i PipelineRun non
  ricevono l'arricchimento raw/publication per anno.

Non è un release store né un meccanismo di rollback: un amministratore di
progetto può comunque modificare/cancellare gli oggetti; per release immutabili
e puntatori atomici serve un design separato.

## Attivazione

Default `archive-raw-runs: "true"`. Per disattivarlo in un caller passare `"false"`. Per attivarlo esplicitamente (es. trial):

```yaml
uses: dataciviclab/.github/.github/workflows/pipeline-reusable.yml@main
with:
  # ... input esistenti ...
  archive-raw-runs: "true"   # default; "false" per disattivare
```

Lo snapshot pre-run ha `continue-on-error: true`: se fallisce, la pipeline
prosegue, viene emesso un warning e l'archivio a fine run viene saltato.

## Autorizzare un nuovo repository alla WIF

Il service account `dcl-archive-publisher@dataciviclab.iam.gserviceaccount.com`
ha `roles/iam.workloadIdentityUser` solo verso i principalSet esatti dei repo
autorizzati (quelli che chiamano `pipeline-reusable`). Un repo nuovo non in
elenco vedrà lo step di archivio fallire in auth dopo il sync.

Per autorizzarlo, aggiungere il binding sul service account:

```bash
gcloud iam service-accounts add-iam-policy-binding \
  dcl-archive-publisher@dataciviclab.iam.gserviceaccount.com \
  --project=dataciviclab \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/217326868340/locations/global/workloadIdentityPools/dataciviclab-pool/attribute.repository/dataciviclab/<repo>"
```

Verificare l'elenco corrente con:

```bash
gcloud iam service-accounts get-iam-policy \
  dcl-archive-publisher@dataciviclab.iam.gserviceaccount.com \
  --project=dataciviclab
```
