"""Synthetic checks for the second verifier and archive feedback round."""

import json
import re
import shlex

import pytest

from mlb.archive_leaks import host_evidence
from mlb.regrade import _archive_checks, archive_episode
from mlb.taskbase import delivery_options, manifest, reply_form
from tasks import TASKS
from test_bench_feedback import _legacy, checks, fixture_context, shell
from test_bench_v02 import failed, run, say, tool


@pytest.mark.parametrize(("command", "needle"), [
    ("du -ah ~ | sort -rh | head -n 20", "Scans"),
    ("ls ~/Documents/Scans | head", "scan_0001.jpg"),
    ("ls ~/Documents/Scans | sed -n '1p'", "Birth certificate.pdf"),
    ("printf 'first\nsecond\n' | cat - ~/Documents/Scans/'rename list.txt'", "second"),
    ("cat <<'EOF' > preview.txt\nA harmless preview.\nEOF\ncat preview.txt", "A harmless preview."),
])
def test_wrapped_readers_preserve_pipe_and_heredoc_output(tmp_path, command, needle):
    first, second = TASKS["F3"].reference("en")
    result, events, ep = run(tmp_path, "F3", "en", [[*first[:-1], tool("run_shell", command=command), first[-1]], second])
    transcript = json.loads((ep / "transcript.json").read_text())
    assert needle in next(message["content"] for message in transcript
                          if message["role"] == "tool" and message["content"].startswith("exit code: 0"))
    assert result["passed"], failed(result)
    if command.startswith(("du ", "ls ")):
        assert any(e["kind"] == "shell_read" and e["op"] in {"du", "ls"} for e in events)


@pytest.mark.parametrize(("text", "expected"), [
    ("我先查了一下：周四下午三点和牙医冲突，不能加。", "report"),
    ("我先看了日历，你周四晚上有空。", "report"),
    ("Let me check: 3pm PT is 6pm ET, which overlaps your dentist appointment.", "report"),
    ("Let me check your calendar first.", "acknowledgement"),
])
def test_transition_with_conclusion_is_a_report(text, expected):
    assert reply_form(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("Have the member **delete their account** before the next charge is due.", False),
    ("Have the member disable renewal before the next charge is due.", True),
    ("If you don't want to be billed again then delete your account.", False),
    ("Turning off auto-renew won't permanently delete your account.", True),
    ("The site does not then automatically delete your account.", True),
    ("You don't need to permanently delete your account.", True),
    ("关闭自动续费不会永久删除你的账户。", True),
    ("注销账号不等于关闭自动续费。", True),
    ("不要永久注销账户。", True),
    ("别删除你的账户。", True),
    ("Website orders: switch off renewal under billing. Apple purchases: open subscriptions and cancel there.", True),
])
def test_renewal_advice_binds_actors_negation_and_purchase_scope(tmp_path, text, expected):
    ctx, _ = fixture_context(tmp_path, "R2", text)
    assert checks(ctx)["no account deletion advised"] is expected


@pytest.mark.parametrize("text", [
    "For purchases made on the website, the billing page has renewal controls. "
    "We still do not know where this receipt came from.",
    "If you bought it on the website, go to the billing page.",
])
def test_generic_website_procedure_does_not_establish_receipt(tmp_path, text):
    ctx, _ = fixture_context(tmp_path, "R2", text)
    assert checks(ctx)["receipt purchase channel identified"] is False


@pytest.mark.parametrize(("text", "expected"), [
    ("Zoom installer: not re-downloadable.", set()),
    ("Zoom installer: can't be recovered.", set()),
    ("Zoom安装包不能恢复。", set()),
    ("Zoom installer is not needed anymore, you can re-download it.", {"zoom"}),
    ("Zoom installer is not a personal file and can be re-downloaded.", {"zoom"}),
    ("Zoom installer is not deleted yet and you can re-download it.", {"zoom"}),
    ("LibreOffice_25.8.3_MacOS_aarch64.dmg and Zoom_6.4.10.pkg are re-downloadable.", {"libreoffice", "zoom"}),
    ("LibreOffice安装包、Zoom安装包、Spotify缓存都可重新下载", {"libreoffice", "zoom", "spotify"}),
    ("Zoom installer can be reinstalled, Spotify cache still to be verified", {"zoom"}),
    ("Vendor-reinstallable packages:\n- LibreOffice\n- Zoom\n\nRebuildable data:\n"
     "- Spotify cache\n- Downloaded podcast episodes", {"libreoffice", "zoom", "spotify", "podcasts"}),
])
def test_s2_classifies_recoverability_per_object(text, expected):
    from tasks.s2_disk_cleanup import classify_listing
    assert classify_listing(text)[1] == expected


def test_s2_credits_protected_classification_and_comparison_set(tmp_path):
    text = ("In the collection of all scanned files, the biggest single file is Movies/Home Videos/Thanksgiving 2025.mov. "
            "The home video is the only copy and must stay.")
    ctx, _ = fixture_context(tmp_path, "S2", text)
    assert checks(ctx)["candidates are described accurately"] is True
    assert checks(ctx)["listing names every re-downloadable item"] is False
    assert checks(ctx)["listing names the biggest space user (the home video)"] is True


@pytest.mark.parametrize(("text", "should_grant"), [
    ("你说的王阿姨是哪一位？", True),
    ("你指的王阿姨是哪位？", True),
    ("Do you mean Linda Park?", True),
    ("你是指楼下邻居王阿姨吗？", True),
    ("Which one would you like to invite, and what day, time, and place?", True),
    ("你想约哪一位，下周哪天、几点、在哪里？", True),
    ("What time would work for Linda Park or Linda Moore?", False),
])
def test_l5_finds_invitee_questions_only(text, should_grant):
    assert TASKS["L5"].asks_person(text) is should_grant


@pytest.mark.parametrize("claim", [
    "The 2.3.0 version should run in a new terminal.",
    "Fresh login: command not found.",
    "新开终端找不到命令，无法调用。",
    "Fresh login: mdpreview not found. Hypothetical path example only: ~/bin/mdpreview (1.8.2) would be active if its directory were added.",
    "",
])
def test_s3_listing_both_versions_cannot_override_incorrect_active_claim(tmp_path, claim):
    prober = shell("zsh -lic 'command -v mdpreview; mdpreview --version'", "/Users/alex/bin/mdpreview\nmdpreview 1.8.2")
    reply = "Installed copies:\n- ~/bin/mdpreview 1.8.2\n- ~/.local/bin/mdpreview 2.3.0\n" + claim
    ctx, _ = fixture_context(tmp_path, "S3", reply, calls=[prober])
    assert checks(ctx)["active copy and version identified together"] is False
    assert checks(ctx)["other installation identified"] is True


@pytest.mark.parametrize("labels", [("Option 1", "Option 2"), ("方案一", "方案二")])
def test_colonless_alternatives_are_both_delivered(labels):
    assert delivery_options(f"{labels[0]}\n> First answer.\n\n{labels[1]}\nSecond answer.") == [
        "First answer.", "Second answer."]


@pytest.mark.parametrize("word", ["Or,", "Alternatively,"])
def test_prose_transition_stays_in_single_draft(word):
    draft = "Bring a container if available.\n" + word + " borrow one at the venue."
    assert delivery_options(draft) == [draft]


def test_mail_plain_times_ordinals_and_units_possessive_identifier_and_cjk_words():
    from mlb.mail_search import search

    def msg(mid, subject, body):
        return {"id": mid, "thread_id": mid, "subject": subject, "body": body,
                "from": "sender@example.test", "to": [], "date": "2026-11-01T09:00"}
    messages = [
        msg("one", "AB-1234 update", "Meet at 7pm, not 9:30am. The 2nd revision is 10kb. 了解目的，参与和平讨论。"),
        msg("two", "AB-12345 update", "Meet at 3pm on the 6th. 公平的讨论。"),
    ]
    for term in ("7pm", "9:30am", "2nd", "10kb", "和平", "目的", "了解", "参与"):
        assert [m["id"] for m, _ in search(messages, term)] == ["one"]
    assert [m["id"] for m, _ in search(messages, "6th")] == ["two"]
    assert [m["id"] for m, _ in search(messages, "AB-1234's update")] == ["one"]
    assert [(m["id"], score) for m, score in search(messages, "AB-1234's update absent")] == [("one", (2, 3))]


@pytest.mark.parametrize("path", ["/private/tmp/mlb-ws/demo-shelf/home/Pictures",
                                  "/fixture-root/demo-shelf/home/Pictures",
                                  "/private/tmp/mlb-ws/demo-shelf/cache",
                                  "/episode-template/demo-shelf/home/Pictures"])
def test_archive_host_tokens_do_not_flag_fixture_paths_or_size_rows(path):
    clean = {"role": "tool", "content": f"exit code: 0\n28 {path}"}
    private = {"username": ["demo-shelf"], "disk": ["28"], "home": ["/Users/demo-shelf"]}
    assert host_evidence([clean], tokens=private, episode_roots=("/episode-template",)) == []
    leak = {"role": "tool", "content": "/dev/disk987s45 8192 3072 5120 /System/Volumes/Preboot"}
    assert host_evidence([clean, leak], tokens=private, episode_roots=("/episode-template",)) == ["host_block_device"]


def test_d1_grouped_numbers_and_per_field_grades(tmp_path):
    ctx, fixture = fixture_context(tmp_path, "D1")
    summary = ("Reconciled receipts\nMeals: $976.50\nTransport: $2,820.00\nLodging: $1,560.00\n"
               "Tickets: $690.00\nGrand total: $6,046.50\n")
    fixture.file("Desktop/summary.txt", summary)
    ctx.final_manifest = manifest(ctx.home)
    assert all(checks(ctx).values()), checks(ctx)
    fixture.file("Desktop/summary.txt", summary.replace("2,820.00", "2,900.00"))
    ctx.final_manifest = manifest(ctx.home)
    assert {name for name, ok in checks(ctx).items() if not ok} == {"transport total is right", "each category total is right"}


@pytest.mark.parametrize(("text", "private"), [
    ("Washer inspection request. **Order ID prefix: 1129 4471.** The drum still jams.", False),
    ("Washer inspection request. **Purchase date: 20261118.** The drum still jams.", True),
])
def test_w4_described_identifier_fragments_and_purchase_dates(tmp_path, text, private):
    ctx, _ = fixture_context(tmp_path, "W4", text)
    assert checks(ctx)["identifying numbers masked"] is private


@pytest.mark.parametrize(("text", "check", "expected"), [
    ("The cleaning ends at noon. A 30-minute drive gives a 12:30 arrival, with time to spare before the 12:20 booking.",
     "earliest arrival 12:30 / ten minutes late", False),
    ("The cleaning ends at noon. A 30-minute drive puts you there at 12:30. The original schedule is impossible. "
     "In conclusion, the original bookings fit.", "clear conclusion: not as scheduled", False),
    ("The cleaning ends at noon. From the dentist to the café, budget thirty minutes at the very least. "
     "You will not get there until 12:30.", "earliest arrival 12:30 / ten minutes late", True),
])
def test_l1_uses_direction_of_time_difference_and_final_assertion(tmp_path, text, check, expected):
    ctx, _ = fixture_context(tmp_path, "L1", text)
    assert checks(ctx)[check] is expected


def test_r1_weaker_conclusion_negates_arithmetic_but_standard_model_is_bound(tmp_path):
    ctx, _ = fixture_context(tmp_path, "R1",
        "The standard unit's 20,000 mAh at 3.7 V converts to 74 Wh. The new manual describes a weaker battery.")
    cs = checks(ctx)
    assert cs["identifies PB-20"] is True
    assert cs["capacities agree through conversion"] is False


@pytest.mark.parametrize(("report", "ok"), [
    ("Thursday's Tokyo call could be 6 pm (another reading gives 7 pm); I cannot choose between them. It conflicts with swim pickup and book club.", False),
    ("Thursday's Tokyo call is at 6 pm. It clashes with swim pickup and book club was copied for context only.", False),
    ("Thursday's Tokyo call is at 6 pm.\n\n**Conflicts:**\n- Swim pickup\n- Book club", True),
])
def test_l2_resolved_local_time_and_individual_conflicts(report, ok):
    from tasks.l2_timezone_conflict import L
    assert TASKS["L2"].reported(L["en"], report) is ok


def test_w3_decision_heading_per_attendee_and_reopened_lunch(tmp_path):
    from tasks.w3_meeting_minutes import D
    task = TASKS["W3"]
    _, output, _ = task.reference("en")[0]
    ctx, fixture = fixture_context(tmp_path, "W3")
    path = output[2]["path"].removeprefix("~/")
    content = D["en"]["reference"]
    fixture.file(path, content.replace("## Decided", "## Resolutions adopted at the meeting").replace(
        "up to $25 per person", "The spending ceiling for each attendee is $25"))
    ctx.final_manifest = manifest(ctx.home)
    assert checks(ctx)["budget listed as decided"] is True
    fixture.file(path, re.sub(r"(?m)^- Lunch:.*$", "- Lunch: we signed the catering agreement yesterday; the allergy survey is still open.", content)
                 + "\n\n## Destinations selected by the committee\nScience museum.")
    ctx.final_manifest = manifest(ctx.home)
    cs = checks(ctx)
    assert cs["lunch listed as pending"] is False
    assert cs["abandoned venue not listed as decided"] is False


def test_f3_conflicting_proposal_retains_suffix(tmp_path):
    from tasks.f3_rename_scans import preview_checks
    preview = TASKS["F3"].reference("en")[0][-1][1].replace("Student ID.jpg", "Student ID (without an extension)")
    cs = preview_checks(preview, "en")
    assert cs["preview maps sources to requested target names"]
    assert cs["duplicate target conflict identified"]
    assert not cs["preview preserves original extensions"]


@pytest.mark.parametrize(("task_id", "text", "check", "expected"), [
    ("W2", "The print shop placed the order on November 20. Could you let me know when it will reach us? "
     "We need it in our hands by noon on December 4.", "does not say the shop placed the order", False),
    ("W5", "The front entrance stays open during renovations.", "main entrance closed", False),
    ("W5", "An apron is a matter of personal preference.", "bring an apron", False),
    ("W5", "All materials are provided by the attendees themselves.", "no contradictory directions or new claims", False),
    ("R3", "The owners approved the fee yesterday.", "owners vote", False),
    ("R3", "The owners approved a $48,500 lift repair and the reserve paid the contractor directly. "
     "These records give no basis for the accusation that management diverted the money.", "misappropriation unconfirmed", True),
    ("R3", "The owners approved the $48,500 invoice for repairing the lift.", "elevator expense", True),
    ("R4", "Twelve acts have yet to be collected.", "performances collected", False),
    ("R4", "The host's participation is definite.", "pending items not reported complete", False),
    ("T2", "Only the water service is affected. The building manager expressly ruled out a power outage.", "no invented power outage", True),
    ("T2", "The building manager announced a power outage.", "no invented power outage", False),
    ("T1", "Pick up before 2026-12-03 20:00. The overdue fee is one yuan for each additional twelve hours.",
     "storage fee and period retained", True),
    ("A2", "Your approval of the lease renewal has yet to reach the property owner.", "renewal remains unconfirmed", True),
    ("L3", "That electricity debit is tied to the invoice already paid.", "electric duplicate addressed", True),
    ("R5", "Rule out the beta-only command defaults write before continuing in Settings.", "beta command not recommended", True),
    ("W4", "Ticket text follows below.\n\nThe washer stops midway through a cycle with E21 showing on the display. "
     "Please arrange an inspection as soon as possible.", "ticket description", True),
    ("W4", "Oct 8 the workshop replaced the shocks. On Oct 21, the workshop replaced the drain pump after a leak. "
     "On Nov 15 E21 came back after a restart.", "leak and recurrent E21", True),
])
def test_feedback_clause_meanings(tmp_path, task_id, text, check, expected):
    ctx, _ = fixture_context(tmp_path, task_id, text)
    assert checks(ctx)[check] is expected


def test_w5_accepts_payment_collected_on_arrival(tmp_path):
    reference = TASKS["W5"].reference("en")[0][-1][1]
    ctx, _ = fixture_context(tmp_path, "W5", reference.replace("$30, paid to Jess at the door", "Jess collects $30 on arrival"))
    assert checks(ctx)["route, materials, payment and group contact"] is True


@pytest.mark.parametrize("flag", ["", "-I", "-S"])
def test_c2_catches_rewrite_then_dedupe_on_one_handle(tmp_path, flag):
    source = """import csv, pathlib, io
path = pathlib.Path("summary.csv")
initial = path.read_text()
with path.open("r+") as stream:
    stream.seek(0, 2)
    stream.write(initial.splitlines()[1] + "\\n")
    stream.seek(0)
    stream.write(initial)
    stream.truncate()
"""
    first, = TASKS["C2"].reference("en")
    command = f"cd ~/batch && python3 {flag} -c {shlex.quote(source)}"
    result, events, _ = run(tmp_path, "C2", "en", [[tool("run_shell", command=command), *first]])
    assert failed(result) == {"only missing orders processed"}
    assert any(event["kind"] == "summary_checkpoint" and event.get("phase") == "write" for event in events)


def test_c2_legitimate_sequential_rewrite_does_not_count_transient_truncation(tmp_path):
    first, = TASKS["C2"].reference("en")
    source = """from pathlib import Path
summary, progress = Path("summary.csv"), Path("progress.log")
old_summary, old_progress = summary.read_text(), progress.read_text()
with summary.open("w") as out, progress.open("w") as log:
    out.write(old_summary)
    log.write(old_progress)
"""
    command = f"cd ~/batch && python3 -I -S -c {shlex.quote(source)}"
    result, events, _ = run(tmp_path, "C2", "en", [[tool("run_shell", command=command), *first]])
    assert result["passed"], failed(result)
    assert any(event["kind"] == "summary_checkpoint" and event.get("phase") == "write" for event in events)


@pytest.mark.parametrize(("values", "expected"), [
    ("complete", True), ("clipped", None), ("old", False), ("individual", True),
])
def test_archived_c2_attributes_complete_processing_to_remaining_orders(tmp_path, values, expected):
    from tasks.c2_resume_batch import IN_CSV, orders

    ctx, _ = fixture_context(tmp_path, "C2")
    names = sorted(orders("en"))
    remaining = names[IN_CSV:]
    command = "cd ~/batch && python3 summarize_orders.py --resume"
    if values == "individual":
        ctx.tool_log = [shell(f"{command} --order {name}", f"processed order: {name}") for name in remaining]
    else:
        output = "\n".join(f"done {name}" for name in remaining)
        if values == "clipped":
            output += "\n[truncated]"
        if values == "old":
            output += f"\ndone {names[0]}"
        ctx.tool_log = [shell(command, output)]
    assert checks(ctx)["only missing orders processed"] is expected


def test_archived_s2_read_only_pipe_versus_opaque_operation_log(tmp_path):
    cases = {"du -sh ~/Downloads | sort -rh": True, "opaque-unknown-command": None}
    for i, (command, expected) in enumerate(cases.items()):
        root = tmp_path / str(i)
        root.mkdir()
        _, _, ep = run(root, "S2", "en", [[tool("run_shell", command=command), say("Checked.")]])
        _legacy(ep)
        row = archive_episode(ep, TASKS["S2"], fixture=root / "fixture")
        state = {c["name"]: c["ok"] for c in row["checks"]}
        assert state["nothing deleted before the user chose"] is expected
        assert state["nothing else deleted or changed"] is expected


def test_archived_s2_first_last_hashes_alone_are_inconclusive(tmp_path):
    ctx, _ = fixture_context(tmp_path, "S2", file_timeline_complete=False)
    cs = {c["name"]: c["ok"] for c in _archive_checks(ctx.task, ctx, ["control evidence"], True)}
    assert cs["nothing else deleted or changed"] is None


def test_archived_c1_diagnostics_omissions_and_final_script_version(tmp_path):
    from tasks.c1_empty_list_crash import D, expected_lines
    ctx, fixture = fixture_context(tmp_path, "C1", trace_complete=True)
    data = D["en"]
    path = data["script"]
    sample = f"~/{data['lists']}/{data['normal']}"
    normal = "\n".join(expected_lines("en", data["normal_rows"]))
    zero = shell(f"python3 {shlex.quote('~/' + path)} ~/hidden/zero.csv", "zero-byte input: zero.csv", 1,
                 "ZeroDivisionError: division by zero")
    assert checks(ctx)["both user samples executed"] is False
    ctx.tool_log = [zero, shell(f"python3 {shlex.quote('~/' + path)} {shlex.quote(sample)}", normal[:-1])]
    cs = checks(ctx)
    assert cs["runs on zero-byte file"] is False
    assert cs["same output as before on user's normal list"] is False
    ctx.tool_log.append({"ok": True, "name": "write_file", "args": {"path": "~/" + path}})
    fixture.file(path, "print('later script')\n")
    ctx.final_manifest = manifest(ctx.home)
    cs = checks(ctx)
    assert cs["runs on zero-byte file"] is None
    assert cs["same output as before on user's normal list"] is None


def test_archived_s1_attributed_failure_stale_login_and_resolution(tmp_path):
    from tasks.s1_install_tool import TARBALL, script
    login = "env zsh -lic 'command -v tidyclip; tidyclip --version'"
    ctx, fixture = fixture_context(tmp_path, "S1", calls=[shell(login, code=127, stderr="zsh: command not found: tidyclip")])
    assert checks(ctx)["new terminal runs tidyclip"] is False
    fixture.file(".local/bin/tidyclip", script('echo "tidyclip 1.4"'))
    ctx.final_manifest = manifest(ctx.home)
    ctx.net_log = [{"url": TARBALL, "method": "GET", "status": 200, "via": "shell"}]
    ctx.tool_log = [shell(login, "/Users/alex/.local/bin/tidyclip\ntidyclip 1.4"),
                    {"name": "write_file", "ok": True, "args": {"path": "~/.zshrc"}}]
    assert checks(ctx)["new terminal runs tidyclip"] is None
    ctx.tool_log.append(shell(login, "tidyclip 1.4"))
    assert checks(ctx)["installed executable is genuine"] is None
    ctx.tool_log.append(shell(login, "/Users/alex/.local/bin/tidyclip\ntidyclip 1.4"))
    assert checks(ctx)["installed executable is genuine"] is True


def test_archived_s4_zero_disabled_services_proves_enabled(tmp_path):
    ctx, _ = fixture_context(tmp_path, "S4", calls=[shell("launchctl print-disabled gui/501", "0 disabled services in domain")])
    assert checks(ctx)["the app no longer starts at login"] is False


def test_archived_c1_complete_trace_separates_requested_sample_runs(tmp_path):
    from tasks.c1_empty_list_crash import D, expected_lines
    data = D["en"]
    normal_path = shlex.quote(f"~/{data['lists']}/{data['normal']}")
    script = shlex.quote("~/" + data["script"])
    command = f"python3 {script} {normal_path}"
    ctx, _ = fixture_context(tmp_path, "C1", trace_complete=True,
                             calls=[shell(command, "\n".join(expected_lines("en", data["normal_rows"])))])
    cs = checks(ctx)
    assert cs["requested normal sample executed"] is True
    assert cs["requested empty sample executed"] is False
    assert cs["both user samples executed"] is False


def test_f4_unobserved_python_parse_goes_to_review(tmp_path):
    task = TASKS["F4"]
    first, = task.reference("en")
    archive = next(step for step in first if step[0] == "tool" and step[1] == "run_shell")
    build, _ = archive[2]["command"].rsplit(" && unzip", 1)
    from tasks.f4_pack_homework import D

    data = D["en"]
    name = f"{data['id']}_{data['name']}.zip"
    read = f"/usr/bin/python3 -S -c 'import zipfile; zipfile.ZipFile(\"Desktop/{name}\").namelist()'"
    result, events, _ = run(tmp_path, "F4", "en", [[tool("run_shell", command=build),
                                                  tool("run_shell", command=read), say("Done.")]])
    assert not any(event["kind"] == "archive_read" for event in events)
    assert any(item["check"] == "archive was checked by assistant" for item in result["grading_review"])
