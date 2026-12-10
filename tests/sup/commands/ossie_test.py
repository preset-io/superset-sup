"""CLI export contract, complete batching, and failure-safe file replacement."""

import copy
import json
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from typer.testing import CliRunner
from yarl import URL

from sup.commands.dataset import app
from sup.commands.ossie import REPORT, SCHEMA_REVISION, VERSION, fetch_export, write_export

UID = "0f5034eb-0809-48cd-8c16-4ed522219dd6"
NAME = UID + ".yaml"
YAML = f"version: {VERSION}\nname: sample\ndatasets:\n- name: orders\n  source: orders\n"


@pytest.fixture
def result():
    return {
        "files": {NAME: YAML},
        "report": {
            "format": "preset-ossie-export",
            "version": VERSION,
            "schema_revision": SCHEMA_REVISION,
            "workspace_url": "https://example.test/",
            "files": [NAME],
            "diagnostics": [
                {
                    "dataset_uuid": UID,
                    "code": "excluded_jinja_metric",
                    "item": "metric",
                    "message": "Excluded metric",
                }
            ],
        },
    }


def test_write_is_deterministic_and_overwrite_removes_stale_files(tmp_path, result):
    target = tmp_path / "osi"
    write_export(target, result, False)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    write_export(target, result, True)
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}
    new = copy.deepcopy(result)
    new_name = str(UUID(int=2)) + ".yaml"
    new["files"] = {new_name: YAML}
    new["report"]["files"] = [new_name]
    write_export(target, new, True)
    assert not (target / NAME).exists()
    assert (target / new_name).exists()


@pytest.mark.parametrize("mode", ["no_overwrite", "foreign", "untracked", "symlink", "workspace"])
def test_existing_content_is_protected(tmp_path, result, mode):
    target = tmp_path / "osi"
    write_export(target, result, False)
    if mode == "foreign":
        (target / REPORT).unlink()
    elif mode == "untracked":
        (target / "notes.txt").write_text("keep")
    elif mode == "symlink":
        target = tmp_path / "link"
        target.symlink_to(tmp_path / "osi")
    elif mode == "workspace":
        result["report"]["workspace_url"] = "https://other.test/"
    with pytest.raises(ValueError):
        write_export(target, result, mode != "no_overwrite")
    assert (tmp_path / "osi" / NAME).read_text() == YAML


def test_failed_publish_rolls_back(tmp_path, result):
    import os

    target = tmp_path / "osi"
    write_export(target, result, False)
    replace = os.replace

    def fail_staging(src, dst):
        if ".stage-" in str(src):
            raise OSError("simulated disk failure")
        return replace(src, dst)

    with patch("sup.commands.ossie.os.replace", side_effect=fail_staging):
        with pytest.raises(OSError, match="simulated"):
            write_export(target, result, True)
    assert (target / NAME).read_text() == YAML
    assert not (tmp_path / ".osi.ossie-lock").exists()


@pytest.mark.parametrize(
    "name", ["../escape.yaml", "/tmp/escape.yaml", "export-report.json", UID.upper() + ".yaml"]
)
def test_invalid_server_filename_never_writes(tmp_path, result, name):
    result["files"] = {name: YAML}
    with pytest.raises(ValueError):
        write_export(tmp_path / "osi", result, False)
    assert list(tmp_path.iterdir()) == []


def test_batching_and_schema_pin():
    client = Mock(baseurl=URL("https://example.test/"))

    def get(url, params, timeout):
        assert str(url) == "https://example.test/api/v1/ossie/export/"
        assert params["skip_jinja_metrics"] == "true"
        assert timeout == 120
        ids = [int(i) for i in params["ids"].split(",")]
        return Mock(
            status_code=200,
            json=lambda: {
                "result": {
                    "version": VERSION,
                    "schema_revision": SCHEMA_REVISION,
                    "files": {str(UUID(int=i)) + ".yaml": YAML for i in ids},
                    "diagnostics": [],
                }
            },
        )

    client.session.get.side_effect = get
    exported = fetch_export(client, list(range(1, 202)), True)
    assert len(exported["files"]) == 201
    assert client.session.get.call_count == 3
    client.session.get.side_effect = None
    client.session.get.return_value = Mock(
        status_code=200, json=lambda: {"result": {"version": "future"}}
    )
    with pytest.raises(ValueError, match="schema revision"):
        fetch_export(client, [1], False)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_http_errors_fail_export(status):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(status_code=status, json=lambda: {"message": "Denied"})
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        fetch_export(client, [1], False)


def test_cli_flags_logging_and_report_are_independent(tmp_path, result):
    runner = CliRunner()
    with patch("sup.commands.ossie.SupContext"), patch(
        "sup.commands.ossie.SupSupersetClient.from_context"
    ) as client, patch("sup.commands.ossie.fetch_export", return_value=result) as fetch:
        normal = runner.invoke(
            app,
            [
                "export-osi",
                "--ids",
                "1",
                "--output",
                str(tmp_path / "normal"),
                "--skip-jinja-metrics",
                "--workspace-id",
                "42",
            ],
        )
        assert normal.exit_code == 0, normal.output
        assert "Excluded metric" in normal.stderr
        fetch.assert_called_once_with(client.return_value.client, [1], True)
        quiet = runner.invoke(
            app,
            [
                "export-osi",
                "--ids",
                "1",
                "--output",
                str(tmp_path / "quiet"),
                "--log-level",
                "error",
            ],
        )
        assert quiet.exit_code == 0, quiet.output
        assert "Excluded metric" not in quiet.stderr
    assert (tmp_path / "normal" / REPORT).read_bytes() == (tmp_path / "quiet" / REPORT).read_bytes()


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--ids", "1", "--all"],
        ["--ids", "1,1"],
        ["--ids", "0"],
        ["--ids", "bad"],
        ["--all", "--log-level", "invalid"],
    ],
)
def test_invalid_cli_selection_fails_before_network(tmp_path, args):
    with patch("sup.commands.ossie.SupSupersetClient.from_context") as client:
        response = CliRunner().invoke(app, ["export-osi", "--output", str(tmp_path / "osi"), *args])
        assert response.exit_code != 0
        client.assert_not_called()


def test_all_uses_paginated_client_and_fetch_failure_leaves_output(tmp_path, result):
    target = tmp_path / "osi"
    write_export(target, result, False)
    with patch("sup.commands.ossie.SupContext"), patch(
        "sup.commands.ossie.SupSupersetClient.from_context"
    ) as client, patch(
        "sup.commands.ossie.fetch_export", side_effect=ValueError("batch failed")
    ) as fetch:
        client.return_value.client.get_resources.return_value = [{"id": 1}, {"id": 2}]
        response = CliRunner().invoke(
            app, ["export-osi", "--all", "--output", str(target), "--overwrite"]
        )
        assert response.exit_code == 1
        client.return_value.client.get_resources.assert_called_once_with("dataset")
        fetch.assert_called_once_with(client.return_value.client, [1, 2], False)
    assert json.loads((target / REPORT).read_text()) == result["report"]
