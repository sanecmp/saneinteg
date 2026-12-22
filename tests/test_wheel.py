"""Check installed-package responses and runner cleanup without external operations."""

import io
import signal
import sqlite3
import subprocess
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError

import pytest

from sanex.storage.activity import ActivityStore

def test_listeners_accept_sign_in_page_and_certificate_rejection(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, static_root: Path, static_responses: list[MagicMock],
    static_assets: dict[str, str],
) -> None:
    rejection = HTTPError("https://127.0.0.1:18443/client/sync", 403, "Forbidden", {}, io.BytesIO())
    opening = Mock(side_effect=[io.BytesIO(b"Sign in"), *static_responses, rejection])
    monkeypatch.setattr(run_script.request, "urlopen", opening)

    run_script.check_listeners(18000, 18443, static_root)

    api_request = opening.call_args.args[0]
    assert api_request.full_url == "https://127.0.0.1:18443/client/sync"
    assert api_request.get_method() == "POST"
    assert api_request.data == b"{}"
    assert rejection.fp.closed
    asset_urls = {call.args[0] for call in opening.call_args_list[1:-1]}
    expected_urls = {
        f"{base_url}/static/{asset}"
        for base_url in ("http://127.0.0.1:18000", "https://127.0.0.1:18443")
        for asset in static_assets
    }
    assert asset_urls == expected_urls
    assert len(opening.call_args_list) == len(expected_urls) + 2

def test_listeners_report_missing_static_and_close_error_response(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, static_root: Path,
) -> None:
    failure = HTTPError("http://127.0.0.1:18000/static/example/app.css", 404, "Not Found", {}, io.BytesIO())
    monkeypatch.setattr(run_script.request, "urlopen", Mock(side_effect=[io.BytesIO(b"Sign in"), failure]))

    with pytest.raises(RuntimeError, match="static asset example/app.css returned HTTP 404"):
        run_script.check_listeners(18000, 18443, static_root)

    assert failure.fp.closed

def test_listeners_refuse_an_empty_static_collection(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(run_script.request, "urlopen", Mock(return_value=io.BytesIO(b"Sign in")))

    with pytest.raises(RuntimeError, match="did not collect any static assets"):
        run_script.check_listeners(18000, 18443, tmp_path)

@pytest.mark.parametrize("invalid_body", [False, True], ids=["wrong-content-type", "empty-body"])
def test_listeners_refuse_static_with_wrong_content(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, static_root: Path,
    static_responses: list[MagicMock], invalid_body: bool,
) -> None:
    response = static_responses[0].__enter__.return_value
    response.headers.get_content_type.return_value = "text/css" if invalid_body else "text/html"
    response.read.return_value = b"" if invalid_body else b"Sign in"
    monkeypatch.setattr(run_script.request, "urlopen", Mock(side_effect=[io.BytesIO(b"Sign in"), *static_responses]))

    with pytest.raises(RuntimeError, match="did not serve static asset example/app.css"):
        run_script.check_listeners(18000, 18443, static_root)

def test_listeners_refuse_an_api_that_accepts_no_certificate(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, static_root: Path, static_responses: list[MagicMock],
) -> None:
    opening = Mock(side_effect=[io.BytesIO(b"Sign in"), *static_responses, io.BytesIO(b"accepted")])
    monkeypatch.setattr(run_script.request, "urlopen", opening)

    with pytest.raises(RuntimeError, match="accepted a client request without a certificate"):
        run_script.check_listeners(18000, 18443, static_root)

def test_listeners_do_not_treat_other_http_errors_as_success(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, static_root: Path, static_responses: list[MagicMock],
) -> None:
    failure = HTTPError("https://127.0.0.1:18443/client/sync", 500, "Server error", {}, io.BytesIO())
    opening = Mock(side_effect=[io.BytesIO(b"Sign in"), *static_responses, failure])
    monkeypatch.setattr(run_script.request, "urlopen", opening)

    with pytest.raises(HTTPError, match="500"):
        run_script.check_listeners(18000, 18443, static_root)

    assert failure.fp.closed

@pytest.mark.parametrize("wait_timeout", [False, True])
def test_wheel_stops_its_server_after_a_failed_check(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wait_timeout: bool,
) -> None:
    server = Mock(pid=12345)
    server.wait.side_effect = [subprocess.TimeoutExpired("sanea", 5), 0] if wait_timeout else [0]
    kill_group = Mock()
    commands = Mock()
    launch = Mock(return_value=server)
    monkeypatch.setattr(run_script.Commands, "run", commands)
    monkeypatch.setattr(run_script.os, "killpg", kill_group)
    monkeypatch.setattr(run_script.subprocess, "Popen", launch)
    monkeypatch.setattr(run_script, "find_available_ports", Mock(return_value=(18000, 18443, 62117)))
    monkeypatch.setattr(run_script, "check_listeners", Mock(side_effect=RuntimeError("listener failed")))

    with pytest.raises(RuntimeError, match="listener failed"):
        run_script.run_wheel(tmp_path / "source", tmp_path, {"SANEA_STATE_DIR": f"{tmp_path / "sanea"}"})

    kill_group.assert_any_call(server.pid, signal.SIGTERM)
    assert kill_group.call_count == 1 + int(wait_timeout)
    server.wait.assert_any_call(timeout=5)
    commands.assert_any_call([f"{tmp_path / "venv" / "bin" / "sanea"}", "update-after", "--verbosity", "0"])
    assert launch.call_args.kwargs["env"]["PYTHON_ENV"] == "production"

    if wait_timeout:
        kill_group.assert_any_call(server.pid, signal.SIGKILL)

@pytest.mark.parametrize(("failure", "exit_code"), [(RuntimeError("check failed"), 1), (KeyboardInterrupt(), 130)])
def test_main_cleans_temporary_state_after_failure(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch,
    failure: BaseException, exit_code: int,
) -> None:
    directories: list[Path] = []
    previous_handler = signal.getsignal(signal.SIGTERM)

    def fail_check(project_root: Path, work_dir: Path, environment: dict[str, str]) -> None:
        directories.append(work_dir)
        raise failure

    monkeypatch.setattr(run_script, "run_wheel", fail_check)

    result = run_script.main(["wheel"])

    assert result == exit_code
    assert len(directories) == 1
    assert not directories[0].exists()
    assert signal.getsignal(signal.SIGTERM) == previous_handler

def test_main_cleans_temporary_state_on_termination(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directories: list[Path] = []
    previous_handler = signal.getsignal(signal.SIGTERM)

    def terminate_check(project_root: Path, work_dir: Path, environment: dict[str, str]) -> None:
        directories.append(work_dir)
        handler = signal.getsignal(signal.SIGTERM)
        handler(signal.SIGTERM, None)

    monkeypatch.setattr(run_script, "run_wheel", terminate_check)

    with pytest.raises(SystemExit, match="143"):
        run_script.main(["wheel"])

    assert len(directories) == 1
    assert not directories[0].exists()
    assert signal.getsignal(signal.SIGTERM) == previous_handler

def test_wheel_releases_first_connection_before_reopening(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    original = ActivityStore.open
    opened: list[ActivityStore] = []

    def open_store(root: Path) -> ActivityStore:
        assert root == tmp_path / "accounts"

        if opened:
            raise OSError("second open failed")

        store = original(root)
        opened.append(store)
        return store

    def execute(commands: object, arguments: list[str], **kwargs: object) -> None:

        if "-c" in arguments and "ActivityStore.open" in arguments[-1]:
            exec(arguments[-1], {})

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ActivityStore, "open", open_store)
    monkeypatch.setattr(run_script.Commands, "run", execute)
    monkeypatch.setattr(run_script, "find_available_ports", lambda: (18000, 18443, 62117))

    with pytest.raises(OSError, match="second open failed"):
        run_script.run_wheel(tmp_path / "source", tmp_path, {})

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].database.connection.execute("SELECT 1")
