"""CLI export contract, complete batching, and failure-safe file replacement."""

import copy
import json
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from typer.testing import CliRunner
from yarl import URL

from sup.commands.dataset import app
from sup.commands.ossie import (
    REPORT,
    SCHEMA_REVISION,
    VERSION,
    fetch_export,
    list_dataset_ids,
    write_export,
)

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
                    "datasets": [
                        {"id": i, "uuid": str(UUID(int=i)), "file": str(UUID(int=i)) + ".yaml"}
                        for i in ids
                    ],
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


@pytest.mark.parametrize("message", ["", "Not found", "Dataset unavailable"])
def test_missing_endpoint_explains_shell_requirement(message):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(
        status_code=404, json=lambda: {"message": message}
    )
    with pytest.raises(ValueError) as error:
        fetch_export(client, [1], False)
    assert "requires Preset superset-shell" in str(error.value)
    assert "standard Apache Superset does not provide it" in str(error.value)
    assert "dataset may be inaccessible" in str(error.value)
    if message:
        assert message in str(error.value)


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
        assert "Excluded metric" in normal.output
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
        assert "Excluded metric" not in quiet.output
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
        client.return_value.client.session.get.side_effect = [
            Mock(
                ok=True,
                status_code=200,
                json=lambda: {"count": 2, "result": [{"id": 1}, {"id": 2}]},
            ),
            Mock(ok=True, status_code=200, json=lambda: {"count": 2, "result": []}),
        ]
        response = CliRunner().invoke(
            app, ["export-osi", "--all", "--output", str(target), "--overwrite"]
        )
        assert response.exit_code == 1
        assert client.return_value.client.session.get.call_count == 2
        fetch.assert_called_once_with(client.return_value.client, [1, 2], False)
    assert json.loads((target / REPORT).read_text()) == result["report"]


def test_overwrite_keeps_directory_permissions(tmp_path, result):
    import stat

    target = tmp_path / "osi"
    write_export(target, result, False)
    target.chmod(0o755)
    write_export(target, result, True)
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_new_directory_obeys_umask(tmp_path, result):
    import os
    import stat

    old = os.umask(0o027)
    try:
        write_export(tmp_path / "osi", result, False)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "osi").stat().st_mode) == 0o750


def test_bad_id_has_actionable_message_before_auth(tmp_path):
    with patch("sup.commands.ossie.SupSupersetClient.from_context") as client:
        response = CliRunner().invoke(
            app, ["export-osi", "--ids", "abc", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 1
    assert "comma-separated positive dataset IDs" in response.output
    assert "invalid literal" not in response.output
    client.assert_not_called()


def test_auth_error_has_no_traceback(tmp_path):
    from preset_cli.auth.preset import JWTTokenError

    with patch(
        "sup.commands.ossie.SupSupersetClient.from_context",
        side_effect=JWTTokenError("Unable to fetch JWT"),
    ):
        response = CliRunner().invoke(
            app, ["export-osi", "--ids", "1", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 1
    assert "Check your API token and secret" in response.output
    assert "Traceback" not in response.output


def test_all_empty_and_excluded_selection(tmp_path):
    with patch("sup.commands.ossie.SupSupersetClient.from_context") as factory:
        factory.return_value.client.session.get.side_effect = [
            Mock(ok=True, status_code=200, json=lambda: {"count": 1, "result": [{"id": 1}]}),
            Mock(ok=True, status_code=200, json=lambda: {"count": 1, "result": []}),
        ]
        response = CliRunner().invoke(
            app, ["export-osi", "--all", "--exclude-ids", "1", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 1
    assert "No visible datasets match" in response.output
    assert factory.call_args.kwargs["persist_context"] is False


def test_skipped_dataset_is_accounted_for_and_report_can_be_written(tmp_path):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value.status_code = 200
    client.session.get.return_value.json.return_value = {
        "result": {
            "version": VERSION,
            "schema_revision": SCHEMA_REVISION,
            "files": {},
            "diagnostics": [
                {
                    "dataset_uuid": UID,
                    "dataset_id": "1",
                    "dataset_name": "orders",
                    "code": "excluded_dataset",
                    "item": "orders",
                    "message": "Unsupported Jinja",
                }
            ],
            "datasets": [],
        }
    }
    result = fetch_export(client, [1], True)
    write_export(tmp_path / "osi", result, False)
    assert (
        json.loads((tmp_path / "osi" / REPORT).read_text())["diagnostics"][0]["dataset_id"] == "1"
    )


def test_help_explains_output_and_options():
    response = CliRunner().invoke(app, ["export-osi", "--help"], color=False)
    assert response.exit_code == 0
    assert "Open Semantic Interchange" in response.output
    assert "Contact Preset support" in response.output
    assert "Exclude metrics with Jinja" in response.output
    assert "Replace a previous export" in response.output


@pytest.mark.parametrize("all_skipped", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_dataset_exclusions_require_opt_in_before_overwrite(tmp_path, result, all_skipped, allow):
    target = tmp_path / "osi"
    write_export(target, result, False)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    exported = copy.deepcopy(result)
    if all_skipped:
        exported["files"] = {}
        exported["report"]["files"] = []
    exported["report"]["diagnostics"] = [
        {
            "dataset_uuid": UID,
            "dataset_id": "12",
            "dataset_name": "certified_orders",
            "code": "excluded_dataset",
            "item": "certified_orders",
            "message": "Jinja in SQL",
        }
    ]
    args = ["export-osi", "--all", "--overwrite", "--output", str(target), "--log-level", "error"]
    if allow:
        args.append("--allow-exclusions")
    with patch("sup.commands.ossie.SupSupersetClient.from_context") as factory, patch(
        "sup.commands.ossie.fetch_export", return_value=exported
    ):
        factory.return_value.client.session.get.side_effect = [
            Mock(ok=True, status_code=200, json=lambda: {"count": 1, "result": [{"id": 12}]}),
            Mock(ok=True, status_code=200, json=lambda: {"count": 1, "result": []}),
        ]
        response = CliRunner().invoke(app, args)
    if allow:
        assert response.exit_code == 0, response.output
        assert (target / NAME).exists() is not all_skipped
    else:
        assert response.exit_code == 1
        assert "certified_orders (ID 12)" in response.output
        assert "--allow-exclusions" in response.output
        assert before == {p.name: p.read_bytes() for p in target.iterdir()}


def listing_client(pages):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.side_effect = [
        Mock(ok=True, status_code=200, json=Mock(return_value=page)) for page in pages
    ]
    return client


def test_listing_counts_and_all_pages_are_checked():
    import prison

    client = listing_client(
        [
            {"count": 3, "result": [{"id": 3}, {"id": 2}]},
            {"count": 3, "result": [{"id": 1}]},
            {"count": 3, "result": []},
        ]
    )
    assert list_dataset_ids(client) == [3, 2, 1]
    assert [
        prison.loads(c.kwargs["params"]["q"])["page"] for c in client.session.get.call_args_list
    ] == [0, 1, 2]


@pytest.mark.parametrize(
    "later",
    [
        {"count": 2, "result": [{"id": 1}]},  # delete shifts the offset
        {"count": 3, "result": [{"id": 2}, {"id": 1}]},  # edit duplicates a row
        {"count": 3, "result": []},  # incomplete listing despite stable count
        {"count": 4, "result": [{"id": 4}]},  # insertion while listing
    ],
)
def test_changed_listing_fails_before_overwriting(tmp_path, result, later):
    target = tmp_path / "osi"
    write_export(target, result, False)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    client = listing_client([{"count": 3, "result": [{"id": 3}, {"id": 2}]}, later])
    with patch(
        "sup.commands.ossie.SupSupersetClient.from_context", return_value=Mock(client=client)
    ), patch("sup.commands.ossie.fetch_export") as fetch:
        response = CliRunner().invoke(
            app, ["export-osi", "--all", "--output", str(target), "--overwrite"]
        )
    assert response.exit_code == 1
    assert "Dataset list changed" in response.output
    assert "Retry after the sync finishes" in response.output
    fetch.assert_not_called()
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}


@pytest.mark.parametrize("status", [401, 403, 500])
def test_listing_api_errors_have_no_traceback_or_payload(tmp_path, status, caplog):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(
        ok=False,
        status_code=status,
        headers={"content-type": "application/json"},
        json=lambda: {"errors": [{"message": "Access denied", "extra": {"secret": "do-not-log"}}]},
    )
    with patch(
        "sup.commands.ossie.SupSupersetClient.from_context", return_value=Mock(client=client)
    ):
        response = CliRunner().invoke(
            app, ["export-osi", "--all", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 1
    assert "Access denied" in response.output
    assert "Traceback" not in response.output
    assert "do-not-log" not in response.output
    assert "do-not-log" not in caplog.text


def test_invalid_yaml_has_safe_cli_error_and_preserves_output(tmp_path, result):
    target = tmp_path / "osi"
    write_export(target, result, False)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    result["files"][NAME] = "secret: [do-not-log"
    with patch("sup.commands.ossie.SupSupersetClient.from_context"), patch(
        "sup.commands.ossie.fetch_export", return_value=result
    ):
        response = CliRunner().invoke(
            app, ["export-osi", "--ids", "1", "--output", str(target), "--overwrite"]
        )
    assert response.exit_code == 1
    assert "Invalid YAML document" in response.output
    assert "do-not-log" not in response.output
    assert "Traceback" not in response.output
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}


def response_result():
    return {
        "version": VERSION,
        "schema_revision": SCHEMA_REVISION,
        "files": {NAME: YAML},
        "datasets": [{"id": 1, "uuid": UID, "file": NAME}],
        "diagnostics": [],
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_id",
        "duplicate_id",
        "wrong_file",
        "missing_index",
        "wrong_excluded_id",
        "duplicate_excluded_id",
    ],
)
def test_batch_identity_is_checked_not_only_counts(mutation):
    data = response_result()
    if mutation == "wrong_id":
        data["datasets"][0]["id"] = 2
    elif mutation == "duplicate_id":
        data["datasets"].append(data["datasets"][0].copy())
    elif mutation == "wrong_file":
        data["files"] = {str(UUID(int=9)) + ".yaml": YAML}
    elif mutation == "missing_index":
        data["datasets"] = []
    else:
        data["files"], data["datasets"] = {}, []
        note = {
            "dataset_id": 2 if mutation == "wrong_excluded_id" else 1,
            "dataset_uuid": UID,
            "code": "excluded_dataset",
            "item": "orders",
            "message": "excluded",
        }
        data["diagnostics"] = [note] if mutation == "wrong_excluded_id" else [note, note.copy()]
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(status_code=200, json=lambda: {"result": data})
    with pytest.raises(ValueError, match="dataset IDs/files"):
        fetch_export(client, [1], False)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"result": {}},
        {"result": {"version": VERSION, "schema_revision": SCHEMA_REVISION}},
        {"result": []},
    ],
)
def test_malformed_response_has_actionable_cli_error(tmp_path, payload):
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(status_code=200, json=lambda: payload)
    with patch(
        "sup.commands.ossie.SupSupersetClient.from_context", return_value=Mock(client=client)
    ):
        response = CliRunner().invoke(
            app, ["export-osi", "--ids", "1", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 1
    assert "Error: " in response.output
    assert "response" in response.output or "schema revision" in response.output
    assert "Traceback" not in response.output
    assert "Error: '" not in response.output


def test_schema_mismatch_names_both_revisions():
    client = Mock(baseurl=URL("https://example.test/"))
    client.session.get.return_value = Mock(
        status_code=200,
        json=lambda: {"result": {"version": "future", "schema_revision": "new-revision"}},
    )
    with pytest.raises(ValueError) as error:
        fetch_export(client, [1], False)
    for expected in [VERSION, SCHEMA_REVISION, "future", "new-revision"]:
        assert expected in str(error.value)


def test_lock_blocks_second_writer_and_preserves_output(tmp_path, result):
    target = tmp_path / "osi"
    write_export(target, result, False)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    lock = tmp_path / ".osi.ossie-lock"
    lock.mkdir()
    with pytest.raises(ValueError, match="Another export holds"):
        write_export(target, result, True)
    assert lock.is_dir()
    assert before == {p.name: p.read_bytes() for p in target.iterdir()}


def test_backup_cleanup_failure_warns_after_success_and_releases_lock(tmp_path, result, caplog):
    target = tmp_path / "osi"
    write_export(target, result, False)
    with patch("sup.commands.ossie.shutil.rmtree", side_effect=PermissionError("cleanup failed")):
        write_export(target, result, True)
    assert (target / NAME).read_text() == YAML
    assert "Could not remove temporary export directory" in caplog.text
    assert not (tmp_path / ".osi.ossie-lock").exists()


def test_staging_cleanup_failure_does_not_mask_publish_error_or_keep_lock(tmp_path, result, caplog):
    target = tmp_path / "osi"
    with patch("sup.commands.ossie.os.replace", side_effect=OSError("publish failed")), patch(
        "sup.commands.ossie.shutil.rmtree", side_effect=PermissionError("cleanup failed")
    ):
        with pytest.raises(OSError, match="publish failed"):
            write_export(target, result, False)
    assert not target.exists()
    assert not (tmp_path / ".osi.ossie-lock").exists()
    assert "Could not remove temporary export directory" in caplog.text


def test_empty_directory_can_be_used_with_overwrite(tmp_path, result):
    target = tmp_path / "osi"
    target.mkdir()
    write_export(target, result, True)
    assert (target / NAME).read_text() == YAML


def test_terminal_controls_are_removed_from_diagnostics(tmp_path, result):
    note = result["report"]["diagnostics"][0]
    note.update(
        dataset_name="orders\x1b[2J\nforged",
        item="metric\rforged",
        message="warning\x00hidden",
        dataset_id="1\u202eforged",
    )
    with patch("sup.commands.ossie.SupSupersetClient.from_context"), patch(
        "sup.commands.ossie.fetch_export", return_value=result
    ):
        response = CliRunner().invoke(
            app, ["export-osi", "--ids", "1", "--output", str(tmp_path / "osi")]
        )
    assert response.exit_code == 0
    for control in ["\x1b", "\r", "\x00", "\u202e", "orders\n"]:
        assert control not in response.output


@pytest.mark.parametrize("report", [None, [], {"format": "preset-ossie-export"}])
def test_invalid_existing_report_never_authorizes_replacement(tmp_path, result, report):
    target = tmp_path / "osi"
    target.mkdir()
    (target / REPORT).write_text(json.dumps(report))
    (target / "keep.txt").write_text("customer file")
    with pytest.raises(ValueError, match="Invalid export report"):
        write_export(target, result, True)
    assert (target / "keep.txt").read_text() == "customer file"
    assert not (tmp_path / ".osi.ossie-lock").exists()
