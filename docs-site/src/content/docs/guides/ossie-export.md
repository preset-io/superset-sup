---
title: "Ossie dataset export"
description: "Export Preset dataset semantics for Ossie consumers"
---

Ossie defines the Open Semantic Interchange (OSI) format for sharing dataset semantics.
Contact Preset support to enable this export for your workspace. Administrators
control it with `ENABLE_OSSIE_EXPORT`, which is off by default.
The user needs dataset export permission and access to each selected dataset.

```bash
sup dataset export-osi --workspace-id 123 --ids 10,20 --output ./osi
sup dataset export-osi --all --output ./osi --overwrite --skip-jinja-metrics --log-level info
```

Select exactly one of `--ids` or `--all`. `--all` includes all accessible datasets,
with pagination. Use `--exclude-ids 12,34` to omit selected IDs. Each supported
dataset becomes one YAML document named by its UUID. The report contains a
dataset index with each name, ID, UUID, and file. An empty selection is an error.

`--skip-jinja-metrics` permits the exclusion of metrics containing Jinja. Without
it, the affected dataset is excluded. Jinja in virtual dataset SQL or calculated
columns also excludes the dataset. Exclusions include the dataset name and ID.
Other datasets continue. Templates are never executed. If every dataset is
excluded, the command writes a report with no YAML files. A successful refresh
removes stale YAML files, including files for newly excluded datasets.

`--log-level` accepts `debug`, `info`, `warning`, or `error`. Logs go to stderr.
The separate `export-report.json` always records exclusions and compatibility
notes, regardless of the log level. A successful export returns exit code 0,
including reported dataset exclusions. Review the report before publishing it. Failed exports return a nonzero code.

Use a dedicated output directory. `--overwrite` replaces an existing exporter-owned
directory and removes files for datasets no longer selected. The command refuses
directories with unrelated files, symlinks, or a report from another workspace.
All batches are fetched and staged before replacement. A rename failure restores
the previous directory where possible. A sibling lock prevents concurrent CLI
writers. After a process crash, inspect any `.backup-*`, `.stage-*`, or
`.ossie-lock` directory before recovery; do not blindly delete the backup.

The server and CLI pin Ossie `0.3.0.dev0` at revision
`b8040d4b194741254c2f63b0ecdd2f744862acf7`. SQL retains its native database dialect
under `nonportable_dialects`; it is not asserted to be portable `OSSIE_SQL_2026`.
The consumer must support that dialect and SQL query sources for virtual datasets.
Confirm consumer compatibility before enabling the flag. Preset RLS and access
policies are not transferred. Custom metadata without a supported mapping is
excluded and reported.

For CI, run the command after the dbt-to-Preset sync, then commit the output only
when the command succeeds. Scheduling, repository commits, and storage are owned
by the caller. The command does not write `.sup/state.yml`. An explicit
`--workspace-id` takes precedence over `SUP_WORKSPACE_ID`; saved hostnames are
only reused for their matching saved workspace ID. Unchanged inputs produce
unchanged files and reports. Directory permissions are preserved on refresh;
new directories follow the process umask.

Supported dialects at this pinned revision are Postgres, Snowflake, Databricks,
BigQuery, Trino, ClickHouse, Redshift, and DuckDB. MySQL, SQLite, and other
unregistered dialects are excluded and reported. SQL is not translated.

Preset folders, metric currencies, and column visibility flags are kept in
Preset extensions. Unmapped non-default metadata is reported without copying
arbitrary values. Routine compatibility notes remain in the report and are
shown only at debug log level.
