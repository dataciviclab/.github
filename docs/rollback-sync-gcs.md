# Rollback rapido di `sync-gcs` / `archive-raw-runs`

Il workflow `pipeline-reusable.yml` e' chiamato dai repo dati tramite
`@main`: una modifica su `main` vale per tutti i chiamanti senza toccare i
loro repository.

## Rollback del sync condiviso (senza intervenire sui singoli repo)

1. **Revert del merge di `.github#66` su `main`** (procedura consigliata).
   Su `main` serve una PR con approvazione: aprire una PR di revert (pulsante
   **Revert** della PR/commit su GitHub, oppure `git revert` su un branch e PR)
   e farla approvare prima del merge. Il push diretto su `main` non è
   utilizzabile con la branch protection.
   Dopo il merge del revert, ogni nuova run dei chiamanti carica il vecchio
   `pipeline-reusable.yml` con gli step inline `Sync to GCS (flat)` /
   `Sync to GCS (per-dataset)`. Non serve modificare workflow, secret o branch
   dei repository dati.
2. **Cosa non serve**: nessun rollback dati. `sync-gcs` usa gli stessi comandi
   `gsutil`, gli stessi bucket e gli stessi path degli step storici; non
   cancella oggetti (`rsync` senza `-d`). Clean e mart restano coerenti.
3. **Archivio RAW/runs**: dal default `archive-raw-runs: "true"` l'archivio
   e' attivo su tutti i repo; per fermarlo senza toccare il sync si può passare
   `"false"` in un repo o fare revert della PR di default. Il revert del
   workflow `pipeline-reusable.yml` rimuove anche lo step di archivio; i bucket
   `dataciviclab-raw`/`dataciviclab-runs` non impattano il sync e possono
   restare. Dopo il revert non ricevono piu' scritture; gli oggetti gia'
   scritti sono immutabili rispetto al publisher e non vanno toccati per il
   rollback del sync.
4. **Verifica dopo il rollback**:
   - i log della prima run successiva mostrano `Sync to GCS (flat)` o
     `Sync to GCS (per-dataset)` come step inline (non `Run dataciviclab/.github/actions/sync-gcs`);
   - nessuno step `Archive raw metadata and run records`;
   - parquet clean/mart aggiornati come prima (timestamp/oggetti su GCS).
5. **Run in volo e nuovo tentativo**: le run gia' partite possono terminare con
   la revisione del workflow caricata all'avvio; il rollback vale dalle run
   successive. Per riprovare dopo un rollback usare una **nuova esecuzione
   manuale** (`workflow_dispatch`) del workflow aggiornato, non "Re-run" della
   run precedente (riusa la revisione vecchia del workflow).

## Rollback del solo archivio

Se si vuole solo fermare l'archivio senza toccare il sync: passare
`archive-raw-runs: "false"` nel chiamante o riportare il default a `"false"`
con PR/revert. Gli oggetti gia' caricati restano; il
record della run indica `sync_ok` e la provenienza RAW, quindi non servono
correzioni retroattive.

**Cosa NON e' l'archivio RAW/runs**: e' un archivio operativo di lineage e
audit, non un release store immutabile, un puntatore di release o un meccanismo
di rollback dei dati. `raw` e' latest-only (sovrascritto), `runs` e'
append-only per i record delle run; clean/mart sono sincronizzati in-place con
`rsync` senza swap atomico. Il record dice cosa e' stato sincronizzato e gli
hash, ma non permette di ripristinare una versione precedente di clean/mart;
per quello serve un design separato (release versionate + puntatore/manifest
atomico).

## Note operative

- Non fare force-push su `main`: il revert e' tracciato e reversibile.
- Dopo il merge di `#66` conviene controllare le prime run dei chiamanti e le
  pipeline del 1° gennaio; in caso di errori di sync procedere con il punto 1.
- I dettagli di rollout e canary sono nel thread di `.github#66`.
