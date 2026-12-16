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
with pagination. Each page must report the same total count, and IDs must be
unique. A changed count, duplicate ID, or incomplete listing stops the export
before output is replaced. Retry after the sync finishes. This check detects
page shifts; it does not provide a database snapshot. Do not run overlapping
sync and export jobs. Use `--exclude-ids 12,34` to omit selected IDs. Each supported
dataset becomes one YAML document named by its UUID. The report contains a
dataset index with each name, ID, UUID, and file. An empty selection is an error.

Exports are strict by default. If any dataset cannot be exported, the command
exits nonzero and leaves the entire output directory unchanged. This includes
unsupported dialects, templated virtual SQL, and templated calculated columns.
The error lists the affected names and IDs, even at `--log-level error`.

`--skip-jinja-metrics` explicitly permits excluding templated metrics while
keeping the rest of their dataset. Without it, a Jinja metric fails the run.
Templates are never executed. The updated server records `metrics_complete`
and `excluded_metrics` in each dataset's PRESET export extension, so the YAML
itself identifies omitted metrics. The report remains the full diagnostic record.

Use `--allow-exclusions` only when you accept partial output. With this flag,
unsupported datasets are recorded in the report and the command can succeed.
**On overwrite, their previous YAML files are removed. If every dataset is
excluded, the directory is replaced with a report and no YAML files.**
Alternatively, use `--exclude-ids` to deliberately remove specific IDs from the
selection. CI jobs should keep the strict default unless partial output is intended.

`--log-level` accepts `debug`, `info`, `warning`, or `error`. Logs go to stderr.
The published `export-report.json` records exclusions and compatibility notes,
regardless of log level. Failed exports return a nonzero code and do not replace
the previous report. Successful exports return zero.

Use a dedicated output directory. An empty directory is accepted with `--overwrite`. `--overwrite` replaces an existing exporter-owned
directory and removes files for datasets no longer selected. The command refuses
directories with unrelated files, symlinks, or a report from another workspace.
All batches are fetched and staged before replacement. A rename failure restores
the previous directory where possible. A sibling lock prevents concurrent CLI
writers. Temporary-file cleanup failures produce warnings without changing a
successful export into a failure. Lock release is attempted separately, even
if staging cleanup fails. After a process crash, inspect any `.backup-*`, `.stage-*`, or
`.ossie-lock` directory before recovery; do not blindly delete the backup.

The server and CLI pin Ossie `0.3.0.dev0` at revision
`b8040d4b194741254c2f63b0ecdd2f744862acf7`. SQL retains its native database dialect
under `nonportable_dialects`; it is not asserted to be portable `OSSIE_SQL_2026`.
The consumer must support that dialect and SQL query sources for virtual datasets.
A mismatch error names the CLI and server versions and schema revisions.
Install a CLI that explicitly supports the server revision; untested draft
revisions are not accepted automatically. Before the first schema bump, test
and release a CLI that supports both revisions, then update workspaces.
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
BigQuery, Trino, ClickHouse (including `clickhousedb`), Redshift, and DuckDB. MySQL, SQLite, and other
unregistered dialects are excluded and reported. SQL is not translated.

Preset folders, metric currencies, and column visibility flags are kept in
Preset extensions. Unmapped non-default metadata is reported without copying
arbitrary values. Routine compatibility notes remain in the report and are
shown only at debug log level.

The shared workspace client uses a cached hostname only when the saved project
workspace ID matches the requested ID. Global-config and `SUP_WORKSPACE_ID`
selections without a matching project cache require a workspace lookup on each
command. They do not change the project's active workspace. This rule applies
to other commands that use the same client, as well as export.
