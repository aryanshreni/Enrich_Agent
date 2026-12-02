# Deployment runbook: Agentic Semantic Layer Builder (POC)

How to deploy and run the orchestrated raw -> silver process (Stage 1 Profile, Stage 2 Standardize, with the
Validator and Documenter subagents and two human review gates). Written 2026-12-02; every path below exists
in this repo once `main` is pulled (`docs/runs/`, `docs/process.md`, `docs/data_dictionary/` and `artifacts/`
are written to GitHub by the jobs, not to the workspace folder).

## What you are deploying

| Item | Value |
| --- | --- |
| Source schema (raw, read-only) | `thoughtfocus_nsk.tf_gpt_keka_ns_raw_daily` (`etl_load_log` excluded by scope) |
| Sources | `config/sources/netsuite.yaml` (`get_ns_*`, `ns_*`), `config/sources/keka.yaml` (`keka_*`) |
| Output (create-only) | `semantic_builder_poc.netsuite_silver`, `semantic_builder_poc.keka_silver` |
| Control tables | `semantic_builder_poc.control.*` (`setup/01_control_tables.sql`, 11 tables) |
| Artifacts | Volume `/Volumes/semantic_builder_poc/artifacts/files/<source>/...` and GitHub `aryanshreni/Enrich_Agent` (`artifacts/`, `docs/`) |
| Stage runner job | `[dev senthil_raja] semantic-builder-stage-runner`, job id `228624680828179` (`resources/jobs.yml`) |
| App | `sb-poc-senthil-raja` (`resources/app.yml`, `app.yaml`, `app/app.py`) |
| Identity | App service principal `ddebc7d7-dd21-4009-8583-0a2d7b1bebe9` runs the app and the job |
| SQL warehouse | `5a6ef6635baf81c5` |
| LLM | `databricks-claude-sonnet-5-5` (`system.ai.claude-sonnet-5-5`) |
| Held-out answer keys | `eval/netsuite/answer_key.yaml`, `eval/keka/answer_key.yaml` (read only by the Validator) |

## 1. Pull and test

1. Open the Git folder `Enrich_Agent` and pull `main` (see "Upload to GitHub" below if you have local changes).
2. Run the unit tests on serverless: `pip install databricks-sql-connector sqlglot pyyaml pytest`, then
   `python -m pytest -q tests` from a copy of the repo. Expect **131 passed**. Tests need no workspace access.

## 2. Control tables

Run `setup/00_setup.sql` (catalog, schemas, Volume) and `setup/01_control_tables.sql`. Both are create-only
(`IF NOT EXISTS`), so rerunning is safe. Expect 11 tables in `semantic_builder_poc.control`, including
`validation_reports` and `doc_artifacts`.

## 3. Grants for the app service principal

Run as a catalog/schema owner (the agent cannot grant permissions):

```sql
GRANT USE CATALOG ON CATALOG thoughtfocus_nsk TO `ddebc7d7-dd21-4009-8583-0a2d7b1bebe9`;
GRANT USE SCHEMA, SELECT ON SCHEMA thoughtfocus_nsk.tf_gpt_keka_ns_raw_daily TO `ddebc7d7-dd21-4009-8583-0a2d7b1bebe9`;
GRANT USE SCHEMA, SELECT ON SCHEMA thoughtfocus_nsk.tf_enriched TO `ddebc7d7-dd21-4009-8583-0a2d7b1bebe9`;  -- answer-key comparison only
GRANT ALL PRIVILEGES ON CATALOG semantic_builder_poc TO `ddebc7d7-dd21-4009-8583-0a2d7b1bebe9`;
```

Also give the principal READ on secret scope `semantic_builder_poc` (key `github_token`) and CAN_READ on this
repo folder. The principal owns the silver and stress schemas it creates; to inspect them yourself, run
`GRANT USE SCHEMA, SELECT ON SCHEMA semantic_builder_poc.<source>_silver TO <you>` as the principal or an admin.

## 4. Validate and deploy the bundle

From the repo root (terminal or web terminal):

```
databricks bundle validate --strict -t dev
databricks bundle deploy -t dev
```

The job is source-linked in dev mode, so it runs the workspace copy of `jobs/stage_runner.py`. The deployer needs
the Service Principal User role on the app principal (because of `run_as`).

## 5. Redeploy the app

Compute > Apps > `sb-poc-senthil-raja` > Deploy, source = this repo folder. Wait for RUNNING. App resources must
be `sql-warehouse`, `job` and `model` (they feed `SB_WAREHOUSE_ID`, `SB_STAGE_RUNNER_JOB_ID`, `SB_LLM_MODEL` in
`app.yaml`). The Review page now shows an "Independent check (Validator)" panel.

## 6. Smoke test

In the app, System check > run stage 0. It writes a row to `control.stage_runs` and a file under
`/Volumes/semantic_builder_poc/artifacts/files/_smoke/`. Expect status done.

## 7. Run a source

1. Sources: `netsuite` and `keka` are registered (re-register only after deleting their rows; registration is
   create-only).
2. Runs > Start run. Stage 1 drafts the review, then the Validator runs (evidence re-runs, independent recounts,
   LLM critic, 8 fault-injection stress tests). A failed report triggers an automatic redraft, at most 2 per stage.
3. Review > Gate 1: decide every card. The gate opens only when every card is decided and the latest Validator
   report has no failures.
4. Runs > Start Stage 2: the Standardize agent drafts the column mapping, the Validator checks it (all columns
   mapped once, 100% conversions, decisions implemented, stress on the executor).
5. Review > Gate 2: approve each table (A: proposed mapping, B: copy only). Approval starts the build.
6. The build writes create-only tables to `<source>_silver`, then reconciles them with the source (rows, types,
   comments, checksums, conversions, business keys). If only that check fails and the cause is fixed, an
   approver can close the attempt with `Controller.revalidate_execute` once a newer check passes.
7. The Documenter publishes `docs/runs/<run_id>.md`, `docs/process.md` and `docs/data_dictionary/<source>.md` to
   the Volume and to GitHub after every step.

Rerunning a build needs a new silver schema or dropping the old tables first: writes never overwrite.

## 8. Not deployed yet

* Scheduled/table-update trigger on `tf_gpt_keka_ns_raw_daily`: not added (runs start from the app).
* Promotion of silver into `thoughtfocus_nsk.tf_enriched`: not built; off by design.

## 9. Housekeeping and rollback

* Stress-test schemas `semantic_builder_poc.stress_*` are views only and safe to drop 7 days after creation
  (the schema comment says the date).
* Rollback code: redeploy the previous Git commit (step 4-5). Rollback data: silver tables are create-only, so
  drop the schema of the run you want to discard; raw data is never changed.
* Pause: the job has no schedule; nothing runs unless the app or a person starts it.

## Upload to GitHub

The stage runner commits artifacts and docs straight to `origin/main` through the GitHub API, so `main` on GitHub
is ahead of the workspace Git folder. Always pull before committing.

1. Open `Enrich_Agent` in the workspace, click the branch name (`main`) to open the Git dialog.
2. Click **Pull**. It brings down `artifacts/` and `docs/` written by the jobs; there is no overlap with local
   files, so no conflicts are expected.
3. In **Changes**, untick `New File 2026-11-09 14_14_46.py` (scratch file). Leave `.databricks/` alone (ignored).
4. Review the list: modified Phase 0 files plus new `agents/`, `app/`, `config/sources/`, `eval/`, `jobs/executor.py`,
   `tests/`, `tools/scoped_writer.py`, `docs/deploy.md`.
5. Commit message, e.g. `Orchestrated Stage 1-2 with Validator and Documenter subagents on tf_gpt_keka_ns_raw_daily`.
6. Click **Commit & Push**. If the push is rejected because `main` moved (a job committed meanwhile), Pull again
   and push again.
7. On GitHub, check the commit lists the files above and that `docs/` and `artifacts/` are still present.
