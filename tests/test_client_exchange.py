"""Network-level registration and synchronization between sanea and sanex."""

import asyncio
import hashlib
import os
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import httpx
from asgiref.sync import sync_to_async
from django.core.wsgi import get_wsgi_application
from django.db import connections
from pytest_djangoapp.fixtures.settings import SettingsProxy
from upmyapp_client.testing import FakeUma
from sanelib.protocol import (
    MAX_ACTIVITY_RECORDS,
    ActivityBatch,
    ActivityLookup,
    ActivityLookupResult,
    ActivityReceipt,
    Actor,
    ApplicationIdentity,
    ApplicationSnapshot,
    Config,
    DiscoveredAccount,
    ObservationSource,
    RecoveryNotice,
    SessionSnapshot,
    SyncRequest,
    SyncResponse,
    UpdateCommandPayload,
)

from sanea.core.models import (
    Account,
    ActivityIssue,
    ActivitySession,
    ApplicationRun,
    AccountMode,
    Application,
    Schedule,
    ClientCommand,
    Computer,
    GlobalUpdate,
    MatchType,
    Person,
)
from sanea.core.services.registration_window import is_registration_discovery_available, registration_window
from sanea.core.services.activity_timeline import build_usage_timeline
from sanea.network.server import ServerRunner, create_servers
from sanea.core.models.prc_exclusion import DEFAULT_IGNORED_PRCS
from sanex.accounting.app import AppQuota, AppRuleMatcher
from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.schedule import ScheduleResolver
from sanex.accounting.session import SessionLimit, SessionQuota
from sanex.service.sync import ServiceSyncState
from sanex.service.runtime import RuntimeRepository
from sanex.exceptions import StorageError, SyncTransportError
from sanex.model.state import ProcessRun, RangeOccurrence, RuntimeState, SessionRun
from sanex.storage.activity import ActivityStore
from sanex.storage.backup import backup_database
from sanex.storage.config import ConfigStore
from sanex.storage.pki import PkiPaths, RegistrationPkiStore
from sanex.sync.activity import ActivitySender
from sanex.sync.client import LogUploadResult, SyncHttpClient
from sanex.sync.commands import CommandExecutor, CommandStore
from sanex.sync.discovery import SaneaDiscovery
from sanex.sync.exchange import SyncExchange
from sanex.sync.log import TechnicalLog
from sanex.sync.registration import RegistrationService
from sanex.sync.update import UpdateHandler

@dataclass(frozen=True, slots=True)
class _Accounts:
    snapshot: tuple[DiscoveredAccount, ...]

    async def discover(self) -> tuple[DiscoveredAccount, ...]:
        return self.snapshot

@dataclass(frozen=True, slots=True)
class _RunningSanea:
    discovery_port: int
    https_port: int

    @property
    def base_url(self) -> str:
        return f"https://127.0.0.1:{self.https_port}"

@dataclass(frozen=True, slots=True)
class _RegisteredSanex:
    config_store: ConfigStore
    pki_paths: PkiPaths

@dataclass(slots=True)
class _LoseFirstActivityResponse:
    """Let sanea store one packet, then emulate losing its HTTP response."""

    client: SyncHttpClient
    lost: bool = False

    async def sync(self, base_url: str, request: SyncRequest) -> SyncResponse:
        return await self.client.sync(base_url, request)

    async def upload_log(self, base_url: str, content: bytes) -> LogUploadResult:
        return await self.client.upload_log(base_url, content)

    async def lookup_activity(self, base_url: str, uid: int, lookup: ActivityLookup) -> ActivityLookupResult:
        return await self.client.lookup_activity(base_url, uid, lookup)

    async def upload_activity(self, base_url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt:
        result = await self.client.upload_activity(base_url, uid, batch)

        if not self.lost:
            self.lost = True
            raise SyncTransportError("activity", httpx.ReadError("simulated lost response"))

        return result

@dataclass(frozen=True, slots=True)
class _KeepCommandsPending:
    """Leave received commands untouched while testing server cancellation."""

    async def run(self) -> None:
        return None

def _reserve_ports(count: int) -> tuple[int, ...]:
    sockets = []
    try:

        for _ in range(count):
            reserved = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            reserved.bind(("127.0.0.1", 0))
            sockets.append(reserved)

        return tuple(reserved.getsockname()[1] for reserved in sockets)
    finally:

        for reserved in sockets:
            reserved.close()

def _reserve_udp_port() -> int:
    reserved = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        reserved.bind(("127.0.0.1", 0))
        return reserved.getsockname()[1]
    finally:
        reserved.close()

def _create_account_schedule() -> Schedule:
    schedule = Schedule.objects.create(name="Integration schedule")
    interval = schedule.intervals.create(
        weekdays=1, since=480, till=720, max_sessions=2, max_duration=3600, break_duration=900,
    )
    browser = Application.objects.create(name="Study browser")
    browser.detections.create(
        prc_name="firefox", prc_name_match=MatchType.EXACT,
        wnd_title="Math lesson", wnd_title_match=MatchType.CONTAINS,
    )
    interval.apps.create(application=browser, max_launches=1, max_time=1200)
    return schedule

def _prepare_server_changes() -> tuple[int, int, int]:
    computer = Computer.objects.get()
    account = computer.accounts.get(uid=1001)
    account.person = Person.objects.create(name="Alex")
    account.schedule = _create_account_schedule()
    account.mode = AccountMode.RESTRICT
    account.full_clean()
    account.save(update_fields=("person", "schedule", "mode", "updated"))
    config = computer.materialize_config()
    command = ClientCommand.objects.create(computer=computer, type="diagnostic", payload={"scope": "integration"})
    return computer.pk, config.ident, command.pk

def _update_schedule() -> tuple[int, int]:
    computer = Computer.objects.get()
    interval = computer.accounts.get(uid=1001).schedule.intervals.get()
    quota = interval.apps.get()
    quota.application.name = "Updated study browser"
    quota.application.save()
    quota.max_launches = 2
    quota.save()
    tool = Application.objects.create(name="New study tool")
    tool.detections.create(prc_name="calculator", prc_name_match=MatchType.EXACT)
    interval.apps.create(application=tool, max_launches=1, max_time=600)
    return computer.materialize_config().ident, tool.pk

def _replace_browser() -> tuple[int, int]:
    computer = Computer.objects.get()
    interval = computer.accounts.get(uid=1001).schedule.intervals.get()
    interval.apps.get(application__name="Updated study browser").delete()
    replacement = Application.objects.create(name="Replacement study browser")
    replacement.detections.create(
        prc_name="firefox", prc_name_match=MatchType.EXACT,
        wnd_title="Math lesson", wnd_title_match=MatchType.CONTAINS,
    )
    interval.apps.create(application=replacement, max_launches=2, max_time=1200)
    return computer.materialize_config().ident, replacement.pk

def _change_session_duration() -> int:
    computer = Computer.objects.get()
    interval = computer.accounts.get(uid=1001).schedule.intervals.get()
    interval.max_duration = 4200
    interval.save()
    return computer.materialize_config().ident

def _replace_interval() -> tuple[int, int]:
    computer = Computer.objects.get()
    schedule = computer.accounts.get(uid=1001).schedule
    schedule.intervals.get().delete()
    interval = schedule.intervals.create(
        weekdays=1, since=480, till=720, max_sessions=2, max_duration=4200, break_duration=900,
    )
    return computer.materialize_config().ident, interval.pk

def _assert_server_results(
    computer_id: int,
    config_ident: int,
    command_id: int,
) -> None:
    computer = Computer.objects.get(pk=computer_id)
    command = ClientCommand.objects.get(pk=command_id)
    session = ActivitySession.objects.get(account__computer=computer)

    assert computer.hostname == "integration-child-renamed"
    assert computer.version == "0.1.1"
    assert computer.status == "allowed"
    assert computer.current_config_id == config_ident
    assert computer.applied_config_id == config_ident
    assert computer.log_tail == "integration exchange completed\n"
    assert list(
        computer.accounts.order_by("uid").values_list(
            "uid",
            "login",
            "name",
            "mode",
        )
    ) == [
        (1001, "child", "Alex", AccountMode.RESTRICT),
        (1002, "parent", "Parent", AccountMode.DISABLED),
    ]
    assert command.status == "failed"
    assert command.error == "unsupported command type: diagnostic"
    assert command.completed is not None
    assert session.finished - session.started == 120
    assert list(session.segments.values_list("started", "ended")) == [(session.started, session.finished)]

def _assert_server_has_no_activity() -> None:
    assert not ActivitySession.objects.exists()
    assert not ApplicationRun.objects.exists()

def _assert_server_has_one_session() -> None:
    session = ActivitySession.objects.get()
    assert session.segments.count() == 1

def _activate_global_update() -> tuple[int, int]:
    connections.close_all()
    result = GlobalUpdate.activate(UpdateCommandPayload(version="9.8.7"))
    return result.update.pk, result.created

def _cancel_global_update(update_id: int) -> int:
    connections.close_all()
    return GlobalUpdate.objects.get(pk=update_id).cancel()

def _assert_global_update_cancelled(update_id: int) -> None:
    connections.close_all()
    update = GlobalUpdate.objects.get(pk=update_id)
    assert update.active is False
    assert update.cancelled is not None
    assert update.commands.get().status == "cancelled"

async def _register_sanex(
    running_sanea: _RunningSanea,
    sanex_root: Path,
    accounts: tuple[DiscoveredAccount, ...],
    hostname: str,
) -> _RegisteredSanex:
    pki_root = sanex_root / "pki"
    config_store = ConfigStore(pki_root / "config.json")
    registration = RegistrationService(
        pki=RegistrationPkiStore(
            permanent_root=pki_root,
            pending_root=sanex_root / "pending-pki",
        ),
        discovery=SaneaDiscovery(
            port=running_sanea.discovery_port,
            targets=("127.0.0.1",),
        ),
        accounts=_Accounts(accounts),
        hostname=lambda: hostname,
        version=lambda: "0.1.0",
    )
    code = registration_window.open().code
    initial_config = await registration.run(code)
    assert config_store.load() == initial_config
    pki_paths = PkiPaths(pki_root)
    certificate = ssl.PEM_cert_to_DER_cert(pki_paths.certificate.read_text())
    await sync_to_async(_assert_registered_fingerprint)(
        hostname, hashlib.sha256(certificate).hexdigest()
    )
    return _RegisteredSanex(config_store, pki_paths)

def _assert_registered_fingerprint(hostname: str, fingerprint: str) -> None:
    # Each scenario recreates SQLite while the asynchronous worker survives.
    connections.close_all()
    computer = Computer.objects.get(hostname=hostname)
    assert computer.certificate_fingerprint == fingerprint

@pytest.fixture
def protected_ancestors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Map only the sandbox overflow UID on system roots, without bypassing path checks."""
    original_stat = Path.stat

    def metadata(path: Path, *args: object, **kwargs: object) -> os.stat_result:
        result = original_stat(path, *args, **kwargs)

        if path in (Path("/"), Path("/tmp")) and result.st_uid == 65534:
            fields = list(result)
            fields[4] = 0
            return os.stat_result(fields)

        return result

    monkeypatch.setattr(Path, "stat", metadata)

def _enable_collection(hostnames: tuple[str, ...]) -> None:
    # pytest recreates the file-backed database between scenarios while the
    # sync_to_async worker thread survives and may retain the old file handle.
    connections.close_all()

    for hostname in hostnames:
        computer = Computer.objects.get(hostname=hostname)

        for account in computer.accounts.all():
            account.mode = AccountMode.OBSERVE
            account.save(update_fields=("mode", "updated"))

def _enable_multi_account_limits(hostname: str) -> None:
    connections.close_all()
    computer = Computer.objects.get(hostname=hostname)
    accounts = tuple(computer.accounts.order_by("uid"))
    assert len(accounts) == 2
    schedule = _create_account_schedule()

    for account in accounts:
        account.mode = AccountMode.RESTRICT
        account.schedule = schedule
        account.save(update_fields=("mode", "schedule", "updated"))

def _build_sync_state(
    sanex_root: Path,
    config_store: ConfigStore,
    accounts: tuple[DiscoveredAccount, ...],
    hostname: str,
    version: str,
    log_content: bytes,
    command_executor: CommandExecutor | _KeepCommandsPending | None = None,
) -> tuple[ServiceSyncState, ActivityStore, CommandStore]:
    activity_store = ActivityStore.open(sanex_root / "accounts")
    command_store = CommandStore(sanex_root / "commands.json")
    log_path = sanex_root / "sanex.log"
    log_path.write_bytes(log_content)

    def get_config() -> Config:
        config = config_store.load()
        assert config is not None
        return config

    async def apply_config(data: str | bytes | bytearray) -> bool:
        config_store.save(data)
        return True

    state = ServiceSyncState(
        config=get_config,
        apply_config=apply_config,
        state_lock=asyncio.Lock(),
        activity_store=activity_store,
        command_store=command_store,
        command_executor=command_executor or CommandExecutor(command_store, {}),
        accounts=_Accounts(accounts),
        technical_log=TechnicalLog(log_path),
        hostname=lambda: hostname,
        package_version=lambda: version,
    )
    return state, activity_store, command_store

def _session(session_ident: str, timestamp: int, duration: int = 60) -> SessionSnapshot:
    finished = timestamp + duration
    return SessionSnapshot(
        ident=uuid4(), revision=2, sess_ident=session_ident, started=timestamp, observed_at=finished,
        finished=finished, actor=Actor.USER, segments=((timestamp, finished),),
    )

def _checkpoint() -> RuntimeState:
    return RuntimeState(
        config_ident=0, boot_ident="multi-account-system-boot", wnd_seq=0, break_till=None,
        sess_runs=[], prc_runs=[], wnds=[], occurrences=[],
    )

def _assert_parallel_results(hostnames: tuple[str, ...]) -> None:
    computers = Computer.objects.filter(hostname__in=hostnames).order_by("hostname")
    assert computers.count() == 2
    assert all(computer.version == "0.2.0" for computer in computers)
    assert all(computer.current_config_id is not None for computer in computers)
    sessions = ActivitySession.objects.filter(account__computer__in=computers).order_by("account__computer__hostname")
    assert [session.finished - session.started for session in sessions] == [60, 60]

def _assert_multi_account_results(hostname: str) -> None:
    computer = Computer.objects.get(hostname=hostname)
    assert computer.current_config_id == computer.applied_config_id
    assert list(
        computer.accounts.order_by("uid").values_list("uid", "mode")
    ) == [(3001, AccountMode.RESTRICT), (3002, AccountMode.RESTRICT)]
    sessions = ActivitySession.objects.filter(account__computer=computer).order_by("account__uid")
    assert [(session.account.uid, session.finished is None) for session in sessions] == [(3001, False), (3002, True)]

def _assert_maximum_packet_results(hostname: str) -> None:
    sessions = ActivitySession.objects.filter(account__computer__hostname=hostname, account__uid=4001)
    assert sessions.count() == MAX_ACTIVITY_RECORDS
    assert sessions.filter(segments__isnull=False).count() == MAX_ACTIVITY_RECORDS

@pytest.fixture
def running_sanea(
    settings: SettingsProxy, integration_state_dir: Path, protected_ancestors: None,
) -> Iterator[_RunningSanea]:
    http_port, https_port = _reserve_ports(2)
    settings.PKI_DIR = integration_state_dir / "sanea-pki"
    servers = create_servers(
        get_wsgi_application(),
        "127.0.0.1",
        http_port,
        https_port,
        0,
        settings.PKI_DIR,
        is_registration_discovery_available,
    )
    runner = ServerRunner(servers)
    ready = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            runner.run(on_ready=ready.set)

        except BaseException as error:
            errors.append(error)
            ready.set()

    thread = threading.Thread(target=run, name="integration-sanea")
    thread.start()
    try:
        # An accepting TCP socket does not imply the discovery socket is bound yet.
        assert ready.wait(5), "Sanea did not start its listeners"
        assert not errors
        yield _RunningSanea(servers[2].bind_addr[1], https_port)
    finally:
        runner.request_stop()
        thread.join(5)
        assert not thread.is_alive()
        assert not errors

def test_resumes_confirmed_registration_without_reopening_the_window(
    running_sanea: _RunningSanea,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pki = RegistrationPkiStore(tmp_path / "registration", tmp_path / "pending")
    registration = RegistrationService(
        pki=pki,
        discovery=SaneaDiscovery(port=running_sanea.discovery_port, targets=("127.0.0.1",)),
        accounts=_Accounts(()),
        hostname=lambda: "interrupted",
    )
    code = registration_window.open().code

    def interrupt(source: Path, target: Path) -> None:
        raise StorageError("promote", target, OSError("interrupted"))

    with monkeypatch.context() as patch:
        patch.setattr("sanex.storage.pki.atomic_move", interrupt)

        with pytest.raises(StorageError, match="interrupted"):
            asyncio.run(registration.run(code))

    assert not pki.permanent_root.exists()
    assert not is_registration_discovery_available()
    config = asyncio.run(registration.run(code))
    assert ConfigStore(pki.permanent_root / "config.json").load() == config
    assert Computer.objects.filter(hostname="interrupted").count() == 1

def test_registration_and_authenticated_sync_use_real_network_transports(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    accounts = (
        DiscoveredAccount(uid=1001, login="child", name="Alex"),
        DiscoveredAccount(uid=1002, login="parent", name="Parent"),
    )
    sanex_root = integration_state_dir / "sanex"
    pki_root = sanex_root / "pki"

    async def exchange() -> None:
        registered = await _register_sanex(
            running_sanea,
            sanex_root,
            accounts,
            "integration-child",
        )
        config_store = registered.config_store
        initial_config = config_store.load()
        assert initial_config is not None
        computer_id, next_config_ident, command_id = await sync_to_async(
            _prepare_server_changes
        )()
        discovery = SaneaDiscovery(
            port=running_sanea.discovery_port,
            targets=("127.0.0.1",),
        )
        state, activity_store, command_store = _build_sync_state(
            sanex_root,
            config_store,
            accounts,
            "integration-child-renamed",
            "0.1.1",
            b"integration exchange completed\n",
        )
        get_config = state.config
        checkpoint = _checkpoint()
        session = _session("integration-session", 1_791_040_000, 120)
        checkpoint.pending.append(session)
        activity_store.save(1001, checkpoint)

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            unavailable_exchange = SyncExchange(
                state=state,
                client=client,
                discovery=SaneaDiscovery(
                    port=_reserve_udp_port(),
                    timeout=0.05,
                    targets=("127.0.0.1",),
                ),
            )
            assert await unavailable_exchange.run() is False
            assert tuple(activity_store.iter_pending(1001)) == (session,)
            assert config_store.load() == initial_config
            assert command_store.pending == ()
            assert command_store.results == ()
            await sync_to_async(_assert_server_has_no_activity)()

            lossy_exchange = SyncExchange(
                state=state,
                client=_LoseFirstActivityResponse(client),
                discovery=discovery,
            )

            with pytest.raises(
                SyncTransportError,
                match="simulated lost response",
            ):
                await lossy_exchange.run()

            assert tuple(activity_store.iter_pending(1001)) == (session,)
            assert command_store.pending == ()
            assert [result.ident for result in command_store.results] == [command_id]
            await sync_to_async(_assert_server_has_one_session)()

            sync_exchange = SyncExchange(
                state=state,
                client=client,
                discovery=discovery,
            )
            assert await sync_exchange.run() is True

            config = get_config()
            assert config.ident == next_config_ident
            assert config.ignored_prcs == DEFAULT_IGNORED_PRCS
            child_config = next(
                account for account in config.accounts if account.uid == 1001
            )
            assert child_config.collect is True
            assert child_config.apply is True
            limits = config.get_schedule(child_config)
            assert limits is not None
            active = ScheduleResolver.for_config(config).resolve(
                limits,
                int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp()),
            )
            assert active is not None
            assert active.interval == limits.intervals[0]
            assert active.interval.max_sessions == 2
            assert active.interval.max_duration == 3_600
            assert active.interval.break_duration == 900
            app_rule = active.interval.apps[0]
            assert app_rule.max_launches == 1
            assert app_rule.max_time == 1_200
            matcher = AppRuleMatcher(config.get_application(app_rule.application).detections[0])
            assert matcher.matches(
                "firefox",
                "/usr/bin/firefox",
                "Math lesson — exercises",
            )
            assert not matcher.matches(
                "firefox",
                "/usr/bin/firefox",
                "Entertainment",
            )
            occurrence = RangeOccurrence(
                range_ident=active.interval.ident,
                date=active.occurrence_date,
                sessions=[],
                apps=[],
            )
            session_quota = SessionQuota(occurrence, active.interval)
            first_session = session_quota.start("session-1", 1)
            second_session = session_quota.start("session-2", 2)
            third_session = session_quota.start("session-3", 3)
            assert first_session.allowed
            assert second_session.allowed
            assert third_session.limit is SessionLimit.MAX_SESSIONS
            assert first_session.usage is not None
            assert (
                session_quota.spend(first_session.usage, 3_600)
                is SessionLimit.MAX_DURATION
            )

            app_quota = AppQuota(occurrence, app_rule)
            assert app_quota.reconcile((41,)).allowed
            launch_check = app_quota.reconcile((41, 42))
            assert launch_check.allowed and launch_check.usage.launches == 1
            time_check = app_quota.spend(1_200)
            assert set(time_check.time_blocked) == {41, 42}
            assert command_store.results == ()

            assert await sync_exchange.run() is True

            updated_config_ident, new_app_ident = await sync_to_async(
                _update_schedule
            )()
            assert await sync_exchange.run() is True

            updated_config = get_config()
            assert updated_config.ident == updated_config_ident
            updated_account = next(
                account for account in updated_config.accounts if account.uid == 1001
            )
            updated_limits = updated_config.get_schedule(updated_account)
            assert updated_limits is not None
            updated_active = ScheduleResolver.for_config(updated_config).resolve(
                updated_limits,
                int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp()),
            )
            assert updated_active is not None
            assert updated_active.interval.ident == active.interval.ident

            updated_session_quota = SessionQuota(
                occurrence,
                updated_active.interval,
            )
            retained_session = updated_session_quota.start("session-3", 4)
            assert retained_session.limit is SessionLimit.MAX_SESSIONS

            updated_app_rules = {
                rule.application: rule for rule in updated_active.interval.apps
            }
            retained_app_rule = updated_app_rules[app_rule.application]
            retained_app_check = AppQuota(
                occurrence,
                retained_app_rule,
            ).reconcile((41, 42))
            assert retained_app_check.launch_blocked == ()
            assert set(retained_app_check.time_blocked) == {41, 42}

            new_app_quota = AppQuota(
                occurrence,
                updated_app_rules[new_app_ident],
            )
            assert new_app_quota.usage is None
            new_app_check = new_app_quota.reconcile((51,))
            assert new_app_check.allowed
            assert new_app_check.usage is not None
            assert new_app_check.usage.spent == 0

            assert await sync_exchange.run() is True

            replacement_config_ident, replacement_ident = await sync_to_async(
                _replace_browser
            )()
            assert replacement_ident > new_app_ident
            assert replacement_ident != app_rule.application
            assert await sync_exchange.run() is True

            replacement_config = get_config()
            assert replacement_config.ident == replacement_config_ident
            replacement_account = next(
                account
                for account in replacement_config.accounts
                if account.uid == 1001
            )
            replacement_limits = replacement_config.get_schedule(replacement_account)
            assert replacement_limits is not None
            replacement_active = ScheduleResolver.for_config(
                replacement_config
            ).resolve(
                replacement_limits,
                int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp()),
            )
            assert replacement_active is not None
            replacement_rules = {
                rule.application: rule for rule in replacement_active.interval.apps
            }
            assert app_rule.application not in replacement_rules
            assert replacement_ident in replacement_rules
            replacement_quota = AppQuota(
                occurrence,
                replacement_rules[replacement_ident],
            )
            assert replacement_quota.usage is None

            assert await sync_exchange.run() is True

            changed_rule_config_ident = await sync_to_async(_change_session_duration)()
            assert await sync_exchange.run() is True

            changed_rule_config = get_config()
            assert changed_rule_config.ident == changed_rule_config_ident
            changed_rule_account = next(
                account
                for account in changed_rule_config.accounts
                if account.uid == 1001
            )
            changed_rule_limits = changed_rule_config.get_schedule(changed_rule_account)
            assert changed_rule_limits is not None
            changed_rule_active = ScheduleResolver.for_config(
                changed_rule_config
            ).resolve(
                changed_rule_limits,
                int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp()),
            )
            assert changed_rule_active is not None
            assert changed_rule_active.interval.ident == active.interval.ident
            assert changed_rule_active.interval.max_duration == 4200
            changed_rule_quota = SessionQuota(
                occurrence,
                changed_rule_active.interval,
            )
            changed_rule_check = changed_rule_quota.start("session-3", 5)
            assert changed_rule_check.limit is SessionLimit.MAX_SESSIONS

            assert await sync_exchange.run() is True

            changed_range_config_ident, changed_range_ident = await sync_to_async(
                _replace_interval
            )()
            assert changed_range_ident != active.interval.ident
            assert await sync_exchange.run() is True

            changed_range_config = get_config()
            assert changed_range_config.ident == changed_range_config_ident
            changed_range_account = next(
                account
                for account in changed_range_config.accounts
                if account.uid == 1001
            )
            changed_range_limits = changed_range_config.get_schedule(changed_range_account)
            assert changed_range_limits is not None
            changed_range_active = ScheduleResolver.for_config(
                changed_range_config
            ).resolve(
                changed_range_limits,
                int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp()),
            )
            assert changed_range_active is not None
            assert changed_range_active.interval.ident == changed_range_ident
            assert changed_range_active.interval.max_duration == 4200
            changed_range_occurrence = RangeOccurrence(
                range_ident=changed_range_ident,
                date=changed_range_active.occurrence_date,
                sessions=[],
                apps=[],
            )
            changed_range_check = SessionQuota(
                changed_range_occurrence,
                changed_range_active.interval,
            ).start("session-3", 6)
            assert changed_range_check.allowed

            assert await sync_exchange.run() is True
            next_config_ident = changed_range_config_ident

        assert not tuple(activity_store.iter_pending(1001))
        activity_store.close()
        assert command_store.pending == ()
        assert command_store.results == ()
        await sync_to_async(_assert_server_results)(
            computer_id,
            next_config_ident,
            command_id,
        )

    asyncio.run(exchange())

    assert (pki_root / "ca.crt").is_file()
    assert (pki_root / "client.crt").is_file()
    assert (pki_root / "client.key").is_file()

@pytest.mark.parametrize("withdraw_after_completion", [False, True])
def test_global_update_completes_after_sanex_restart(
    running_sanea: _RunningSanea, integration_state_dir: Path,
    withdraw_after_completion: bool,
) -> None:
    accounts = (DiscoveredAccount(uid=1001, login="child", name="Alex"),)
    root = integration_state_dir / f"uma-sanex-{withdraw_after_completion}"

    async def synchronize(uma: FakeUma) -> int:
        registered = await _register_sanex(running_sanea, root, accounts, "update-child")
        update_id, created = await sync_to_async(_activate_global_update)()
        assert created == 1
        discovery = SaneaDiscovery(port=running_sanea.discovery_port, targets=("127.0.0.1",))

        def start_client() -> tuple[ServiceSyncState, CommandStore]:
            state, _, store = _build_sync_state(root, registered.config_store, accounts, "update-child", uma.version, b"")
            handler = UpdateHandler(store, state.package_version)
            executor = CommandExecutor(store, {"update": handler})
            return replace(state, command_executor=executor), store

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            state, store = start_client()
            assert await SyncExchange(state, client, discovery).run()
            assert store.update is not None
            assert not store.results
            state.activity_store.close()
            uma.complete()

            restarted, store = start_client()
            exchange = SyncExchange(restarted, client, discovery)
            assert await exchange.run()
            assert store.results[0].status == "done"

            if withdraw_after_completion:
                assert await sync_to_async(_cancel_global_update)(update_id) == 1

            assert await exchange.run()
            assert not store.results
            assert not store.pending

        restarted.activity_store.close()
        return update_id

    with FakeUma(name="sanex", version="0.1.0", available_version="10.0", other_versions=("9.8.7",)) as uma:
        update_id = asyncio.run(synchronize(uma))

    assert len(uma.operations) == 1
    command = ClientCommand.objects.get(global_update_id=update_id)
    assert command.status == "done"
    assert command.computer.version == "9.8.7"

def test_cancelled_global_update_disappears_from_sanex_after_sync(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    accounts = (DiscoveredAccount(uid=1001, login="child", name="Alex"),)
    sanex_root = integration_state_dir / "cancelled-update-sanex"

    async def exchange() -> None:
        registered = await _register_sanex(
            running_sanea,
            sanex_root,
            accounts,
            "update-child",
        )
        update_id, created = await sync_to_async(_activate_global_update)()
        assert created == 1
        state, _, command_store = _build_sync_state(
            sanex_root,
            registered.config_store,
            accounts,
            "update-child",
            "0.1.0",
            b"",
            _KeepCommandsPending(),
        )

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            exchange = SyncExchange(
                state=state,
                client=client,
                discovery=SaneaDiscovery(
                    port=running_sanea.discovery_port,
                    targets=("127.0.0.1",),
                ),
            )
            assert await exchange.run() is True
            pending = command_store.pending
            assert len(pending) == 1
            assert pending[0].type == "update"
            assert pending[0].payload == {
                "version": "9.8.7",
            }

            assert await sync_to_async(_cancel_global_update)(update_id) == 1
            assert await exchange.run() is True

        assert command_store.pending == ()
        assert command_store.results == ()
        state.activity_store.close()
        await sync_to_async(_assert_global_update_cancelled)(update_id)

    asyncio.run(exchange())

def test_two_clients_synchronize_and_store_activity_concurrently(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    first_hostname = "parallel-child-a"
    second_hostname = "parallel-child-b"
    hostnames = (first_hostname, second_hostname)
    first_accounts = (
        DiscoveredAccount(uid=2001, login="child-a", name="Child A"),
    )
    second_accounts = (
        DiscoveredAccount(uid=2002, login="child-b", name="Child B"),
    )

    async def exchange() -> None:
        first = await _register_sanex(
            running_sanea,
            integration_state_dir / "parallel-sanex-a",
            first_accounts,
            first_hostname,
        )
        second = await _register_sanex(
            running_sanea,
            integration_state_dir / "parallel-sanex-b",
            second_accounts,
            second_hostname,
        )
        await sync_to_async(_enable_collection)(hostnames)
        first_packet = ActivityBatch(records=(_session("parallel-session-a", 1_791_040_000),))
        second_packet = ActivityBatch(records=(_session("parallel-session-b", 1_791_040_100),))
        first_config = first.config_store.load()
        second_config = second.config_store.load()
        assert first_config is not None and second_config is not None
        first_request = SyncRequest(
            hostname=first_hostname,
            version="0.2.0",
            config_ident=first_config.ident,
            accounts=first_accounts,
            command_results=(),
        )
        second_request = SyncRequest(
            hostname=second_hostname,
            version="0.2.0",
            config_ident=second_config.ident,
            accounts=second_accounts,
            command_results=(),
        )

        async with (
            SyncHttpClient(first.pki_paths.create_client_context()) as first_client,
            SyncHttpClient(second.pki_paths.create_client_context()) as second_client,
        ):
            (
                first_response,
                second_response,
                first_upload,
                second_upload,
            ) = await asyncio.gather(
                first_client.sync(running_sanea.base_url, first_request),
                second_client.sync(running_sanea.base_url, second_request),
                first_client.upload_activity(running_sanea.base_url, 2001, first_packet),
                second_client.upload_activity(running_sanea.base_url, 2002, second_packet),
            )

        assert first_response.config is not None
        assert second_response.config is not None
        assert first_response.config != second_response.config
        assert first_upload.results[0].status == "stored"
        assert second_upload.results[0].status == "stored"
        await sync_to_async(_assert_parallel_results)(hostnames)

    asyncio.run(exchange())

def test_system_service_uploads_all_accounts_during_one_active_session(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    hostname = "multi-account-child"
    accounts = (
        DiscoveredAccount(uid=3001, login="child-a", name="Child A"),
        DiscoveredAccount(uid=3002, login="child-b", name="Child B"),
    )
    sanex_root = integration_state_dir / "multi-account-sanex"

    async def exchange() -> None:
        registered = await _register_sanex(
            running_sanea,
            sanex_root,
            accounts,
            hostname,
        )
        await sync_to_async(_enable_multi_account_limits)(hostname)
        state, activity_store, command_store = _build_sync_state(
            sanex_root,
            registered.config_store,
            accounts,
            hostname,
            "0.3.0",
            b"multi-account synchronization\n",
        )
        previous = _checkpoint()
        previous.pending.append(_session("previous-session-a", 1_791_040_000))
        activity_store.save(3001, previous)
        active = _checkpoint()
        active.sess_runs.append(SessionRun(
            run_ident=uuid4(), sess_ident="currently-active-session-b", started=1_791_041_000,
            observed_at=1_791_041_000, terminate_requested=None, break_duration=0,
        ))
        activity_store.save(3002, active)
        discovery = SaneaDiscovery(
            port=running_sanea.discovery_port,
            targets=("127.0.0.1",),
        )

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            sync_exchange = SyncExchange(state, client, discovery)
            assert await sync_exchange.run() is True
            assert await sync_exchange.run() is True

        config = registered.config_store.load()
        assert config is not None
        assert [(account.uid, account.collect) for account in config.accounts] == [
            (3001, True),
            (3002, True),
        ]
        assert all(account.apply for account in config.accounts)
        assert len(config.schedules) == len(config.applications) == 1
        assert all(config.get_schedule(account) is config.schedules[0] for account in config.accounts)
        repository = RuntimeRepository(activity_store, "multi-account-system-boot")
        runtimes = {
            account.uid: AccountRuntime(
                account.uid,
                repository.load(account, config),
            )
            for account in config.accounts
        }
        timestamp = int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp())
        resolver = ScheduleResolver.for_config(config)
        spent_by_uid = {3001: 600, 3002: 100}
        app_spent_by_uid = {3001: 500, 3002: 50}

        for account in config.accounts:
            limits = config.get_schedule(account)
            assert limits is not None
            active = resolver.resolve(limits, timestamp)
            assert active is not None
            runtime = runtimes[account.uid]
            occurrence = runtime.ensure_occurrence(active)
            session_quota = SessionQuota(occurrence, active.interval)
            check = session_quota.start(
                f"session-{account.uid}",
                timestamp,
            )
            assert check.usage is not None
            assert session_quota.spend(
                check.usage,
                spent_by_uid[account.uid],
            ) is None
            app_quota = AppQuota(occurrence, active.interval.apps[0])
            assert app_quota.reconcile((account.uid,)).allowed
            assert app_quota.spend(app_spent_by_uid[account.uid]).allowed
            activity_store.save(account.uid, runtime.state)

        activity_store.close()
        reopened = ActivityStore.open(sanex_root / "accounts")
        restarted_repository = RuntimeRepository(reopened, "multi-account-system-boot")
        recovered_spent = {}
        recovered_app_spent = {}

        for account in config.accounts:
            recovered = restarted_repository.load(account, config)
            assert len(recovered.occurrences) == 1
            recovered_spent[account.uid] = recovered.occurrences[0].sessions[0].spent
            recovered_app_spent[account.uid] = recovered.occurrences[0].apps[0].spent

        assert recovered_spent == spent_by_uid
        assert recovered_app_spent == app_spent_by_uid
        assert not tuple(reopened.iter_pending(3001))
        assert not tuple(reopened.iter_pending(3002))
        reopened.close()
        assert command_store.pending == ()
        assert command_store.results == ()
        await sync_to_async(_assert_multi_account_results)(hostname)

    asyncio.run(exchange())

def test_maximum_activity_batch_crosses_real_network_boundary(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    hostname = "maximum-event-packet-child"
    accounts = (
        DiscoveredAccount(uid=4001, login="child", name="Child"),
    )
    sanex_root = integration_state_dir / "maximum-event-packet-sanex"

    async def exchange() -> None:
        registered = await _register_sanex(
            running_sanea,
            sanex_root,
            accounts,
            hostname,
        )
        await sync_to_async(_enable_collection)((hostname,))
        state, activity_store, _ = _build_sync_state(
            sanex_root,
            registered.config_store,
            accounts,
            hostname,
            "0.4.0",
            b"maximum event packet synchronization\n",
        )
        checkpoint = _checkpoint()
        checkpoint.pending.extend(
            _session(f"boundary-session-{index}", 1_791_050_000 + index * 2, 1)
            for index in range(MAX_ACTIVITY_RECORDS)
        )
        activity_store.save(4001, checkpoint)

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            sync_exchange = SyncExchange(
                state,
                client,
                SaneaDiscovery(
                    port=running_sanea.discovery_port,
                    targets=("127.0.0.1",),
                ),
            )
            assert await sync_exchange.run() is True

        assert not tuple(activity_store.iter_pending(4001))
        activity_store.close()
        await sync_to_async(_assert_maximum_packet_results)(hostname)

    asyncio.run(exchange())

def test_usage_intervals_cross_https_without_duplicate_time_or_filling_unobserved_hours(
    running_sanea: _RunningSanea,
    integration_state_dir: Path,
) -> None:
    hostname = "synthetic-interval-child"
    uid = 5001
    accounts = (DiscoveredAccount(uid=uid, login="child", name="Child"),)
    sanex_root = integration_state_dir / "interval-sanex"
    since = int(datetime(2026, 10, 29, 9, tzinfo=UTC).timestamp())
    finished = since + 86_400 + 1_200
    segments = ((since + 3_000, since + 4_200), (finished - 1_200, finished))

    def assert_received_intervals(open_run: bool) -> None:
        connections.close_all()
        account = Account.objects.get(computer__hostname=hostname, uid=uid)
        session = ActivitySession.objects.get(account=account)
        application = ApplicationRun.objects.get(account=account)
        assert application.session_ident == session.ident
        assert ActivityIssue.objects.filter(account=account).count() == 1

        for run in (session, application):
            assert (run.finished is None) == open_run
            assert tuple(run.segments.order_by("started").values_list("started", "ended")) == segments

        selected_accounts = Account.objects.filter(pk=account.pk)
        historical = build_usage_timeline(selected_accounts, since, since + 7_200)
        complete = build_usage_timeline(selected_accounts, since, finished)

        key = ("Synthetic interval app", "/synthetic/interval-app") if open_run else ("Updated name", "app:synthetic")
        assert historical.people == {None: (600, 600)}
        assert complete.people == {None: (600, 600) + (0,) * 22 + (1_200,)}

        for timeline, duration in ((historical, 1_200), (complete, 2_400)):
            usage, = timeline.account_applications[account.pk]
            assert (usage.name, usage.app_id or usage.exe) == key
            assert usage.duration == duration
            assert usage.launches == 1

    async def exchange() -> None:
        registered = await _register_sanex(running_sanea, sanex_root, accounts, hostname)
        await sync_to_async(_enable_collection)((hostname,))
        session = SessionSnapshot(
            ident=uuid4(), revision=7, sess_ident="synthetic-long-session", started=since - 2 * 86_400,
            observed_at=finished, segments=segments,
        )
        application = ApplicationSnapshot(
            ident=uuid4(), revision=7, session_ident=session.ident, started=since, observed_at=finished,
            prc_name="Synthetic interval app", exe="/synthetic/interval-app",
            observed_via=ObservationSource.ATSPI, segments=segments,
        )
        notice = RecoveryNotice(ident=uuid4(), timestamp=since, reason="restored")
        active = ActivityBatch(records=(session, application, notice))
        ending = {"revision": 8, "actor": Actor.USER, "finished": finished}
        identity = ApplicationIdentity(ident="app:synthetic", name="Updated name")
        completed = ActivityBatch(records=(
            session.model_copy(update=ending),
            application.model_copy(update={**ending, "application": identity}),
        ))
        url = running_sanea.base_url

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:

            for batch in (active, completed):
                receipt = await client.upload_activity(url, uid, batch)
                assert all(item.status == "stored" for item in receipt.results)
                receipt = await client.upload_activity(url, uid, batch)
                assert all(item.status == "duplicate" for item in receipt.results)
                await sync_to_async(assert_received_intervals)(batch is active)

            receipt = await client.upload_activity(url, uid, active)
            assert [item.status for item in receipt.results] == ["stale", "stale", "duplicate"]
            lookup = await client.lookup_activity(url, uid, ActivityLookup(ident=session.ident))
            assert lookup.record == completed.records[0]
            await sync_to_async(assert_received_intervals)(False)

    asyncio.run(exchange())

def test_two_restores_with_lost_receipt_preserve_usage_and_application_parent(
    running_sanea: _RunningSanea, integration_state_dir: Path,
) -> None:
    hostname = "synthetic-restore"
    uid = 5001
    root = integration_state_dir / "restore-sanex"
    root.mkdir(mode=0o700)
    directory = root / "accounts"
    since = int(datetime(2026, 10, 29, 9, tzinfo=UTC).timestamp())
    session = SessionRun(
        run_ident=uuid4(), sess_ident="3", started=since, observed_at=since, terminate_requested=None, break_duration=0,
    )
    process = ProcessRun(
        run_ident=uuid4(), session_ident=session.run_ident, group_ident="app", sess_ident="3", prc_name="editor",
        exe="/editor", started=since, observed_at=since, reported=True, wnds=[],
    )
    state = _checkpoint()
    state.sess_runs.append(session)
    state.prc_runs.append(process)

    for run in (session, process):
        run.advance(since + 10, 10)

    with closing(ActivityStore.open(directory)) as store:
        store.save(uid, state)
        path = store.database.path
        backup_database(path)

    async def exchange() -> None:
        accounts = (DiscoveredAccount(uid=uid, login="child", name="Child"),)
        registered = await _register_sanex(running_sanea, root, accounts, hostname)
        await sync_to_async(_enable_collection)((hostname,))
        url = running_sanea.base_url

        async with SyncHttpClient(registered.pki_paths.create_client_context()) as client:
            # Sanea has received the end of the session but not the end of its application.
            batch = ActivityBatch(records=(session.finish(since + 10, Actor.USER), process.build_snapshot()))
            await client.upload_activity(url, uid, batch)
            transport = _LoseFirstActivityResponse(client)

            for attempt in range(2):
                path.unlink()

                with closing(ActivityStore.open(directory, uids=(uid,))) as store:
                    restored = store.load_account(uid)

                    for active in (*restored.sess_runs, *restored.prc_runs):
                        active.interrupt()
                        active.advance(since + 20, 10)

                    store.save(uid, restored)
                    backup_database(path)
                    sender = ActivitySender(store, asyncio.Lock(), lambda current: restored, lambda current: current == uid)

                    if not attempt:

                        with pytest.raises(SyncTransportError, match="simulated lost response"):
                            await sender.send_pending(transport, url, uid)

                    else:
                        await sender.send_pending(transport, url, uid)
                        assert not list(store.iter_pending(uid))

    asyncio.run(exchange())
    connections.close_all()
    accounts = Account.objects.filter(computer__hostname=hostname, uid=uid)
    timeline = build_usage_timeline(accounts, since, since + 3600)

    assert ActivitySession.objects.filter(account__in=accounts).count() == 2
    assert ApplicationRun.objects.get(account__in=accounts).session_ident == session.run_ident
    assert timeline.people == {None: (30,)}
    usage, = timeline.account_applications[accounts.get().pk]
    assert (usage.prc_name, usage.exe, usage.duration) == ("editor", "/editor", 30)
