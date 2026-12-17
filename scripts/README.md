# scripts/ — one folder per workflow step

Folders are numbered in the order a run happens. Run everything from the
repo root; every script finds `config/.env` and the repo folders itself.
macOS/Linux and Windows are separate folders where the script is platform
specific (`4-run/mac`, `4-run/windows`, `1-setup/windows`); the Python
scripts run on both (`python3` on macOS/Linux, `python` on Windows).

| Step | Folder | Scripts | When |
|---|---|---|---|
| Setup | `1-setup/` | `discover-target.py` lists the catalog and model names and ids for `config/.env`. `export-queries.py` exports a new query set (inbound MDX, DAX and SQL; `--language` picks) of one or more models (`--model a/m1,m2`) to `queries/1-extracted/<set>/`, with each record's catalog and model name from `GET /v1/catalogs`. `windows/*.ps1` are one-off XMLA discovery and DAX envelope probes from debugging SOAP Faults. | Once per target instance |
| Convert | `2-convert/` | `convert-queries.py` turns a delivered query export (CSV or JSON) into replayable requests under `queries/2-converted/<set>/`: XMLA envelopes (`.xml`) for MDX and DAX, statement files (`.sql`) for SQL. A set with several catalogs keeps each query's own catalog | Only when the query set changes |
| Generate | `3-generate/` | `generate-jmx.py` builds the `.jmx` plans of a set from `queries/2-converted/<set>/` into `queries/3-ready/jmeter/<set>/` (`--all-stages` = every scale in one call; SQL queries become JDBC samplers on `SQL_ENDPOINT`; a set with several targets gets `CatalogName_N`/`ModelName_N` per target); `generate-postman.py` rebuilds the set's Postman collection from a plan | Only when the query set or plans change; the committed plans are ready to run |
| Run | `4-run/mac/`, `4-run/windows/` | `run-test.sh` / `run-test.bat` run one plan headless and then call step 5 automatically. `open-in-gui.*` opens a plan in the JMeter GUI for inspection. `run-test-with-bodies.bat` is a Windows debug run that keeps response bodies and skips the report. | Every run, this is the one command |
| Report | `5-report/` | `process-results.py` = diagnose + report + archive in one go (called by the run scripts, re-runnable by hand). `fetch-query-diagnostics.py` and `build-report.py` are the two halves it calls. `baseline-query-volume.py` is a separate usage sanity check. | Automatic after a run; by hand to rebuild or to add diagnostics later |
| Test | `../tests/` | `python3 -m unittest discover -s tests` checks multi-target sets end to end (mock API, no AtScale instance), that a one-target set still gives the committed example plan, and the `loadtest` modules (`test_customer_workflow.py`) | After a change to the scripts |
| All steps | `loadtest.py` | The `loadtest` command (`loadtest.bat` / `loadtest.sh` in the repo root): `init`, `check`, `export`, `sets`, `use`, `merge`, `prepare`, `smoke`, `run`, `report`, `share`, `status`. It calls the scripts of the numbered folders; its own code is `lib/lt_*.py`, `lib/goals.py` (result goals) and `lib/pgwire.py` (the SQL probe of `check`) | The customer path, see README "Quick start" |
| Shared | `lib/` | `_env.py`, the `.env` loader and auth header helper every Python script imports; `_paths.py`, the query-set folders (`--set`, else `QUERY_SET` in `config/.env`); `sql_properties.py`, which the run scripts call to give the SQL settings to JMeter in a temporary file | Not run directly |

The normal day: fill in `config/.env` once, then

```bash
scripts/4-run/mac/run-test.sh queries/3-ready/jmeter/<set>/loadtest-100u-allqueries.jmx
```

(Windows: `scripts\4-run\windows\run-test.bat queries\3-ready\jmeter\<set>\loadtest-100u-allqueries.jmx`).
The finished run, reports included, lands in `results-archive/<timestamp>_<set>_<plan>/`.
The full step-by-step, with every option, is in the repo README.
