# Rollback rapido di `sync-gcs` / `archive-raw-runs`

Il workflow `pipeline-reusable.yml` e' chiamato dai repo dati tramite
`@main`: una modifica su `main` vale per tutti i chiamanti senza toccare i
loro repository.

## Rollback del sync condiviso (senza intervenire sui singoli repo)

1. **Revert del merge di `.github#66` su `main`** (procedura consigliata).
   Usare il pulsante **Revert** della PR/commit su GitHub (apre una PR di
   revert) oppure, se autorizzato e compatibile con la branch protection:
   ```bash
   git checkout main && git pull --ff-only
   git revert -m 1 <merge_sha>   # oppure git revert <squash_sha>
   git push origin main
   ```
   Dopo il merge del revert, ogni nuova run dei chiamanti carica il vecchio
   `pipeline-reusable.yml` con gli step inline `Sync to GCS (flat)` /
   `Sync to GCS (per-dataset)`. Non serve modificare workflow, secret o branch
   dei repository dati.
2. **Cosa non serve**: nessun rollback dati. `sync-gcs` usa gli stessi comandi
   `gsutil`, gli stessi bucket e gli stessi path degli step storici; non
   cancella oggetti (`rsync` senza `-d`). Clean e mart restano coerenti.
3. **Archivio RAW/runs**: resta spento di default (`archive-raw-runs: "false"`).
   Il revert del workflow rimuove anche lo step di archivio; i bucket
   `dataciviclab-raw`/`dataciviclab-runs` non impattano il sync e possono
   restare. Se l'archivio fosse gia' stato attivato, dopo il revert non riceve
   piu' scritture; gli oggetti gia' scritti sono immutabili e non vanno toccati
   per il rollback del sync.
4. **Verifica dopo il rollback**:
   - i log della prima run successiva mostrano `Sync to GCS (flat)` o
     `Sync to GCS (per-dataset)` come step inline (non `Run dataciviclab/.github/actions/sync-gcs`);
   - nessuno step `Archive raw metadata and run records`;
   - parquet clean/mart aggiornati come prima (timestamp/oggetti su GCS).
5. **Run in volo**: le run gia' partite possono terminare con la revisione del
   workflow caricata all'avvio; il rollback vale dalle run successive.

## Rollback del solo archivio

Se dopo l'attivazione dell'archivio si vuole solo fermarlo senza toccare il
sync: riportare `archive-raw-runs` a `"false"` nel default del workflow (o nel
chiamante interessato) con PR/revert. Gli oggetti gia' caricati restano; il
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
