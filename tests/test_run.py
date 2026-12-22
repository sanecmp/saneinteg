"""Check runner commands, local settings and resource isolation without external operations."""

import os
import signal
import subprocess
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock

import pytest

@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize("retained", [False, True])
def test_tests_forward_arguments_preserve_exit_code_and_isolate_state(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, exit_code: int, retained: bool,
) -> None:
    observed = Mock()
    previous_handler = signal.getsignal(signal.SIGTERM)
    parent = runner_workspace / "runs"
    monkeypatch.setenv("SANECMP_INTEGRATION_STATE_DIR", f"{parent}" if retained else "")
    monkeypatch.setenv("SANEA_DATABASE_PATH", f"{tmp_path / "must-not-be-used.sqlite3"}")
    monkeypatch.setenv("PYTHON_ENV", "production")
    monkeypatch.chdir(tmp_path)

    def execute(commands: Any, arguments: Sequence[str]) -> None:
        observed(list(arguments), commands.cwd, dict(commands.environment))

        if exit_code:
            raise subprocess.CalledProcessError(exit_code, arguments)

    monkeypatch.setattr(run_script.Commands, "run", execute)

    result = run_script.main(["tests", "-q", "-k", "client"])

    assert result == exit_code
    command, cwd, environment = observed.call_args.args
    assert command == ["uv", "run", "--python", "3.12", "--group", "tests", "pytest", "-q", "-k", "client"]
    assert cwd == runner_workspace
    assert Path.cwd() == tmp_path
    assert environment["PYTHON_ENV"] == "testing"
    state_dir = Path(environment["SANECMP_INTEGRATION_STATE_DIR"])
    assert environment["SANEA_STATE_DIR"] == f"{state_dir / "sanea"}"
    assert environment["SANEA_DATABASE_PATH"] == f"{state_dir / "sanea" / "sanea.sqlite3"}"
    assert environment["SANEA_PKI_DIR"] == f"{state_dir / "sanea" / "pki"}"
    assert state_dir.exists() is retained
    assert (state_dir.parent == parent) is retained
    assert (runner_workspace / ".env").read_bytes() == (runner_workspace / ".env.example").read_bytes()
    assert signal.getsignal(signal.SIGTERM) == previous_handler

def test_environment_reads_local_config_preserves_it_and_prefers_inherited_values(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = runner_workspace / ".env"
    content = "SANEA_HTTP_PORT=18100\nSANECMP_DEVELOPMENT_STATE_DIR=.state/runs\n"
    env_file.write_text(content, encoding="utf-8")
    monkeypatch.setenv("SANEA_HTTP_PORT", "18101")
    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/runner-environment")

    environment = run_script.load_environment(runner_workspace)

    assert environment["SANEA_HTTP_PORT"] == "18101"
    assert environment["SANEA_HTTPS_PORT"] == "18443"
    assert environment["SANECMP_DEVELOPMENT_STATE_DIR"] == ".state/runs"
    assert "VIRTUAL_ENV" not in environment
    assert "SANECMP_DEVELOPMENT_STATE_DIR" not in os.environ
    assert env_file.read_text(encoding="utf-8") == content

def test_development_prepares_tools_and_registers_before_starting_safe_service(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = Mock()
    monkeypatch.setenv("SANECMP_DEVELOPMENT_STATE_DIR", f"{runner_workspace / "runs"}")
    server = Mock(pid=12345)
    server.poll.return_value = None
    server.wait.return_value = 0
    kill_group = Mock()
    content = (runner_workspace / ".env.example").read_text(encoding="utf-8").replace("18000", "18102")
    (runner_workspace / ".env").write_text(content, encoding="utf-8")

    def execute(
        commands: Any, arguments: Sequence[str], *, cwd: Path | None = None, input_data: bytes | None = None,
    ) -> None:
        observed(list(arguments), cwd or commands.cwd, dict(commands.environment), input_data)

    def start_server(command: Sequence[str], **options: Any) -> Mock:
        assert options["stdout"] == subprocess.PIPE
        reader, writer = os.pipe()
        server.stdout = os.fdopen(reader, "rb")

        with os.fdopen(writer, "wb") as stream:
            stream.write(b"SANEA_REGISTRATION_CODE=ABCD-EFGH\n")

        options["stderr"].write(b"Starting sanea...\n")
        return server

    launch = Mock(side_effect=start_server)
    monkeypatch.setattr(run_script.Commands, "run", execute)
    monkeypatch.setattr(run_script.subprocess, "Popen", launch)
    monkeypatch.setattr(run_script.os, "killpg", kill_group)

    result = run_script.main(["develop"])

    assert result == 0
    calls = observed.call_args_list
    assert len(calls) == 6
    assert calls[0].args[:2] == (["ma", "up", "--tool"], runner_workspace / "components" / "sanex")
    assert calls[1].args[:2] == (["ma", "up", "--tool"], runner_workspace / "components" / "sanea")
    assert calls[2].args[0] == ["sanea", "migrate", "--noinput"]
    assert calls[3].args[0][:3] == ["sanea", "shell", "--command"]
    assert calls[4].args[0][-2:] == ["register", "-"]
    assert calls[4].args[3] == b"ABCD-EFGH\n"
    assert server.stdout.closed
    assert calls[5].args[0] == [*calls[4].args[0][:-2], "service"]
    assert calls[5].args[0][:3] == ["sanex", "develop", "--state-dir"]
    assert launch.call_args.args[0] == ["sanea", "serve", "--open-registration"]
    assert launch.call_args.kwargs["cwd"] == runner_workspace
    assert launch.call_args.kwargs["start_new_session"] is True
    environment = calls[0].args[2]
    assert environment["PYTHON_ENV"] == "development"
    assert environment["SANEA_HTTP_PORT"] == "18102"
    assert Path(launch.call_args.kwargs["stderr"].name).read_bytes() == b"Starting sanea...\n"
    kill_group.assert_called_once_with(server.pid, signal.SIGTERM)
    server.wait.assert_called_once_with(timeout=5)

@pytest.mark.parametrize(("chunks", "message"), [
    pytest.param([b""], "sanea stopped", id="stopped"),
    pytest.param([], "Timed out", id="timeout"),
    pytest.param([b"unexpected=ABCD-EFGH\n"], "Invalid", id="malformed"),
    pytest.param([b"X" * 128, b"X"], "Invalid", id="too-long"),
])
def test_development_registration_does_not_disclose_invalid_messages(
    run_script: ModuleType, monkeypatch: pytest.MonkeyPatch, chunks: list[bytes], message: str,
) -> None:
    monkeypatch.setattr(run_script.select, "select", Mock(return_value=(chunks, [], [])))
    monkeypatch.setattr(run_script.os, "read", Mock(side_effect=chunks))

    with pytest.raises(RuntimeError, match=message) as raised:
        run_script.read_registration_code(Mock())

    assert "ABCD-EFGH" not in f"{raised.value}"

@pytest.mark.parametrize("command", ["develop", "wheel"])
def test_non_test_commands_reject_extra_arguments_before_creating_local_files(
    run_script: ModuleType, runner_workspace: Path, command: str,
) -> None:

    with pytest.raises(SystemExit, match="2"):
        run_script.main([command, "--unexpected"])

    assert not (runner_workspace / ".env").exists()

def test_wheel_isolates_account_storage_and_propagates_open_failure(
    run_script: ModuleType, runner_workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("SANEX_STATE_DIR", f"{tmp_path / "real"}")
    monkeypatch.setenv("SANEX_ACCOUNTS_ROOT", f"{tmp_path / "real" / "accounts"}")
    observed: list[Path] = []

    def execute(commands: Any, arguments: Sequence[str], **kwargs: Any) -> None:
        assert "SANEX_STATE_DIR" not in commands.environment
        assert "SANEX_ACCOUNTS_ROOT" not in commands.environment

        if "-c" in arguments and "ActivityStore.open" in arguments[-1]:
            observed.append(commands.cwd)
            raise subprocess.CalledProcessError(7, arguments)

    monkeypatch.setattr(run_script.Commands, "run", execute)
    monkeypatch.setattr(run_script, "find_available_ports", lambda: (18000, 18443, 62117))

    assert run_script.main(["wheel"]) == 7
    assert len(observed) == 1
    assert not observed[0].exists()
    assert not (tmp_path / "real").exists()
