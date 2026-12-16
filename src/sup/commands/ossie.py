"""Ossie export transport and transactional directory writer."""

import json
import logging
import os
import shutil
import stat
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import UUID

import prison
import typer
import yaml
from requests.exceptions import RequestException
from typing_extensions import Annotated

from preset_cli.api.clients.superset import SupersetClient
from preset_cli.auth.preset import JWTTokenError
from preset_cli.exceptions import SupersetError
from sup.clients.superset import SupSupersetClient
from sup.config.settings import SupContext

REPORT = "export-report.json"
VERSION = "0.3.0.dev0"
SCHEMA_REVISION = "b8040d4b194741254c2f63b0ecdd2f744862acf7"
logger = logging.getLogger(__name__)


def _terminal(value: Any) -> str:
    """Keep server text on one terminal line, without control/format characters."""
    return "".join(
        char if not unicodedata.category(char).startswith("C") else " " for char in str(value)
    )


def list_dataset_ids(client: SupersetClient) -> List[int]:
    """Detect shifted offset pages before an export can remove existing files."""
    ids: List[int] = []
    seen = set()
    expected = None
    page = 0
    while True:
        query = prison.dumps(
            {
                "order_column": "changed_on_delta_humanized",
                "order_direction": "desc",
                "page": page,
                "page_size": 100,
            }
        )
        response = client.session.get(
            client.baseurl / "api/v1/dataset/",
            params={"q": query},
            timeout=120,
        )
        if response.status_code != 200:
            messages = []
            try:
                failure = response.json()
                if isinstance(failure, dict):
                    errors = failure.get("errors", [])
                    if isinstance(errors, list):
                        messages = [
                            item["message"]
                            for item in errors
                            if isinstance(item, dict) and isinstance(item.get("message"), str)
                        ]
                    if not messages and isinstance(failure.get("message"), str):
                        messages = [failure["message"]]
            except ValueError:
                pass
            raise SupersetError(
                [{"message": message} for message in messages]
                or [{"message": f"Dataset listing failed (HTTP {response.status_code})."}]
            )
        payload = response.json()
        if (
            not isinstance(payload, dict)
            or type(payload.get("count")) is not int
            or payload["count"] < 0
            or not isinstance(payload.get("result"), list)
        ):
            raise ValueError("Invalid dataset listing response: expected count and result list.")
        count, rows = payload["count"], payload["result"]
        if expected is None:
            expected = count
        if count != expected:
            raise ValueError(
                "Dataset list changed during pagination. Retry after the sync finishes."
            )
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
                raise ValueError("Invalid dataset ID in listing response.")
            if row["id"] in seen:
                raise ValueError(
                    "Dataset list changed during pagination. Retry after the sync finishes."
                )
            seen.add(row["id"])
            ids.append(row["id"])
        if len(ids) > expected or (not rows and len(ids) != expected):
            raise ValueError(
                "Dataset list changed during pagination. Retry after the sync finishes."
            )
        if not rows:
            return ids
        page += 1


def _batch_result(payload: Any, batch: List[int]) -> Dict[str, Any]:
    """Validate response identity before trusting files or exclusion accounting."""
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        raise ValueError("Invalid export response: expected a result object.")
    result = payload["result"]
    if result.get("version") != VERSION or result.get("schema_revision") != SCHEMA_REVISION:
        raise ValueError(
            "Unsupported Ossie schema revision. "
            f"CLI supports {VERSION} ({SCHEMA_REVISION}); "
            f"server returned {_terminal(result.get('version', 'missing'))} "
            f"({_terminal(result.get('schema_revision', 'missing'))}). "
            "Use a CLI release that supports this server revision."
        )
    if (
        not isinstance(result.get("files"), dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in result["files"].items())
        or not isinstance(result.get("datasets"), list)
        or not isinstance(result.get("diagnostics"), list)
    ):
        raise ValueError("Invalid export response: expected files, datasets, and diagnostics.")
    accounted: List[int] = []
    filenames: List[str] = []
    for item in result["datasets"]:
        if (
            not isinstance(item, dict)
            or type(item.get("id")) is not int
            or not isinstance(item.get("uuid"), str)
            or item.get("file") != item["uuid"] + ".yaml"
        ):
            raise ValueError("Invalid dataset index in export response.")
        accounted.append(item["id"])
        filenames.append(item["file"])
    for note in result["diagnostics"]:
        if not isinstance(note, dict) or not all(
            isinstance(note.get(key), str) for key in ("dataset_uuid", "code", "item", "message")
        ):
            raise ValueError("Invalid diagnostic in export response.")
        if note["code"] == "excluded_dataset":
            value = note.get("dataset_id")
            # The initial server used string IDs; accept both representations.
            if (
                isinstance(value, str)
                and value.isascii()
                and value.isdecimal()
                and len(value) <= 18
            ):
                value = int(value)
            if type(value) is not int:
                raise ValueError("Invalid excluded dataset ID in export response.")
            accounted.append(value)
    if (
        len(accounted) != len(set(accounted))
        or set(accounted) != set(batch)
        or len(filenames) != len(set(filenames))
        or set(filenames) != set(result["files"])
    ):
        raise ValueError("Server returned missing, duplicate, or unexpected dataset IDs/files.")
    return result


def fetch_export(
    client: SupersetClient,
    ids: List[int],
    skip_jinja_metrics: bool,
) -> Dict[str, Any]:
    """Fetch every batch before any output changes; never swallow API failures."""
    if not ids or len(set(ids)) != len(ids) or any(value <= 0 for value in ids):
        raise ValueError("Select at least one unique positive dataset ID.")
    files: Dict[str, str] = {}
    diagnostics: List[Dict[str, Any]] = []
    index: List[Dict[str, Any]] = []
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
                requirement = (
                    "OSI export requires Preset superset-shell with the export endpoint enabled; "
                    "standard Apache Superset does not provide it. "
                    "The feature may be disabled or a dataset may be inaccessible. "
                    "Preset users can contact Preset support or check dataset access."
                )
                message = f"{requirement} {message}".strip()
            raise ValueError(f"Ossie export failed (HTTP {response.status_code}). {message}")
        result = _batch_result(response.json(), batch)
        if set(files).intersection(result["files"]):
            raise ValueError("Server returned duplicate dataset files across batches.")
        index.extend(result.get("datasets", []))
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
            "datasets": sorted(index, key=lambda item: item["id"]),
        },
    }


def _validate_files(files: Dict[str, str]) -> None:
    for name, content in files.items():
        try:
            uid = str(UUID(name.removesuffix(".yaml")))
        except ValueError as error:
            raise ValueError("Invalid dataset filename in export response.") from error
        if name != f"{uid}.yaml":
            raise ValueError("Invalid dataset filename in export response.")
        try:
            document = yaml.safe_load(content)
        except yaml.YAMLError as error:
            raise ValueError("Invalid YAML document in export response.") from error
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
            empty_output = not any(output.iterdir())
            if empty_output:
                previous = None
            elif report_path.is_symlink() or not report_path.is_file():
                raise ValueError("Refusing to replace a directory without an export report.")
            else:
                previous = json.loads(report_path.read_text(encoding="utf-8"))
            if not empty_output:
                if (
                    not isinstance(previous, dict)
                    or not isinstance(previous.get("files"), list)
                    or not all(isinstance(name, str) for name in previous["files"])
                ):
                    raise ValueError("Invalid export report structure in output directory.")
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
            staging.chmod(stat.S_IMODE(output.stat().st_mode))
        else:
            # mkdir applies the process umask without temporarily changing it.
            mode_probe = staging / ".mode"
            mode_probe.mkdir(mode=0o777)
            staging.chmod(stat.S_IMODE(mode_probe.stat().st_mode))
            mode_probe.rmdir()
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
            _cleanup_directory(backup)
    finally:
        try:
            if staging is not None:
                _cleanup_directory(staging)
        finally:
            try:
                lock.rmdir()
            except OSError:
                logger.warning(
                    "Could not remove export lock %s; inspect it before retrying.", _terminal(lock)
                )


def _cleanup_directory(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError:
        logger.warning(
            "Could not remove temporary export directory %s; inspect it before cleanup.",
            _terminal(path),
        )


def _parse_ids(value: str) -> List[int]:
    parts = [part.strip() for part in value.split(",")]
    if any(not p.isascii() or not p.isdecimal() or len(p) > 18 or int(p) <= 0 for p in parts):
        raise ValueError("Supply comma-separated positive dataset IDs, for example: --ids 12,34.")
    values = [int(part) for part in parts]
    if len(set(values)) != len(values):
        raise ValueError("Dataset IDs must be unique.")
    return values


def export_osi(
    output: Annotated[Path, typer.Option("--output", help="Dedicated export directory.")],
    ids: Annotated[
        Optional[str], typer.Option("--ids", help="Comma-separated dataset IDs.")
    ] = None,
    all_datasets: Annotated[
        bool, typer.Option("--all", help="Export all accessible datasets.")
    ] = False,
    workspace_id: Annotated[
        Optional[int],
        typer.Option(
            "--workspace-id", "-w", help="Preset workspace ID; overrides SUP_WORKSPACE_ID."
        ),
    ] = None,
    skip_jinja_metrics: Annotated[
        bool,
        typer.Option(
            "--skip-jinja-metrics",
            help="Exclude metrics with Jinja templates and record them in the report.",
        ),
    ] = False,
    allow_exclusions: Annotated[
        bool,
        typer.Option(
            "--allow-exclusions",
            help="Allow excluded datasets. Overwrite removes their old YAML files, "
            "even if none remain.",
        ),
    ] = False,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Replace a previous export from the same workspace.")
    ] = False,
    exclude_ids: Annotated[
        Optional[str], typer.Option("--exclude-ids", help="Comma-separated dataset IDs to exclude.")
    ] = None,
    log_level: Annotated[
        str, typer.Option("--log-level", help="debug, info, warning, error.")
    ] = "info",
) -> None:
    """Export semantics to the Open Semantic Interchange (OSI) format.

    Writes one Ossie YAML file per dataset and export-report.json with a dataset
    index and exclusions. Requires Preset superset-shell with OSI export enabled;
    standard Apache Superset does not provide this endpoint. No local conversion
    fallback is available. Contact Preset support to enable this feature.
    Dataset exclusions fail the run without changing output unless
    --allow-exclusions is set. --skip-jinja-metrics only permits metric exclusions.
    """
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
        selection = [] if all_datasets else _parse_ids(ids or "")
        exclusions = _parse_ids(exclude_ids) if exclude_ids is not None else []
        if not all_datasets and (
            not selection or len(set(selection)) != len(selection) or min(selection) <= 0
        ):
            raise ValueError("Supply unique positive dataset IDs.")
        client = SupSupersetClient.from_context(
            SupContext(), workspace_id, persist_context=False
        ).client
        if all_datasets:
            selection = list_dataset_ids(client)
        selection = [value for value in selection if value not in exclusions]
        if not selection:
            raise ValueError(
                "No visible datasets match the selection after exclusions; "
                "existing output was not changed."
            )
        result = fetch_export(client, selection, skip_jinja_metrics)
        result["report"]["excluded_ids"] = sorted(exclusions)
        for note in result["report"]["diagnostics"]:
            logger.log(
                logging.DEBUG if note.get("level") == "info" else logging.WARNING,
                "%s (ID %s): %s: %s (%s)",
                _terminal(note.get("dataset_name", note["dataset_uuid"])),
                _terminal(note.get("dataset_id", "unknown")),
                _terminal(note["item"]),
                _terminal(note["message"]),
                _terminal(note["code"]),
            )
        excluded = [
            note for note in result["report"]["diagnostics"] if note["code"] == "excluded_dataset"
        ]
        if excluded and not allow_exclusions:
            labels = ", ".join(
                f"{_terminal(note.get('dataset_name', note['dataset_uuid']))} "
                f"(ID {_terminal(note.get('dataset_id', 'unknown'))})"
                for note in excluded
            )
            raise ValueError(
                f"Dataset exclusions prevent export: {labels}. Existing output was not changed. "
                "Fix these datasets, use --exclude-ids, or explicitly accept their removal "
                "with --allow-exclusions."
            )
        write_export(output, result, overwrite)
        logger.info("Exported %d datasets to %s", len(result["files"]), output)
    except JWTTokenError as error:
        typer.echo(
            "Error: Preset authentication failed. Check your API token and secret.", err=True
        )
        raise typer.Exit(1) from error
    except SupersetError as error:
        messages = "; ".join(
            _terminal(item.get("message", "Request failed")) for item in error.errors
        )
        typer.echo(f"Error: Dataset listing failed. {messages}", err=True)
        raise typer.Exit(1) from error
    except (KeyError, TypeError) as error:
        typer.echo("Error: Invalid export response or export report structure.", err=True)
        raise typer.Exit(1) from error
    except (ValueError, OSError, RequestException) as error:
        typer.echo(f"Error: {_terminal(error)}", err=True)
        raise typer.Exit(1) from error
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
