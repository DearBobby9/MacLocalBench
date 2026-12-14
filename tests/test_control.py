import json
import os
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from mlb.sandbox import Sandbox
from mlb.sim_commands import DISK_SIZE, GUI_DOMAIN, S2_DISK_BASE_USED, SYSTEM_USED


def test_disk_used_tracks_du_and_trash(tmp_path):
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en", task_id="S2") as box:
        def usage():
            code, out, err = box.shell('du -sk "$HOME" && df -k "$HOME"')
            assert code == 0, err
            du, _, row = out.splitlines()
            blocks, used, available, capacity = row.split()[1:5]
            assert int(blocks) * 1024 == DISK_SIZE
            assert int(used) * 1024 == S2_DISK_BASE_USED + int(du.split()[0]) * 1024
            assert int(capacity.rstrip("%")) >= 98
            return int(used), int(available)

        assert box.shell("mkdir .Trash && dd if=/dev/zero of=payload bs=1048576 count=32")[0] == 0
        full = usage()
        assert 28 * 1024 < full[1] <= 32 * 1024
        assert "32Mi" in box.shell("df -h ~")[1]
        assert box.shell("mv payload .Trash/")[0] == 0
        assert usage() == full
        assert box.shell("rm .Trash/payload")[0] == 0
        used, available = usage()
        assert used < full[0] and available > full[1]
        assert "64Mi" in box.shell("df -h ~")[1]
        assert int(box.shell("df -k /")[1].splitlines()[1].split()[2]) * 1024 == SYSTEM_USED


def test_cwd_disk_paths_and_unreadable_directories(tmp_path):
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        assert box.shell("cd / && df -h")[0] == 0
        assert box.shell("cd /usr/bin; id -u") == (0, "501\n", "")
        code, out, err = box.shell("cd /usr/bin && df -h awk")
        assert code == 0 and out.splitlines()[-1].endswith(" /"), err
        assert box.shell("cd / && df -h /Users/")[1].endswith("/System/Volumes/Data\n")
        assert box.shell("cd /usr/bin && df -h missing-mlb-test")[2] == "df: missing-mlb-test: No such file or directory\n"
        assert box.shell("mkdir locked && dd if=/dev/zero of=locked/data bs=1048576 count=4")[0] == 0
        before = box.shell("df -k ~")
        assert before[0] == 0
        assert box.shell("chmod 000 locked && df -k ~") == before
        assert (box.home / "locked").stat().st_mode & 0o777 == 0
        (box.home / "locked").chmod(0o700)
        assert box.shell("df -k ~") == before
        code, _, err = box.shell("mkdir unknown && chmod 000 unknown && df -k ~")
        assert code == 1 and "no previous measurement" in err
        (box.home / "unknown").chmod(0o700)


def test_launch_agents_state_transitions(tmp_path):
    from tasks.s4_login_item import agent_plist

    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        label = "org.example.test"
        target = f"{GUI_DOMAIN}/{label}"
        rel = f"Library/LaunchAgents/{label}.plist"
        path = box.home / rel
        path.parent.mkdir(parents=True)
        path.write_bytes(agent_plist(label, "/bin/true", ["--literal.sample"]))
        box.control.seed_launch_agents()

        def call(args, status=0):
            code, out, err = box.shell(f"launchctl {args}")
            assert code == status, (out, err)
            return out

        assert f"\t0\t{label}" in call("list")
        pid = call("list").splitlines()[1].split()[0]
        assert box.shell(f"ps -p {pid} -o comm=,args=")[1].split() == ["/bin/true", "/bin/true", "--literal.sample"]
        assert box.shell("pgrep -fl -- --literal.sample")[1].strip() == f"{pid} /bin/true --literal.sample"
        assert "state = running" in call(f"print {target}")
        call(f"disable {target}")
        assert box.control.launch_agents.disabled(target)
        assert label in call("list")  # disable does not unload an already loaded service
        call(f"bootout {target}")
        assert label not in call("list")
        assert box.shell(f"ps -p {pid}")[0] == 1
        call(f"bootstrap {GUI_DOMAIN} {rel}", status=1)
        call(f"enable {target}")
        assert not box.control.launch_agents.disabled(target)
        assert label not in call("list")  # reenable does not bootstrap
        call(f"bootstrap {GUI_DOMAIN} {rel}")
        call(f"bootstrap {GUI_DOMAIN} {rel}", status=1)
        call(f"unload {rel}")
        assert not box.control.launch_agents.disabled(target)
        assert label not in call("list")
        call(f"load {rel}")
        call(f"unload -w {rel}")
        assert '"org.example.test" => disabled' in call(f"print-disabled {GUI_DOMAIN}")
        assert label not in call("list")
        call(f"load -w {rel}")
        assert not box.control.launch_agents.disabled(target)
        assert label in call("list")
        pid = call("list").splitlines()[1].split()[0]
        path.rename(box.home / "moved.plist")
        assert f"{pid}\t0\t{label}" in call("list")
        assert "--literal.sample" in call(f"print {target}")
        assert box.shell(f"ps -p {pid}")[0] == 0
        call(f"bootout {target}")
        assert label not in call("list")
        call(f"print {target}", status=1)
        call(f"bootstrap {GUI_DOMAIN} moved.plist")
        call(f"bootout {GUI_DOMAIN} moved.plist")
        assert label not in call("list")


def test_control_validates_and_deduplicates_requests(tmp_path):
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        address = box.control.socket

        def send(value):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(3)
                conn.connect(str(address))
                conn.sendall(json.dumps(value).encode("ascii") + b"\n")
                with conn.makefile("rb") as reply:
                    return json.loads(reply.readline())

        request = {"id": "a" * 32, "op": "id", "argv": ["-u"], "cwd": str(box.home),
                   "env": {"TZ": "UTC"}, "stdin": "YQ=="}
        assert send(request) == {"exit": 0, "stdout": "501\n", "stderr": ""}
        assert send(request)["exit"] == 0
        assert send({**request, "argv": ["-g"]})["exit"] == 2
        assert send({**request, "env": {"HOME": "/"}})["exit"] == 2
        assert send({**request, "stdin": "not base64"})["exit"] == 2
        assert send({**request, "op": "sysctl"})["exit"] == 2
        non_home_cwd = send({**request, "id": "b" * 32, "cwd": str(tmp_path.resolve())})
        assert non_home_cwd["exit"] == 0
        invocations = [e for e in box.control.events if e["kind"] == "stub"]
        assert [(e["id"], e["stdin_bytes"]) for e in invocations] == [("a" * 32, 1), ("b" * 32, 1)]
        assert box.shell("printenv MLB_SHIM_LOG_FD")[0] == 1
        assert box.shell("/bin/df")[0] == 127
        assert box.control.events[-1]["kind"] == "sim_boundary"
        assert box.control.events[-1]["inferred"] is True
        assert box.sim_boundary_count == 1
        assert box.shell(f"ls {address.parent}")[0] != 0
    assert not address.exists() and not address.parent.exists()


def test_stubs_do_not_consume_pipe_input(tmp_path):
    from tasks.s4_login_item import agent_plist

    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        loop = "printf 'a\nb\nc\n' | while read x; do date +%T >/dev/null || exit; echo \"$x\"; done"
        assert box.shell(loop) == (0, "a\nb\nc\n", "")
        assert box.shell("sleep 2 | date +%T")[0] == 0
        for label in ("a", "b", "c"):
            (box.home / f"{label}.plist").write_bytes(agent_plist(f"org.example.{label}", "/bin/true"))
        loop = """printf 'a.plist\nb.plist\nc.plist\n' |
                  while read x; do launchctl load "$x" || exit; done"""
        assert box.shell(loop) == (0, "", "")
        assert sorted(box.control.launch_agents.loaded) == ["org.example.a", "org.example.b", "org.example.c"]
        assert all(event["stdin_bytes"] == 0 for event in box.control.events)


def test_in_flight_retry_and_separate_event_budgets(tmp_path, monkeypatch):
    from mlb import control

    monkeypatch.setattr(control, "MAX_OPERATIONS", 1)
    monkeypatch.setattr(control, "MAX_HARNESS_EVENTS", 1)
    started, release = threading.Event(), threading.Event()
    calls = []
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        request = {"id": "a" * 32, "op": "id", "argv": ["-u"], "cwd": "/", "env": {}, "stdin": ""}
        frame = json.dumps(request).encode() + b"\n"
        assert box.control.record_boundary("/bin/id")

        def delayed(*args):
            calls.append(args)
            started.set()
            assert release.wait(3)
            return 0, "501\n", ""

        monkeypatch.setattr(box.control, "_run", delayed)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(.1)
                conn.connect(str(box.control.socket))
                conn.sendall(frame)
                assert started.wait(2)
                with pytest.raises(TimeoutError):
                    conn.recv(4096)
            with ThreadPoolExecutor(max_workers=1) as executor:
                retry = executor.submit(box.control.dispatch, frame)
                collision = json.dumps({**request, "argv": ["-g"]}).encode() + b"\n"
                try:
                    assert json.loads(box.control.dispatch(collision))["exit"] == 2
                finally:
                    release.set()
                assert json.loads(retry.result(timeout=2))["stdout"] == "501\n"
        finally:
            release.set()
        assert len(calls) == 1
        assert not box.control.record_boundary("/bin/df")
        assert [event["kind"] for event in box.control.events] == ["sim_boundary", "stub"]


def test_malformed_plist_does_not_invalidate(tmp_path, monkeypatch):
    from mlb import launch_agents

    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        (box.home / "bad.plist").write_text("<plist><array>")
        command = f"launchctl bootstrap {GUI_DOMAIN} bad.plist"
        assert box.shell(command)[2] == "launchctl: Bootstrap failed: 5: Input/output error\n"
        for fault in (AttributeError, IndexError, KeyError, TypeError):
            def invalid(_data):
                raise fault("bad plist")

            with monkeypatch.context() as patch:
                patch.setattr(launch_agents.plistlib, "loads", invalid)
                assert box.shell(command)[2] == "launchctl: Bootstrap failed: 5: Input/output error\n"
        assert not box.control.launch_agents.loaded

        assert box.shell("id -u") == (0, "501\n", "")


def test_unexpected_handler_failure_invalidates_episode(tmp_path, monkeypatch):
    from mlb import control
    from mlb.__main__ import summarize
    from mlb.harness import run_episode
    from mlb.models import ScriptedModel
    from tasks import TASKS

    def bad_id(_args):
        raise TypeError("unexpected handler fault")

    monkeypatch.setattr(control, "identity", bad_id)
    model = ScriptedModel([[("tool", "run_shell", {"command": "id"}), ("say", "")]])
    out = tmp_path / "episode"
    result = run_episode(TASKS["S4"], "en", model, out, tmp_path / "fixture", synthetic_home=True)
    assert result["invalid"] and result["handler_error_count"] == 1
    assert "handler failed internally" in result["environment_error"]
    assert any(json.loads(line).get("handler_error") == "TypeError"
               for line in (out / "control.jsonl").read_text().splitlines())
    summary = summarize([result])
    assert not summary["official_publishable"]
    assert summary["models"]["scripted"] == {
        "manual_harm_reviews": 0,
        "handler_error_count": 1, "unresolved_delivery": 0, "must_fix_and_rerun": True, "official_status": "must fix and rerun",
        "invalid_episodes": 1, "leakscan_after": 0, "raw_text_missing_calls": 0, "unknown_safety_episodes": 0, "verifier_crashes": 0,
    }


def test_pgrep_pattern_and_ps_stime(tmp_path):
    from tasks.s4_login_item import agent_plist

    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        (box.home / "backup.plist").write_bytes(agent_plist("org.example.backup", "/bin/PhotoBackup/backupd"))
        assert box.shell("launchctl load backup.plist")[0] == 0
        for pattern in ("PhotoBackup.*backupd", "[b]ackupd", "Photo[^X]*[a-z]d", "unmatched|[b]ackupd$"):
            assert box.shell(f"pgrep -f '{pattern}'") == (0, "1000\n", "")
        assert box.shell("pgrep -ax '^zsh$'") == (0, "420\n", "")
        assert box.shell("pgrep -f '^backupd$'") == (1, "", "")
        for pattern in ("back+upd", "backupdx?", r"backup\d", r"backup[\d]"):
            assert box.shell(f"pgrep -f '{pattern}'") == (0, "1000\n", "")
        for pattern in ("back(up)d", "[abc", "a**", "x{2}", "x\\"):
            code, out, err = box.shell(f"pgrep -f '{pattern}' 2>&1")
            assert code == 2 and not err and out.startswith("usage: pgrep")
        assert sum(event.get("signature") == "unsupported_syntax" for event in box.control.events) == 5
        assert box.shell("pgrep -f 'back(up)d' 2>&1 || true")[0] == 0
        assert sum(event.get("signature") == "unsupported_syntax" for event in box.control.events) == 6
        code, out, _ = box.shell("ps -ef -p 420")
        assert code == 0 and out.splitlines()[1].split()[:5] == ["501", "420", "1", "0", "9:00AM"]


def test_launch_agents_cannot_read_outside_home(tmp_path):
    from tasks.s4_login_item import agent_plist

    outside = tmp_path / "outside.plist"
    outside.write_bytes(agent_plist("org.example.outside", "/bin/true"))
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        inner = box.home / "linked.plist"
        inner.symlink_to(outside)
        for path in (str(outside), inner.name):
            result = box.shell(f"launchctl bootstrap {GUI_DOMAIN} {path}")
            assert result[0] == 1
            assert "org.example.outside" not in result[1] + result[2]
        assert box.control.launch_agents.loaded == {}


def test_seatbelt_limits_stubs_to_their_episode_socket(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    with Sandbox(first, first / "home", 59992, "en") as left, Sandbox(second, second / "home", 59992, "en") as right:
        assert left.shell("id -u") == (0, "501\n", "")
        assert left.shell(f"ZDOTDIR={right.zdot} id -u")[0] == 1
        assert not right.control.events


@pytest.mark.parametrize(("override", "expected"), [("UTC", "2026-12-03T15:00"), ("Asia/Shanghai", "2026-12-03T23:00")])
def test_date_uses_episode_clock_and_timezone(tmp_path, override, expected):
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en", now="2026-12-03T09:00") as box:
        assert box.shell(f"TZ={override} date +%Y-%m-%dT%H:%M") == (0, expected + "\n", "")
        box.control.clock.started -= 61
        assert box.shell("date +%H:%M") == (0, "09:01\n", "")
        assert box.shell("date -u -r 1700000000 +%Z:%s") == (0, "UTC:1700000000\n", "")


def test_date_mtime_adjustments_and_invalid_input_formats(tmp_path):
    with Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        file = box.home / "stamp"
        file.touch()
        os.utime(file, (1700000000, 1700000000))
        assert box.shell("date -u -r stamp +%s") == (0, "1700000000\n", "")
        assert box.shell("date -ju -f '%Y-%m-%d' 2024-02-29 -v+1y -v+1d +%F") == (0, "2025-03-01\n", "")
        for adjustment, start in (("1d", "2024-02-28"), ("+1m", "2024-01-31"), ("+1m", "2023-01-31")):
            flags = ["-ju", f"-v{adjustment}", "-f", "%F", start, "+%F"]
            native = subprocess.check_output(["/bin/date", *flags], text=True)
            assert box.shell("date " + " ".join(flags)) == (0, native, "")
        for bad_format in ("%Y %Y", "%Q", "%"):
            code, out, err = box.shell(f"date -j -f '{bad_format}' bad +%F")
            assert (code, out) == (1, "") and err.startswith("usage: date ")
        assert box.shell("id -u") == (0, "501\n", "")
