---
title: "Ossie dataset export"
description: "Export Preset dataset semantics for Ossie consumers"
---

The workspace must enable `ENABLE_OSSIE_EXPORT`. The flag is off by default.
The user needs dataset export permission and access to each selected dataset.

```bash
sup dataset export-osi --workspace-id 123 --ids 10,20 --output ./osi
sup dataset export-osi --all --output ./osi --overwrite --skip-jinja-metrics --log-level info
```

Select exactly one of `--ids` or `--all`. `--all` includes all accessible datasets,
with pagination. Each dataset becomes one YAML document named by its UUID.

`--skip-jinja-metrics` permits the exclusion of metrics containing Jinja. Without
it, those metrics fail the export. Jinja in virtual dataset SQL or calculated
columns always fails. Templates are never executed.

`--log-level` accepts `debug`, `info`, `warning`, or `error`. Logs go to stderr.
The separate `export-report.json` always records exclusions and compatibility
notes, regardless of the log level. A successful export returns exit code 0,
including explicitly permitted exclusions. Failed exports return a nonzero code.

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
by the caller. Unchanged inputs produce unchanged files and reports.
