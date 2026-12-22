"""Generic process-tree grouping from procfs through accounting records."""

from pathlib import Path
from datetime import UTC, date, datetime
from shutil import rmtree

import pytest

from sanelib.protocol import ActivityBatch, ApplicationSnapshot, ObservationSource, encode_activity_batch, parse_activity_batch

from sanea.core.forms.account_limits import AccountLimitsForm
from sanea.core.models import Account, AccountMode, Application, ApplicationRun, Computer, PrcExclusion, Schedule
from sanea.core.services.activity_report import build_activity_report
from sanea.core.services.activity_timeline import build_usage_timeline
from sanea.core.services.client_activity import store_activity_batch

from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.app import AppRuleMatcher
from sanex.applications.desktop import DesktopCatalog
from sanex.model.state import RuntimeState
from sanex.model.window import AtspiWindow, AtspiWindowSnapshot, WindowRole
from sanex.platform.process import ProcessReader, WindowProcessResolver
from sanex.service.applications import create_application_resolver, get_process_rules
from sanex.service.process_observation import ProcessObserver

UID = 1001
BROWSER_EXE = "/usr/lib/example-browser/browser"
BROWSER_CGROUP = (
    "/user.slice/user-1001.slice/user@1001.service/"
    "app.slice/app-example-browser.scope"
)

def test_appimage_mounts_share_one_application_in_reports_and_restrictions(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    image = "/home/example/Applications/BambuStudio.AppImage"
    app_id = f"appimage:{image}"
    resolver = WindowProcessResolver(
        ProcessReader(proc_root), create_application_resolver(proc_root, catalog=DesktopCatalog(directories=())),
    )
    runtime = build_runtime()
    started = int(datetime(2026, 10, 1, 12, tzinfo=UTC).timestamp())
    records = ()
    observed_groups = []

    for index, mount in enumerate(("/tmp/.mount_BambuS123456", "/tmp/.mount_BambuS654321")):
        pid = 100 + index
        write_process(proc_root, pid, 1, f"{mount}/usr/bin/bambustu_main", "bambustu_main", pid)
        (proc_root / f"{pid}" / "environ").write_bytes(f"APPIMAGE={image}\0APPDIR={mount}\0".encode())
        window = build_window(pid, f"/window/{pid}", "Synthetic Bambu Studio")
        groups = resolver.resolve((window,), UID)
        observed_groups.extend(groups)
        timestamp = started + index * 120
        runtime.reconcile_windows(
            "graphical-session", groups, AtspiWindowSnapshot(windows=(window,)), timestamp, 0,
        )
        records += runtime.create_process_records((), 0, timestamp)
        ended = runtime.reconcile_windows("graphical-session", (), AtspiWindowSnapshot(), timestamp + 60, 60)
        records += runtime.create_process_records(ended.ended, 0, timestamp + 60)

    computer = Computer.objects.create(hostname="synthetic-appimage", status="allowed")
    account = Account.objects.create(computer=computer, uid=UID, mode=AccountMode.OBSERVE)
    send_applications(account, records)
    report = build_activity_report(Account.objects.filter(pk=account.pk), date(2026, 10, 1), date(2026, 10, 2))

    usage, = report.timeline.account_applications[account.pk]
    assert usage.app_id == app_id
    assert usage.duration == 120
    assert usage.launches == 2
    assert {record.exe for record in ApplicationRun.objects.filter(account=account)} == {
        "/tmp/.mount_BambuS123456/usr/bin/bambustu_main", "/tmp/.mount_BambuS654321/usr/bin/bambustu_main",
    }

    application = Application.objects.create(name="Bambu Studio")
    rule = application.detections.create(app_id=app_id)
    matcher = AppRuleMatcher(rule.build_client_config())
    assert all(
        matcher.matches(group.process.prc_name, group.process.exe, "", group.application.ident)
        for group in observed_groups
    )

def test_windowless_processes_follow_the_account_and_exclusions_in_the_delivered_config(tmp_path: Path) -> None:
    computer = Computer.objects.create(hostname="synthetic-browser", status="allowed")
    schedule = Schedule.objects.create(name="Work")
    Account.objects.create(computer=computer, uid=UID, mode=AccountMode.RESTRICT, schedule=schedule)
    interval = schedule.intervals.create(weekdays=8, since=0, till=1440)
    browser = Application.objects.create(name="Browser")
    browser.detections.create(exe=BROWSER_EXE, exe_match="exact")
    interval.apps.create(application=browser, max_time=900)
    PrcExclusion.objects.create(prc_name="browser-helper")
    config = computer.materialize_config().decode()
    root = tmp_path / "proc"

    for pid, name, graphical_session in (
        (100, "browser", "first"),
        (101, "browser", "second"),
        (102, "browser", ""),
        (103, "browser-helper", "first"),
        (104, "browser", "first"),
    ):
        write_process(root, pid, 1, BROWSER_EXE, name, pid)
        (root / f"{pid}" / "environ").write_bytes(f"XDG_SESSION_ID={graphical_session}\0".encode())

    (root / "104/status").write_text("Uid:\t1002 1002 1002 1002\n")
    reader = ProcessReader(root)
    applications = create_application_resolver(root, catalog=DesktopCatalog(directories=()))
    observer = ProcessObserver(reader.list_pids, applications, get_process_rules(config))
    resolver = WindowProcessResolver(reader, applications, observer)
    resolver.retain_sessions(UID, frozenset(("first", "second")))
    observer.begin_walk()

    first = resolver.resolve((), UID, config.ignored_prcs, sess_ident="first")
    second = resolver.resolve((), UID, config.ignored_prcs, sess_ident="second")

    assert [group.process.pid for group in first] == [100]
    assert [group.process.pid for group in second] == [101]
    assert first[0].source == second[0].source == ObservationSource.PROCESS

@pytest.mark.parametrize("source", ["ewmh", "process"])
def test_non_accessible_steam_game_reaches_parent_statistics_as_its_own_application(tmp_path: Path, source: str) -> None:
    proc_root = tmp_path / "proc"
    write_process(proc_root, 190, 1, "/steam/steam", "steam", 190)
    write_process(proc_root, 400, 190, "/synthetic/tf_linux64", "tf_linux64", 400)
    (proc_root / "400" / "environ").write_bytes(b"SteamAppId=440\0")
    reader = ProcessReader(proc_root)
    resolver = WindowProcessResolver(
        reader, create_application_resolver(proc_root, catalog=DesktopCatalog(directories=())),
        observer=ProcessObserver(reader.list_pids),
    )
    windows = [build_window(190, "/window/steam", "Steam")]

    if source == "ewmh":
        game = build_window(400, "10", "Team Fortress 2")
        windows.append(game.model_copy(update={"bus": "ewmh", "source": ObservationSource.EWMH}))

    groups = resolver.resolve(windows, UID, sess_ident="graphical-session")
    runtime = build_runtime()
    started = int(datetime(2026, 10, 1, 12, tzinfo=UTC).timestamp())
    runtime.reconcile_windows("graphical-session", groups, AtspiWindowSnapshot(windows=tuple(windows)), started, 0)
    records = runtime.create_process_records((), 0, started)
    game_record = next(record for record in records if record.application.ident == "steam:game:440")
    assert game_record.observed_via == source
    assert game_record.prc_name == "tf_linux64"

    rmtree(proc_root / "190")
    rmtree(proc_root / "400")
    ended_groups = resolver.resolve((), UID, sess_ident="graphical-session")
    ended = runtime.reconcile_windows("graphical-session", ended_groups, AtspiWindowSnapshot(), started + 60, 60)
    records += runtime.create_process_records(ended.ended, 0, started + 60)
    computer = Computer.objects.create(hostname="synthetic-steam", status="allowed")
    account = Account.objects.create(computer=computer, uid=UID, mode=AccountMode.OBSERVE)

    send_applications(account, records)
    report = build_activity_report(Account.objects.filter(pk=account.pk), date(2026, 10, 1), date(2026, 10, 2))

    applications = report.timeline.account_applications[account.pk]
    assert {application.app_id for application in applications} == {"steam:client", "steam:game:440"}
    game = next(application for application in applications if application.app_id == "steam:game:440")
    assert game.duration == 60
    assert game.launches == 1

@pytest.mark.parametrize("source", [ObservationSource.ATSPI, ObservationSource.EWMH])
def test_late_steam_window_updates_the_already_synchronized_game_in_reports_and_rule_choices(
    tmp_path: Path, source: ObservationSource,
) -> None:
    proc_root = tmp_path / "proc"
    write_process(proc_root, 190, 1, "/steam/steam", "steam", 190)
    write_process(proc_root, 400, 190, "/synthetic/tf_linux64", "tf_linux64", 400)
    (proc_root / "400" / "environ").write_bytes(b"SteamAppId=440\0")
    reader = ProcessReader(proc_root)
    resolver = WindowProcessResolver(
        reader, create_application_resolver(proc_root, catalog=DesktopCatalog(directories=())),
        observer=ProcessObserver(reader.list_pids),
    )
    runtime = build_runtime()
    started = int(datetime(2026, 10, 1, 12, tzinfo=UTC).timestamp())
    steam_window = build_window(190, "/window/steam", "Steam")
    initial_groups = resolver.resolve((steam_window,), UID, sess_ident="graphical-session")
    runtime.reconcile_windows(
        "graphical-session", initial_groups, AtspiWindowSnapshot(windows=(steam_window,)), started, 0,
    )
    starts = runtime.create_process_records((), 0, started)
    game_start = next(record for record in starts if record.application.ident == "steam:game:440")
    assert game_start.application.name == "Steam game 440"
    computer = Computer.objects.create(hostname="synthetic-late-steam-window", status="allowed")
    account = Account.objects.create(computer=computer, uid=UID, mode=AccountMode.OBSERVE)
    send_applications(account, starts)

    game_window = build_window(400, "/window/game", "Team Fortress 2").model_copy(update={"source": source})
    windows = (steam_window, game_window)
    groups = resolver.resolve(windows, UID, sess_ident="graphical-session")
    observed = runtime.reconcile_windows("graphical-session", groups, AtspiWindowSnapshot(windows=windows), started + 10, 10)
    updates = runtime.create_process_records(observed.ended, 0, started + 10)
    assert observed.started == observed.ended == ()
    assert len(updates) == 1
    assert isinstance(updates[0], ApplicationSnapshot)
    assert updates[0].ident == game_start.ident
    assert updates[0].revision > game_start.revision
    send_applications(account, updates)
    send_applications(account, updates, expected="duplicate")

    accounts = Account.objects.filter(pk=account.pk)
    active = build_activity_report(accounts, date(2026, 10, 1), date(2026, 10, 2))
    active_game = next(usage for usage in active.timeline.account_applications[account.pk] if usage.app_id == "steam:game:440")
    assert active_game.name == "Team Fortress 2"
    assert active_game.launches == 1
    assert active_game.duration == 10
    form = AccountLimitsForm(account=account)
    assert form.app_choices["steam:game:440"] == "Team Fortress 2"

    runtime.reconcile_windows("graphical-session", groups, AtspiWindowSnapshot(windows=windows), started + 10, 0)
    assert runtime.create_process_records((), 0, started + 10) == ()
    groups = resolver.resolve((steam_window,), UID, sess_ident="graphical-session")
    vanished = runtime.reconcile_windows(
        "graphical-session", groups, AtspiWindowSnapshot(windows=(steam_window,)), started + 20, 10,
    )
    assert vanished.started == vanished.ended == ()
    assert runtime.create_process_records((), 0, started + 20) == ()

    rmtree(proc_root / "190")
    rmtree(proc_root / "400")
    ended_groups = resolver.resolve((), UID, sess_ident="graphical-session")
    ended = runtime.reconcile_windows("graphical-session", ended_groups, AtspiWindowSnapshot(), started + 30, 10)
    endings = runtime.create_process_records(ended.ended, 0, started + 30)
    send_applications(account, endings)
    report = build_activity_report(accounts, date(2026, 10, 1), date(2026, 10, 2))
    applications = report.timeline.account_applications[account.pk]
    game = next(usage for usage in applications if usage.app_id == "steam:game:440")
    timeline = build_usage_timeline(accounts, started, started + 30)

    assert game.name == "Team Fortress 2"
    assert game.duration == 30
    assert game.launches == 1
    assert game.last_used == started + 30
    clipped = next(usage for usage in timeline.account_applications[account.pk] if usage.app_id == "steam:game:440")
    assert clipped.duration == game.duration
    assert clipped.last_used == started + 29
    assert ApplicationRun.objects.get(account=account, ident=game_start.ident).app_name == "Team Fortress 2"
    assert ApplicationRun.objects.filter(account=account, app_id="steam:game:440").count() == 1

def test_groups_browser_style_workers_without_application_specific_names(
    tmp_path: Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process(proc_root, 100, 1, "/usr/bin/app-launcher", "launcher", 100)
    write_process(proc_root, 110, 100, BROWSER_EXE, "browser-main", 110)
    write_process(proc_root, 111, 110, BROWSER_EXE, "renderer", 111)
    write_process(proc_root, 112, 111, BROWSER_EXE, "tab-worker", 112)
    write_process(
        proc_root,
        113,
        110,
        "/usr/lib/example-browser/gpu-helper",
        "gpu-helper",
        113,
    )
    write_process(proc_root, 210, 100, BROWSER_EXE, "browser-main", 210)
    write_process(proc_root, 211, 210, BROWSER_EXE, "tab-worker", 211)
    resolver = WindowProcessResolver(ProcessReader(proc_root))
    initial_windows = (
        build_window(110, "/browser/main", "Example Browser"),
        build_window(112, "/browser/tab", "Documentation"),
        build_window(211, "/browser/private", "Private window"),
    )

    initial_groups = resolver.resolve(initial_windows, UID)

    assert [(group.process.pid, len(group.windows)) for group in initial_groups] == [
        (110, 2),
        (210, 1),
    ]
    assert initial_groups[0].process.prc_name == "browser-main"
    assert [owner.pid for owner in initial_groups[0].owners] == [110, 112]
    assert all(group.process.exe == BROWSER_EXE for group in initial_groups)

    runtime = build_runtime()
    first = runtime.reconcile_windows(
        sess_ident="graphical-session",
        groups=initial_groups,
        snapshot=AtspiWindowSnapshot(windows=initial_windows),
        timestamp=1_000,
        elapsed=0,
    )
    assert len(first.started) == 2

    write_process(proc_root, 114, 111, BROWSER_EXE, "replacement-worker", 114)
    replacement_windows = (
        build_window(110, "/browser/main", "Example Browser — renamed"),
        build_window(114, "/browser/replacement", "Documentation — next page"),
        build_window(211, "/browser/private", "Private window"),
    )
    replacement_groups = resolver.resolve(replacement_windows, UID)

    second = runtime.reconcile_windows(
        sess_ident="graphical-session",
        groups=replacement_groups,
        snapshot=AtspiWindowSnapshot(windows=replacement_windows),
        timestamp=1_005,
        elapsed=5,
    )
    records = runtime.create_process_records(
        ended=second.ended,
        min_duration=5,
        timestamp=1_005,
    )

    assert second.started == ()
    assert second.ended == ()
    assert len(runtime.state.prc_runs) == 2
    assert {run.group_ident for run in runtime.state.prc_runs} == {
        "110:110",
        "210:210",
    }
    assert len(records) == 2
    assert all(isinstance(record, ApplicationSnapshot) and record.finished is None for record in records)
    assert all(record.segments == ((1_000, 1_005),) for record in records)
    assert {record.prc_name for record in records} == {"browser-main"}
    assert {record.exe for record in records} == {BROWSER_EXE}

def test_identification_reaches_server_reports_and_rules_without_losing_raw_identity(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    write_process(proc_root, 110, 1, "/usr/bin/gjs-console", "gjs-console", 110)
    write_process(proc_root, 120, 1, "/usr/bin/gjs-console", "gjs-console", 120)
    write_process(proc_root, 190, 1, "/steam/steam", "steam", 190)
    write_process(proc_root, 200, 190, "/steam/steamwebhelper", "steamwebhelper", 200)
    write_process(proc_root, 300, 1, "/usr/bin/xdg-dbus-proxy", "xdg-dbus-proxy", 300)
    write_process(proc_root, 400, 190, "/games/native", "native", 400)
    (proc_root / "110" / "cmdline").write_bytes(b"gjs\0/apps/first.js\0")
    (proc_root / "120" / "cmdline").write_bytes(b"gjs\0/apps/second.js\0")
    (proc_root / "400" / "environ").write_bytes(b"SteamAppId=123\0")
    root = proc_root / "300" / "root"
    root.mkdir()
    (root / ".flatpak-info").write_text("[Application]\nname=org.example.PhotoCraft\n")
    resolver = WindowProcessResolver(
        ProcessReader(proc_root), create_application_resolver(proc_root, catalog=DesktopCatalog(directories=())),
    )
    windows = tuple(build_window(pid, f"/window/{pid}", "Synthetic window") for pid in (110, 120, 200, 300, 400))
    groups = resolver.resolve(windows, UID)
    runtime = build_runtime()
    started = int(datetime(2026, 10, 1, 12, tzinfo=UTC).timestamp())
    observed = runtime.reconcile_windows(
        "graphical-session", groups, AtspiWindowSnapshot(windows=windows), started, elapsed=0,
    )
    records = runtime.create_process_records(ended=(), min_duration=0, timestamp=started)
    ended = runtime.reconcile_windows("graphical-session", (), AtspiWindowSnapshot(), started + 60, elapsed=60)
    records += runtime.create_process_records(ended=ended.ended, min_duration=0, timestamp=started + 60)
    computer = Computer.objects.create(hostname="synthetic-identities", status="allowed")
    account = Account.objects.create(computer=computer, uid=UID, mode=AccountMode.OBSERVE)

    send_applications(account, records)
    report = build_activity_report(Account.objects.filter(pk=account.pk), date(2026, 10, 1), date(2026, 10, 2))

    applications = report.timeline.account_applications[account.pk]
    assert {usage.app_id for usage in applications} == {
        "gjs:/apps/first.js", "gjs:/apps/second.js", "steam:client", "flatpak:org.example.PhotoCraft", "steam:game:123",
    }
    assert all(usage.duration == 60 and usage.launches == 1 for usage in applications)
    proxy = ApplicationRun.objects.get(account=account, app_id="flatpak:org.example.PhotoCraft")
    assert (proxy.prc_name, proxy.exe) == ("xdg-dbus-proxy", "/usr/bin/xdg-dbus-proxy")
    steam = next(window for window in observed.windows if window.application.ident == "steam:client")
    assert steam.state.pid == 200
    assert steam.process.pid == 190
    application = Application.objects.create(name="Steam")
    rule = application.detections.create(app_id="steam:client")
    matcher = AppRuleMatcher(rule.build_client_config())
    assert matcher.matches(steam.process.prc_name, steam.process.exe, steam.observed.title, steam.application.ident)
    assert not matcher.matches("native", "/games/native", "", "steam:game:123")

def send_applications(
    account: Account, records: tuple[ApplicationSnapshot, ...], *, expected: str = "stored",
) -> None:
    """Transmit the latest snapshot per application, like an offline client."""
    latest = {record.ident: record for record in records}
    packet = encode_activity_batch(ActivityBatch(records=tuple(latest.values())))
    receipt = store_activity_batch(account, parse_activity_batch(packet))
    assert {item.ident for item in receipt.results} == latest.keys()
    assert all(item.status == expected for item in receipt.results)

def build_runtime() -> AccountRuntime:
    """Create isolated runtime state for a synthetic process observation."""
    return AccountRuntime(
        UID,
        RuntimeState(
            config_ident=1,
            boot_ident="synthetic-process-tree",
            wnd_seq=0,
            break_till=None,
            sess_runs=[],
            prc_runs=[],
            wnds=[],
            occurrences=[],
        ),
    )

def write_process(
    proc_root: Path,
    pid: int,
    parent_pid: int,
    exe: str,
    name: str,
    started: int,
) -> None:
    """Write a synthetic minimal procfs entry accepted by ProcessReader."""
    directory = proc_root / f"{pid}"
    directory.mkdir(parents=True)
    stat_fields = ["S", f"{parent_pid}", *("0" for _ in range(17)), f"{started}"]
    directory.joinpath("stat").write_text(
        f"{pid} ({name}) {" ".join(stat_fields)}\n",
        encoding="utf-8",
    )
    directory.joinpath("status").write_text(
        f"Uid:\t{UID}\t{UID}\t{UID}\t{UID}\n",
        encoding="utf-8",
    )
    directory.joinpath("comm").write_text(f"{name}\n", encoding="utf-8")
    directory.joinpath("exe").symlink_to(exe)
    directory.joinpath("cgroup").write_text(
        f"0::{BROWSER_CGROUP}\n",
        encoding="utf-8",
    )

def build_window(pid: int, path: str, title: str) -> AtspiWindow:
    return AtspiWindow(
        bus=":1.50",
        path=path,
        pid=pid,
        title=title,
        role=WindowRole.FRAME,
    )
