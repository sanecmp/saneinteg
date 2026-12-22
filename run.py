#!/usr/bin/env -S uv run --script --python 3.12
# /// script
# requires-python = ">=3.12"
# dependencies = ["envbox>=2.0.1,<3"]
# ///
"""Run isolated development, integration tests and installed-package checks."""

import argparse
import json
import logging
import os
import select
import signal
import socket
import ssl
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep
from types import FrameType
from typing import BinaryIO
from urllib import error, request

from envbox import read_envfile

PROJECT_ROOT = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)

@dataclass
class Commands:
    """Run child processes and stop their process groups on every exit path."""

    cwd: Path
    environment: Mapping[str, str]

    @contextmanager
    def start(
        self, command: Sequence[str], *, cwd: Path | None = None,
        stdin: int | None = None, stdout: BinaryIO | int | None = None, stderr: BinaryIO | int | None = None,
    ) -> Iterator[subprocess.Popen[bytes]]:
        """Start a separate process group and stop it when the caller leaves."""
        process = subprocess.Popen(
            command, cwd=cwd or self.cwd, env=self.environment, start_new_session=True,
            stdin=stdin, stdout=stdout, stderr=stderr if stderr is not None or stdout is None else subprocess.STDOUT,
        )

        try:
            yield process

        finally:

            try:
                os.killpg(process.pid, signal.SIGTERM)

            except ProcessLookupError:
                pass

            try:
                process.wait(timeout=5)

            except subprocess.TimeoutExpired:

                try:
                    os.killpg(process.pid, signal.SIGKILL)

                except ProcessLookupError:
                    pass

                process.wait()

    def run(
        self, command: Sequence[str], *, cwd: Path | None = None,
        stdout: BinaryIO | int | None = None, input_data: bytes | None = None,
    ) -> None:
        """Run a command to completion and report a nonzero exit status."""

        stdin = subprocess.PIPE if input_data is not None else None

        with self.start(command, cwd=cwd, stdin=stdin, stdout=stdout) as process:

            if input_data is not None:
                process.communicate(input_data)

            exit_code = process.wait()

            if exit_code:
                raise subprocess.CalledProcessError(exit_code, command)

def load_environment(project_root: Path) -> dict[str, str]:
    """Load local overrides without passing the runner environment to children."""
    env_file = project_root / ".env"

    if not env_file.exists():
        env_file.write_text((project_root / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")

    environment = {**read_envfile(project_root / ".env.example"), **read_envfile(env_file), **os.environ}
    # Child commands select their own environments, not the uv script environment.
    environment.pop("VIRTUAL_ENV", None)
    return environment

@contextmanager
def run_directory(project_root: Path, command: str, parent: str | None) -> Iterator[Path]:
    """Provide temporary state, retaining it only when a parent directory is selected."""

    if parent:
        parent_dir = project_root / Path(parent).expanduser()
        parent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        yield Path(mkdtemp(prefix="run-", dir=parent_dir))

    else:

        with TemporaryDirectory(prefix=f"saneinteg-{command}-") as directory:
            yield Path(directory)

def read_registration_code(stream: BinaryIO) -> bytes:
    """Read the single registration message from the server's private stdout pipe."""
    deadline = monotonic() + 30
    message = bytearray()

    while (remaining := deadline - monotonic()) > 0:

        if not select.select([stream], [], [], remaining)[0]:
            break

        if not (chunk := os.read(stream.fileno(), 128)):
            raise RuntimeError("sanea stopped before registration became available")

        message.extend(chunk)
        line, newline, _ = message.partition(b"\n")

        if len(line) > 128:
            raise RuntimeError("Invalid sanea registration message")

        if newline:
            key, _, code = line.partition(b"=")

            if key != b"SANEA_REGISTRATION_CODE" or not code:
                raise RuntimeError("Invalid sanea registration message")

            return bytes(code)

    raise RuntimeError("Timed out waiting for the sanea registration code")

def develop(project_root: Path, work_dir: Path, environment: dict[str, str]) -> None:
    """Start both applications with isolated state and register the development client."""
    execute = Commands(project_root, environment)

    for component in ("sanex", "sanea"):
        execute.run(["ma", "up", "--tool"], cwd=project_root / "components" / component)

    execute.run(["sanea", "migrate", "--noinput"])
    execute.run([
        "sanea", "shell", "--command",
        "from django.contrib.auth import get_user_model; "
        "get_user_model().objects.create_user(\"demo\", password=\"demo\", is_staff=True)",
    ])
    sanex_dir = work_dir / "sanex"
    sanex_dir.mkdir(mode=0o700)
    sanex = ["sanex", "develop", "--state-dir", f"{sanex_dir}"]
    log_path = work_dir / "sanea.log"

    with log_path.open("wb") as server_log, execute.start(
        ["sanea", "serve", "--open-registration"], stdout=subprocess.PIPE, stderr=server_log,
    ) as server:

        with server.stdout as stream:
            code = read_registration_code(stream)

        execute.run([*sanex, "register", "-"], input_data=code + b"\n")
        logger.info(
            "Development applications are ready.\nSanea: http://127.0.0.1:%s/\n"
            "Sanea log: %s\n"
            "Sanex is running in the foreground. Press Ctrl+C to stop both applications.",
            environment["SANEA_HTTP_PORT"], log_path,
        )
        execute.run([*sanex, "service"])

def run_tests(project_root: Path, environment: dict[str, str], arguments: Sequence[str]) -> None:
    """Run integration tests in the root project environment."""
    Commands(project_root, environment).run(["uv", "run", "--python", "3.12", "--group", "tests", "pytest", *arguments])

def find_available_ports() -> tuple[int, ...]:
    """Find three unused local ports for the isolated installed-package check."""

    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for attempt in range(3)]

        for item in sockets:
            item.bind(("127.0.0.1", 0))

        return tuple(item.getsockname()[1] for item in sockets)

def check_listeners(http_port: int, https_port: int, static_root: Path) -> None:
    """Check the browser and authenticated API listeners on local test ports."""
    http_url = f"http://127.0.0.1:{http_port}/"
    deadline = monotonic() + 10

    while True:
        try:

            with request.urlopen(http_url, timeout=1) as response:
                body = response.read()

            break

        except OSError as failure:

            if isinstance(failure, error.HTTPError):
                failure.close()

            if monotonic() >= deadline:
                raise

            sleep(0.05)

    if b"Sign in" not in body:
        raise RuntimeError("sanea HTTP listener did not render the sign-in page")

    # The temporary test CA is not trusted; all listeners belong to this isolated run.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    content_types = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
    assets = [
        (path.relative_to(static_root).as_posix(), content_types[path.suffix])
        for path in sorted(static_root.rglob("*"))
        if path.is_file() and path.suffix in content_types
    ]

    if not assets:
        raise RuntimeError("sanea did not collect any static assets")

    for base_url in (http_url, f"https://127.0.0.1:{https_port}/"):

        for asset, content_type in assets:
            try:

                with request.urlopen(f"{base_url}static/{asset}", context=context, timeout=2) as response:

                    if response.headers.get_content_type() != content_type or not response.read():
                        raise RuntimeError(f"sanea did not serve static asset {asset} with the expected content type")

            except error.HTTPError as response_error:
                response_error.close()
                raise RuntimeError(f"sanea static asset {asset} returned HTTP {response_error.code}") from response_error

    api_request = request.Request(
        f"https://127.0.0.1:{https_port}/client/sync", data=b"{}",
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:

        with request.urlopen(api_request, context=context, timeout=2):
            raise RuntimeError("sanea accepted a client request without a certificate")

    except error.HTTPError as response_error:
        response_error.close()

        if response_error.code != 403:
            raise

def run_wheel(project_root: Path, work_dir: Path, environment: dict[str, str]) -> None:
    """Build and check installed packages using temporary state and local listeners."""
    wheel_dir = work_dir / "wheels"
    wheel_dir.mkdir()
    environment = {
        name: value for name, value in environment.items()
        if name not in {"PYTHONPATH", "PYTHONHOME"} and not name.startswith("SANEX_")
    }
    execute = Commands(work_dir, environment)

    for component in ("sanelib", "sanea", "sanex"):
        execute.run(["uv", "build", "--out-dir", f"{wheel_dir}"], cwd=project_root / "components" / component)

    venv = work_dir / "venv"
    binaries = venv / "bin"
    python = f"{binaries / "python"}"
    execute.run(["uv", "venv", "--python", "3.12", f"{venv}"])
    execute.run([
        "uv", "pip", "install", "--only-binary", ":all:", "--no-sources", "--python", python,
        *(f"{wheel}" for wheel in sorted(wheel_dir.glob("*.whl"))),
    ])
    http_port, https_port, discovery_port = find_available_ports()
    environment.update({
        "PYTHON_ENV": "production",
        "SANEA_SERVER_HOST": "127.0.0.1",
        "SANEA_ALLOWED_HOSTS": json.dumps(["localhost", "127.0.0.1"]),
        "SANEA_HTTP_PORT": f"{http_port}",
        "SANEA_HTTPS_PORT": f"{https_port}",
        "SANEA_DISCOVERY_PORT": f"{discovery_port}",
    })
    # Probe imports with the installed environment's interpreter, not this script's Python.
    execute.run([
        python, "-c",
        "from importlib.metadata import distribution, version; "
        "assert all(distribution('sanecmp-' + app).read_text('extra_metadata/uma/uma.yml') for app in ('sanea', 'sanex')); "
        "import sanea, sanelib, sanex; "
        "from sanelib.protocol import ActivityBatch, ApplicationSnapshot, Config, SessionSnapshot; "
        "from sanex.version import get_installed_version; "
        "assert Config and SessionSnapshot and ApplicationSnapshot and ActivityBatch; "
        "assert sanea.__version__ == version(\"sanecmp-sanea\"); "
        "assert sanelib.VERSION == version(\"sanecmp-sanelib\"); "
        "assert get_installed_version() == version(\"sanecmp-sanex\")",
    ])

    execute.run([
        python, "-c", """
from contextlib import closing
from pathlib import Path
from sanex.storage.activity import ActivityStore

root = Path.cwd() / "accounts"

with closing(ActivityStore.open(root)) as store:
    assert store.database.path.is_file()

with closing(ActivityStore.open(root)) as reopened:
    assert reopened.load_account(1001) is None
""",
    ])

    for command in ("sanea", "sanex", "sanex-indicator"):
        execute.run([f"{binaries / command}", "--version"])
        execute.run([f"{binaries / command}", "--help"], stdout=subprocess.DEVNULL)

    execute.run([f"{binaries / "sanex-window-agent"}", "--help"], stdout=subprocess.DEVNULL)
    sanea = f"{binaries / "sanea"}"
    execute.run([sanea, "update-after", "--verbosity", "0"])
    execute.run([sanea, "check"])

    with (work_dir / "server.log").open("wb") as server_log, execute.start(
        [sanea, "serve", "--verbosity", "0"], stdout=server_log,
    ):
        check_listeners(http_port, https_port, Path(environment["SANEA_STATE_DIR"]) / "static")

    logger.info("Wheel and sdist check passed.")

def terminate_on_signal(signal_number: int, frame: FrameType | None) -> None:
    """Turn a termination signal into normal runner cleanup."""
    raise SystemExit(128 + signal_number)

def main(argv: Sequence[str] | None = None) -> int:
    """Select an isolated development or verification command and report its result."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("develop", help="start sanea and a safe development sanex client")
    commands.add_parser("tests", help="run integration tests; extra arguments are passed to pytest")
    commands.add_parser("wheel", help="build distributions and exercise installed applications")
    arguments, extra = parser.parse_known_args(argv)

    if extra and arguments.command != "tests":
        parser.error(f"Unexpected arguments: {" ".join(extra)}")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    previous_handler = signal.signal(signal.SIGTERM, terminate_on_signal)

    try:
        environment = load_environment(PROJECT_ROOT)
        parent_variable = {
            "develop": "SANECMP_DEVELOPMENT_STATE_DIR", "tests": "SANECMP_INTEGRATION_STATE_DIR",
        }.get(arguments.command)
        parent = environment.get(parent_variable) if parent_variable else None

        with run_directory(PROJECT_ROOT, arguments.command, parent) as work_dir:
            state_dir = work_dir / "sanea"
            state_dir.mkdir(mode=0o700)
            environment.update({
                "PYTHON_ENV": "development" if arguments.command == "develop" else "testing",
                "PYTHONUNBUFFERED": "1",
                "SANEA_STATE_DIR": f"{state_dir}",
                "SANEA_DATABASE_PATH": f"{state_dir / "sanea.sqlite3"}",
                "SANEA_PKI_DIR": f"{state_dir / "pki"}",
            })
            logger.info("Run state: %s", work_dir)

            if arguments.command == "develop":
                develop(PROJECT_ROOT, work_dir, environment)

            elif arguments.command == "tests":
                environment["SANECMP_INTEGRATION_STATE_DIR"] = f"{work_dir}"
                run_tests(PROJECT_ROOT, environment, extra[1:] if extra[:1] == ["--"] else extra)

            else:
                run_wheel(PROJECT_ROOT, work_dir, environment)

    except subprocess.CalledProcessError as failure:
        logger.error("Command failed with exit code %d.", failure.returncode)
        return failure.returncode if failure.returncode > 0 else 128 - failure.returncode

    except (OSError, RuntimeError) as failure:
        logger.error("Run failed: %s", failure)
        return 1

    except KeyboardInterrupt:
        logger.error("Run interrupted.")
        return 130

    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
