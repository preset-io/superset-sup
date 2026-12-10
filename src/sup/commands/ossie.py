"""Ossie export transport and transactional directory writer."""

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import UUID

import typer
import yaml
from requests.exceptions import RequestException
from typing_extensions import Annotated

from preset_cli.api.clients.superset import SupersetClient
from sup.clients.superset import SupSupersetClient
from sup.config.settings import SupContext

REPORT = "export-report.json"
VERSION = "0.3.0.dev0"
SCHEMA_REVISION = "b8040d4b194741254c2f63b0ecdd2f744862acf7"
logger = logging.getLogger(__name__)


def fetch_export(
    client: SupersetClient,
    ids: List[int],
    skip_jinja_metrics: bool,
) -> Dict[str, Any]:
    """Fetch every batch before any output changes; never swallow API failures."""
    if not ids or len(set(ids)) != len(ids) or any(value <= 0 for value in ids):
        raise ValueError("Select at least one unique positive dataset ID.")
    files: Dict[str, str] = {}
    diagnostics: List[Dict[str, str]] = []
    for offset in range(0, len(ids), 100):
        batch = sorted(ids)[offset : offset + 100]
        response = client.session.get(
            client.baseurl / "api/v1/ossie/export/",
            params={
                "ids": ",".join(map(str, batch)),
                "skip_jinja_metrics": str(skip_jinja_metrics).lower(),
            },
            timeout=120,
        )
        if response.status_code != 200:
            message = ""
            try:
                message = str(response.json().get("message", ""))
            except (ValueError, AttributeError):
                pass
            if response.status_code == 404:
                message += " Check ENABLE_OSSIE_EXPORT, server support, and dataset access."
            raise ValueError(f"Ossie export failed (HTTP {response.status_code}). {message}")
        result = response.json()["result"]
        if result.get("version") != VERSION or result.get("schema_revision") != SCHEMA_REVISION:
            raise ValueError(
                "Unsupported Ossie schema revision. Update the CLI and server together."
            )
        if len(result["files"]) != len(batch) or set(files).intersection(result["files"]):
            raise ValueError("Server returned missing or duplicate dataset files.")
        files.update(result["files"])
        diagnostics.extend(result["diagnostics"])
        logger.info("Fetched %d of %d datasets", offset + len(batch), len(ids))
    diagnostics.sort(key=lambda item: (item["dataset_uuid"], item["code"], item["item"]))
    return {
        "files": files,
        "report": {
            "format": "preset-ossie-export",
            "version": VERSION,
            "schema_revision": SCHEMA_REVISION,
            "workspace_url": str(client.baseurl),
            "files": sorted(files),
            "diagnostics": diagnostics,
        },
    }


def _validate_files(files: Dict[str, str]) -> None:
    if not files:
        raise ValueError("No datasets were returned; existing output was not changed.")
    for name, content in files.items():
        try:
            uid = str(UUID(name.removesuffix(".yaml")))
        except ValueError as error:
            raise ValueError("Invalid dataset filename in export response.") from error
        if name != f"{uid}.yaml":
            raise ValueError("Invalid dataset filename in export response.")
        document = yaml.safe_load(content)
        if not isinstance(document, dict) or document.get("version") != VERSION:
            raise ValueError("Invalid YAML document in export response.")


def write_export(output: Path, result: Dict[str, Any], overwrite: bool) -> None:
    """Replace only an exporter-owned directory, with rollback on rename failure.

    A sibling lock excludes concurrent CLI writers. All files are staged before
    the old directory is renamed. No customer files are individually overwritten.
    """
    _validate_files(result["files"])
    if output.is_symlink():
        raise ValueError("The output directory must not be a symbolic link.")
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    lock = output.with_name(f".{output.name}.ossie-lock")
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise ValueError(
            f"Another export holds {lock}. Check that job before removing its lock."
        ) from error
    staging: Optional[Path] = None
    backup: Optional[Path] = None
    try:
        if output.exists():
            if not output.is_dir() or not overwrite:
                raise ValueError("Output exists. Use --overwrite with an exporter-owned directory.")
            report_path = output / REPORT
            if report_path.is_symlink() or not report_path.is_file():
                raise ValueError("Refusing to replace a directory without an export report.")
            previous = json.loads(report_path.read_text(encoding="utf-8"))
            if previous.get("format") != "preset-ossie-export":
                raise ValueError("The output directory is not owned by this exporter.")
            if previous.get("workspace_url") != result["report"]["workspace_url"]:
                raise ValueError("The output directory belongs to a different workspace.")
            expected = set(previous["files"]) | {REPORT}
            if {path.name for path in output.iterdir()} != expected or any(
                path.is_symlink() or not path.is_file() for path in output.iterdir()
            ):
                raise ValueError("Refusing to replace a directory containing untracked files.")
        staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.stage-", dir=output.parent))
        for name, content in sorted(result["files"].items()):
            (staging / name).write_text(content, encoding="utf-8", newline="\n")
        (staging / REPORT).write_text(
            json.dumps(result["report"], indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        if output.exists():
            backup = Path(tempfile.mkdtemp(prefix=f".{output.name}.backup-", dir=output.parent))
            backup.rmdir()
            os.replace(output, backup)
        try:
            os.replace(staging, output)
            staging = None
        except OSError:
            if backup is not None:
                os.replace(backup, output)
                backup = None
            raise
        if backup is not None:
            shutil.rmtree(backup)
    finally:
        if staging is not None:
            shutil.rmtree(staging)
        lock.rmdir()


def export_osi(
    output: Annotated[Path, typer.Option("--output", help="Dedicated export directory.")],
    ids: Annotated[
        Optional[str], typer.Option("--ids", help="Comma-separated dataset IDs.")
    ] = None,
    all_datasets: Annotated[
        bool, typer.Option("--all", help="Export all accessible datasets.")
    ] = False,
    workspace_id: Annotated[Optional[int], typer.Option("--workspace-id", "-w")] = None,
    skip_jinja_metrics: Annotated[bool, typer.Option("--skip-jinja-metrics")] = False,
    overwrite: Annotated[bool, typer.Option("--overwrite")] = False,
    log_level: Annotated[
        str, typer.Option("--log-level", help="debug, info, warning, error.")
    ] = "info",
) -> None:
    """Export dataset semantics as Ossie YAML. Requires ENABLE_OSSIE_EXPORT."""
    if (ids is not None) == all_datasets:
        raise typer.BadParameter("Select exactly one of --ids or --all.")
    level = log_level.upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise typer.BadParameter("Log level must be debug, info, warning, or error.")
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    previous_level, previous_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    try:
        selection = [] if all_datasets else [int(value) for value in (ids or "").split(",")]
        if not all_datasets and (
            not selection or len(set(selection)) != len(selection) or min(selection) <= 0
        ):
            raise ValueError("Supply unique positive dataset IDs.")
        client = SupSupersetClient.from_context(SupContext(), workspace_id).client
        if all_datasets:
            # This client paginates and propagates HTTP errors, unlike the UX list wrapper.
            selection = [item["id"] for item in client.get_resources("dataset")]
        result = fetch_export(client, selection, skip_jinja_metrics)
        for note in result["report"]["diagnostics"]:
            logger.warning(
                "%s: %s: %s (%s)", note["dataset_uuid"], note["item"], note["message"], note["code"]
            )
        write_export(output, result, overwrite)
        logger.info("Exported %d datasets to %s", len(result["files"]), output)
    except (ValueError, OSError, KeyError, TypeError, RequestException) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
