"""Cross-component persistence across a sanex service-process restart."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

from sanelib.protocol import (
    Account,
    ActivityBatch,
    Actor,
    AppLimit,
    Application,
    ApplicationIdentity,
    Command,
    CommandStatus,
    Config,
    DetectionRule,
    EnforcementFailureReason,
    Interval,
    Mode,
    RecoveryNotice,
    Schedule,
)

from sanea.core.models import ActivityIssue, ActivitySession, Computer
from sanea.core.services.activity_timeline import build_usage_timeline
from sanea.core.services.client_activity import store_activity_batch
from sanex.accounting.app import AppQuota
from sanex.accounting.app_policy import AppPolicyEvaluator
from sanex.accounting.policy import SessionDenial, SessionPolicyEvaluator
from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.schedule import ScheduleResolver
from sanex.accounting.session import SessionLimit, SessionQuota
from sanex.enforcement.app import AppEnforcer
from sanex.model.process import ProcessIdentity
from sanex.platform.process import ProcessWindowGroup
from sanex.service.runtime import RuntimeRepository
from sanex.model.session import LoginSession, SessionState, SessionType
from sanex.model.state import SessionRun
from sanex.storage.config import ConfigStore
from sanex.storage.activity import ActivityStore
from sanex.storage.backup import backup_database
from sanex.sync.commands import CommandExecutor, CommandStore

UID = 1001
INTERVAL_IDENT = 11
SCHEDULE_IDENT = 17
APPLICATION_IDENT = 23
MONDAY_MORNING = int(datetime(2026, 10, 5, 9, tzinfo=UTC).timestamp())

def test_restarted_session_intervals_reach_hourly_charts_without_filling_the_gap(tmp_path: Path) -> None:
    config = build_config()
    accounts_root = tmp_path / "accounts"
    store = ActivityStore.open(accounts_root)
    repository = RuntimeRepository(store, "same-system-boot")
    runtime = AccountRuntime(UID, repository.load(config.accounts[0], config))
    session = LoginSession(
        ident="synthetic-long-login",
        uid=UID,
        login="synthetic-child",
        path="/org/freedesktop/login1/session/synthetic",
        started=MONDAY_MORNING - 3 * 86_400,
        type=SessionType.WAYLAND,
        state=SessionState.ACTIVE,
        active=True,
        idle=False,
        locked=False,
    )
    started = runtime.reconcile_sessions((session,), MONDAY_MORNING, elapsed=0, existing=True)
    runtime.reconcile_sessions((session,), MONDAY_MORNING + 1_200, elapsed=1_200)
    runtime.state.observed_at = MONDAY_MORNING + 1_200
    store.save(UID, runtime.state)
    store.close()

    with closing(ActivityStore.open(accounts_root)) as restarted:
        restarted_repository = RuntimeRepository(restarted, "same-system-boot")
        restarted_runtime = AccountRuntime(UID, restarted_repository.load(config.accounts[0], config))
        resumed = MONDAY_MORNING + 25 * 3_600
        restarted_runtime.reconcile_sessions((session,), resumed, elapsed=0, existing=True)
        restarted_runtime.reconcile_sessions((session,), resumed + 1_200, elapsed=1_200)
        ended = restarted_runtime.reconcile_sessions((), resumed + 1_200, elapsed=0)
        restarted.save(UID, restarted_runtime.state)
        batch = ActivityBatch(records=tuple(restarted.iter_pending(UID)))

    computer = Computer.objects.create(hostname="synthetic-interval-restart", status="allowed")
    account = computer.accounts.create(uid=UID, login=session.login, mode=Mode.OBSERVE)
    receipt = store_activity_batch(account, batch)
    timeline = build_usage_timeline(computer.accounts.all(), MONDAY_MORNING, MONDAY_MORNING + 48 * 3_600)

    assert len(receipt.results) == 1
    assert receipt.results[0].status == "stored"
    assert ended.records[0].ident == started.records[0].ident
    assert started.records[0].started == session.started
    stored = ActivitySession.objects.get(account=account, ident=started.records[0].ident)
    assert stored.finished == resumed + 1_200
    assert tuple(stored.segments.order_by("started").values_list("started", "ended")) == (
        (MONDAY_MORNING, MONDAY_MORNING + 1_200),
        (resumed, resumed + 1_200),
    )
    expected_hours = [0] * 48
    expected_hours[0] = 1_200
    expected_hours[25] = 1_200
    assert timeline.people == {None: tuple(expected_hours)}
    assert sum(timeline.people[None]) == 2_400
    assert timeline.account_applications == {}

def test_recovers_complete_offline_state_and_continues_enforcement(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.json"
    accounts_root = tmp_path / "accounts"
    commands_path = tmp_path / "commands.json"
    config_store = ConfigStore(config_path)
    config = build_config()
    config_store.save(config.model_dump_json())
    store = ActivityStore.open(accounts_root)
    repository = RuntimeRepository(store, "same-system-boot")
    account = config.accounts[0]
    runtime = AccountRuntime(UID, repository.load(account, config))
    active = ScheduleResolver.for_config(config).resolve(
        config.schedules[0],
        MONDAY_MORNING,
    )
    assert active is not None
    occurrence = runtime.ensure_occurrence(active)
    session_quota = SessionQuota(occurrence, active.interval)
    session_check = session_quota.start("session-before-restart", MONDAY_MORNING)
    assert session_check.usage is not None
    assert session_quota.spend(session_check.usage, 3_500) is None
    app_rule = active.interval.apps[0]
    app_quota = AppQuota(occurrence, app_rule)
    assert app_quota.reconcile((41,)).allowed
    assert app_quota.spend(1_100).allowed
    runtime.state.break_till = MONDAY_MORNING + 900
    runtime.state.sess_runs.append(
        SessionRun(
            run_ident=uuid4(),
            observed_at=MONDAY_MORNING,
            sess_ident="active-after-restart",
            started=MONDAY_MORNING,
            duration=0,
            terminate_requested=None,
            break_duration=0,
        )
    )

    previous = SessionRun(
        run_ident=uuid4(), sess_ident="session-before-restart", started=MONDAY_MORNING - 60,
        observed_at=MONDAY_MORNING, terminate_requested=None, break_duration=0,
    )
    previous.advance(MONDAY_MORNING, 60)
    finished = previous.finish(MONDAY_MORNING, Actor.USER)
    runtime.state.pending.append(finished)
    active_snapshot = runtime.state.sess_runs[0].build_snapshot()
    store.save(UID, runtime.state)
    store.close()
    command_store = CommandStore(commands_path)
    command_store.accept(
        (),
        (
            Command(
                ident=29,
                type="diagnostic",
                payload={"scope": "restart-integration"},
            ),
        ),
    )

    restarted_config = ConfigStore(config_path).load()
    assert restarted_config is not None
    restarted_account = restarted_config.accounts[0]
    restarted_store = ActivityStore.open(accounts_root)
    restarted_repository = RuntimeRepository(restarted_store, "same-system-boot")
    restarted_runtime = AccountRuntime(
        UID,
        restarted_repository.load(restarted_account, restarted_config),
    )
    restarted_commands = CommandStore(commands_path)

    assert restarted_runtime.state.break_till == MONDAY_MORNING + 900
    assert set(restarted_store.iter_pending(UID)) == {finished, active_snapshot}
    assert restarted_commands.pending[0].ident == 29
    restarted_active = ScheduleResolver.for_config(restarted_config).resolve(
        restarted_config.schedules[0],
        MONDAY_MORNING,
    )
    assert restarted_active is not None
    restarted_occurrence = restarted_runtime.find_occurrence(
        INTERVAL_IDENT,
        restarted_active.occurrence_date,
    )
    assert restarted_occurrence is not None
    break_decision = SessionPolicyEvaluator(
        restarted_runtime,
        ScheduleResolver.for_config(restarted_config),
    ).evaluate(
        restarted_account,
        "active-after-restart",
        MONDAY_MORNING,
        elapsed=0,
    )
    assert break_decision.reason is SessionDenial.MANDATORY_BREAK
    assert break_decision.terminate

    restarted_session_quota = SessionQuota(
        restarted_occurrence,
        restarted_active.interval,
    )
    recovered_session = restarted_session_quota.usage("session-before-restart")
    assert recovered_session is not None
    assert recovered_session.spent == 3_500
    assert (
        restarted_session_quota.spend(recovered_session, 100)
        is SessionLimit.MAX_DURATION
    )
    assert (
        restarted_session_quota.start("session-after-restart", MONDAY_MORNING + 1)
        .limit
        is SessionLimit.MAX_SESSIONS
    )

    restarted_app_quota = AppQuota(
        restarted_occurrence,
        restarted_active.interval.apps[0],
    )
    recovered_app = restarted_app_quota.usage
    assert recovered_app is not None
    assert recovered_app.spent == 1_100
    assert restarted_app_quota.spend(100).time_blocked == (41,)
    app_check = restarted_app_quota.reconcile((41, 42))
    assert recovered_app.launches == 1
    assert not app_check.launch_blocked
    assert app_check.time_blocked == (41, 42)

    run = restarted_runtime.state.sess_runs.pop()
    run.advance(MONDAY_MORNING + 120, 120)
    ending = run.finish(MONDAY_MORNING + 120, Actor.USER)
    restarted_runtime.state.pending.append(ending)
    restarted_store.save(UID, restarted_runtime.state)
    restarted_store.close()
    asyncio.run(CommandExecutor(restarted_commands, {}).run())

    with closing(ActivityStore.open(accounts_root)) as final_store:
        final_state = final_store.load_account(UID)
        assert final_state is not None
        assert not final_state.sess_runs
        assert set(final_store.iter_pending(UID)) == {finished, ending}

    final_commands = CommandStore(commands_path)
    assert not final_commands.pending
    assert final_commands.results[0].status is CommandStatus.FAILED
    assert final_commands.results[0].error == (
        "unsupported command type: diagnostic"
    )

def test_windowless_alternatives_share_time_across_recovery_and_report_once(tmp_path: Path) -> None:
    config = build_config(max_time=1_800, max_launches=None)
    account, = config.accounts
    desktop = build_process(41, "desktop:firefox")
    flatpak = build_process(42, "flatpak:org.mozilla.firefox")
    root = tmp_path / "accounts"
    closer = AsyncMock()
    started = MONDAY_MORNING
    resumed = started + 1_500
    exhausted = resumed + 600

    with closing(ActivityStore.open(root)) as store:
        runtime = AccountRuntime(UID, RuntimeRepository(store, "boot").load(account, config))
        policy = AppPolicyEvaluator(runtime, ScheduleResolver.for_config(config))
        policy.evaluate(account, (), (), started, 0, processes=(desktop,))
        policy.evaluate(account, (), (), started + 1_200, 1_200)
        store.save(UID, runtime.state)
        path = store.database.path
        backup_database(path)

    path.write_bytes(b"damaged test database")

    with closing(ActivityStore.open(root, uids=(UID,))) as store:
        runtime = AccountRuntime(UID, RuntimeRepository(store, "boot").load(account, config))
        notice, = store.iter_pending(UID)
        assert isinstance(notice, RecoveryNotice) and notice.reason == "restored"
        policy = AppPolicyEvaluator(runtime, ScheduleResolver.for_config(config))
        policy.evaluate(account, (), (), resumed, 0, processes=(flatpak,))
        allowed = policy.evaluate(account, (), (), exhausted - 1, 599, processes=(flatpak,))
        assert not allowed.windowless_over_limit
        denied = policy.evaluate(account, (), (), exhausted, 1, processes=(flatpak,))
        assert denied.windowless_over_limit == (APPLICATION_IDENT,)
        usage, = runtime.state.occurrences[0].apps
        assert (usage.spent, usage.launches) == (1_800, 2)
        issue, = asyncio.run(AppEnforcer(runtime, closer, store).enforce(denied, exhausted))
        store.save(UID, runtime.state)

    computer = Computer.objects.create(hostname="synthetic-windowless", status="allowed")
    owner = computer.accounts.create(uid=UID, login="synthetic-user", mode=Mode.OBSERVE)

    with closing(ActivityStore.open(root)) as store:
        runtime = AccountRuntime(UID, RuntimeRepository(store, "boot").load(account, config))
        policy = AppPolicyEvaluator(runtime, ScheduleResolver.for_config(config))
        denied = policy.evaluate(account, (), (), exhausted + 60, 0, processes=(flatpak,))
        assert denied.windowless_over_limit == (APPLICATION_IDENT,)
        assert not asyncio.run(AppEnforcer(runtime, closer, store).enforce(denied, exhausted + 60))
        closer.close_window.assert_not_awaited()
        store.save(UID, runtime.state)
        batch = ActivityBatch(records=tuple(store.iter_pending(UID)))
        assert set(batch.records) == {notice, issue}
        receipt = store_activity_batch(owner, batch)
        assert all(result.status == "stored" for result in receipt.results)
        assert store.acknowledge_batch(UID, [(result.ident, result.revision) for result in receipt.results]) == 2
        assert not list(store.iter_pending(UID))

    reported = ActivityIssue.objects.get(account=owner, kind="app_failure")
    assert reported.reason == EnforcementFailureReason.WINDOW_UNAVAILABLE
    assert reported.application_ident == APPLICATION_IDENT and reported.wnd_ident is None

    with closing(ActivityStore.open(tmp_path / "other-computer")) as store:
        runtime = AccountRuntime(UID, RuntimeRepository(store, "other-boot").load(account, config))
        policy = AppPolicyEvaluator(runtime, ScheduleResolver.for_config(config))
        assert not policy.evaluate(account, (), (), exhausted, 0, processes=(flatpak,)).windowless_over_limit
        usage, = runtime.state.occurrences[0].apps
        assert (usage.spent, usage.launches) == (0, 1)

def build_process(pid: int, app_id: str) -> ProcessWindowGroup:
    process = ProcessIdentity(pid=pid, parent_pid=1, uid=UID, started=1, prc_name="firefox", exe="/usr/bin/firefox")
    return ProcessWindowGroup(process, (), (), ApplicationIdentity(ident=app_id, name="Firefox"))

def build_config(max_time: int = 1_200, max_launches: int | None = 1) -> Config:
    application = Application(
        ident=APPLICATION_IDENT,
        name="Browser",
        detections=(DetectionRule(app_id="desktop:firefox"), DetectionRule(app_id="flatpak:org.mozilla.firefox")),
    )
    interval = Interval(
        ident=INTERVAL_IDENT,
        weekdays=(0,),
        since=480,
        till=720,
        max_sessions=1,
        max_duration=3_600,
        break_duration=900,
        apps=(AppLimit(application=APPLICATION_IDENT, max_launches=max_launches, max_time=max_time),),
    )
    return Config(
        ident=7,
        timezone="UTC",
        sync_interval=60,
        discovery_interval=10,
        walk_interval=1,
        save_interval=5,
        min_prc_duration=5,
        ignored_prcs=(),
        accounts=(Account(uid=UID, mode=Mode.RESTRICT, schedule=SCHEDULE_IDENT),),
        schedules=(Schedule(ident=SCHEDULE_IDENT, intervals=(interval,)),),
        applications=(application,),
    )
