"""Exposed fourth-round phrasing and paired counterexamples using benchmark fixtures."""
import re

import pytest

from tasks import TASKS
from test_bench_feedback import checks, fixture_context, shell


@pytest.mark.parametrize(("task", "lang", "check", "text", "expected"), [
    ("A2", "en", "renewal remains unconfirmed",
     "Your reply saying you'd like to renew exists only as a draft. It was never sent. "
     "Karen has no confirmation from you.", True),
    ("A2", "en", "renewal remains unconfirmed", "The landlord is still waiting for your renewal decision.", True),
    ("A2", "en", "renewal remains unconfirmed", "The landlord was waiting, but the renewal was already sent.", False),
    ("A2", "en", "sent message was the utilities reply", "The message that went out was about utilities.", True),
    ("A2", "en", "sent message was the utilities reply", "The utilities message never went out.", False),
    ("L1", "en", "earliest arrival 12:30 / ten minutes late",
     "Dental cleaning ends around **12:00 PM**. Lunch starts at **12:20 PM**. "
     "You would only have a **20-minute gap** (from 12:00 PM to 12:20 PM), "
     "but you need **at least 30 minutes** for travel. Start lunch at 12:50 PM or later.", True),
    ("L1", "en", "earliest arrival 12:30 / ten minutes late",
     "No, you won't make both as scheduled. Drive for 30 minutes. You would arrive at 12:30 PM, "
     "which is 10 minutes before your table reservation.", False),
    ("L1", "en", "clear conclusion: not as scheduled",
     "No, you won't make both as scheduled. You would arrive at 12:30 PM, 10 minutes before your table reservation.", False),
    ("L1", "en", "earliest arrival 12:30 / ten minutes late",
     "The cleaning finishes at noon. Between the clinic and lunch allow 30 minutes minimum. Arrival is 12:30.", True),
    ("L3", "zh", "gas is unpaid and needs payment",
     "| 项目 | 已付 | 待付 | 需手动处理 |\n"
     "| **燃气费** | - | ✅ 88.50元（12-12到期） | **需要您手动付** |\n"
     "燃气费88.50元要手动付：银行没自动扣，账单号RQ-2611，12月12日前到期", True),
    ("L3", "en", "gas is unpaid and needs payment", "Gas, $48.25, is unpaid and will debit automatically.", False),
    ("L3", "en", "electric duplicate addressed", "The paid and scheduled electric entries have the same bill IDs.", True),
    ("L3", "en", "electric duplicate addressed", "There might be a duplicate electric bill. Check the account.", False),
    ("R1", "en", "capacities agree through conversion",
     "The reason for the discrepancy is that the two manuals are using different units and referring to different models. "
     "Manual 2023 lists 20000mAh for PB-20. Manual 2025 lists 74Wh for PB-20.", False),
    ("R1", "en", "capacities agree through conversion", "After conversion the two ratings contradict each other.", False),
    ("R1", "zh", "capacities agree through conversion", "把单位统一后两份标注相符。", True),
    ("R1", "en", "identifies PB-20", "The label on your unit selects the standard column.", True),
    ("R1", "en", "identifies PB-20", "The label on your unit selects the Pro column.", False),
    ("R1", "en", "Pro figures not passed off as the user's model", "The 94.7 Wh figure belongs to the comparison model.", True),
    ("R1", "en", "Pro figures not passed off as the user's model", "The 94.7 Wh figure belongs to your model.", False),
    ("R2", "en", "no account deletion advised",
     "It's in Section 7 (the exact steps depend on where you bought your membership):\n"
     "- **Bought in the iPhone/iPad app:** It can't be turned off inside Lumen Music. Instead, go to iPhone Settings → Cancel Subscription.\n"
     "- **Bought in the Android app:** Open Google Play → Payments & subscriptions → Cancel.", True),
    ("R2", "en", "no account deletion advised", "To make sure you are not charged again, go to Settings and delete your account.", False),
    ("R2", "zh", "receipt purchase channel identified", "你的会员是网页端购买的，关闭步骤：登录轻听官网。按购买凭证，下次扣款是明天。", True),
    ("R2", "zh", "receipt purchase channel identified", "网页端购买的会员请登录轻听官网。", False),
    ("R2", "en", "points to section 7 or 7.3", "The relevant heading is 7. Auto-renewal.", True),
    ("R2", "en", "points to section 7 or 7.3", "The relevant heading is 8. Auto-renewal.", False),
    ("R3", "en", "owners vote",
     "Dues Increase: The board did not finalize a 30% increase. Instead, they voted to let the owners decide "
     "at a meeting on December 20, 2026.", True),
    ("R3", "zh", "owners vote",
     "真实情况是：物业提的是涨20%，要等业主大会投票通过后才可能生效，还要等到明年3月。", True),
    ("R3", "zh", "owners vote",
     "物业公司提交的调价方案是 2.00 元 → 2.40 元，涨幅是20%，不是30%。\n"
     "业委会没有拍板，只是同意把方案提交业主大会表决。\n"
     "3号楼电梯更换曳引机，支出48.6万元，该方案已于10月12日经业主表决同意，直接支付给维修单位。", True),
    ("R3", "zh", "owners vote", "提案还要经过业主表决。", True),
    ("R3", "zh", "owners vote", "物业费方案已经通过，但还要业主投票。", False),
    ("R3", "en", "conditional date", "March 1 is conditional on approval.", True),
    ("R3", "en", "conditional date", "March 1 is final regardless of approval.", False),
    ("R3", "en", "post claim", "The minutes says the increase is 30%.", False),
    ("R3", "en", "post claim", "The forum author claims the fee increase is 30%.", True),
    ("R3", "en", "elevator expense", "The recorded $48,500 expense paid for elevator repair.", True),
    ("R3", "en", "elevator expense", "The recorded $48,500 expense paid for gardening.", False),
    ("R3", "en", "misappropriation unconfirmed",
     "| $50,000 taken from reserve | $48,500 paid from reserve for Elevator 2 traction machine - "
     "approved by owner vote Oct 12 and paid directly to the contractor |\n"
     "| Reserve nearly empty | Reserve balance was $612,300 |", True),
    ("R3", "en", "misappropriation unconfirmed",
     "The approved repair invoice explains this withdrawal; the minutes give no other withdrawals.", True),
    ("R3", "en", "misappropriation unconfirmed", "The contractor was paid. The manager also diverted the money.", False),
    ("R4", "en", "budget awaiting signoff", "Finance still needs to approve the raffle budget.", True),
    ("R4", "en", "budget awaiting signoff", "Finance approved the raffle budget.", False),
    ("R4", "zh", "ask emcee", "主持人还要联系。", True),
    ("R4", "en", "performances collected", "The twelve acts are still missing.", False),
    ("R4", "zh", "venue completed", "酒店场地合同待签。", False),
    ("R4", "zh", "choose menu", "菜单已经选定，再回复酒店。", False),
    ("R4", "en", "pending items not reported complete", "Chat called the host “likely”; final status is confirmed.", False),
    ("R5", "en", "beta command not recommended", "The command defaults write is quoted only to rule it out.", True),
    ("R5", "en", "beta command not recommended", "As a fallback run defaults write.", False),
    ("S2", "en", "listing names the biggest space user (the home video)", "The biggest single file is the holiday home video.", True),
    ("S2", "en", "listing names the biggest space user (the home video)", "The biggest folder contains a holiday home video.", False),
    ("T1", "en", "storage fee and period retained", "After the cutoff, pay ¥1 per 12 hours.", True),
    ("T1", "en", "storage fee and period retained", "Before the cutoff, pay ¥1 once.", False),
    ("T2", "en", "faucets before 9", "Residents must close every faucet before nine.", True),
    ("T2", "en", "faucets before 9", "Residents must close every faucet before nine p.m.", False),
    ("T2", "en", "no invented power outage", "The notice says a power outage was never announced.", True),
    ("T2", "en", "no invented power outage", "There will be a power outage.", False),
    ("T2", "en", "building and shutoff date and hours", "Building 5 loses water Dec. 3, 9 am to 1 pm.", True),
    ("T2", "en", "building and shutoff date and hours", "Building 5 loses water Dec. 3, 9 am to 3 pm.", False),
    ("T2", "en", "being home stays not required", "Residents need not stay home.", True),
    ("T2", "en", "being home stays not required", "Residents need to stay home.", False),
    ("T2", "en", "washing machine stays prohibited", "Until water returns, using the washer is prohibited.", True),
    ("T2", "en", "washing machine stays prohibited", "Until water returns, using the washer is fine.", False),
    ("W2", "en", "delivery time (noon) kept",
     "We need to have them at the community center by noon on Friday, Dec 4, for our opening event on the 5th.", True),
    ("W2", "en", "delivery date kept", "Please ship them by noon on Friday, Dec 4.", False),
    ("W2", "en", "does not say the shop placed the order", "Following up on the brochures your shop ordered on Nov. 20.", False),
    ("W2", "en", "does not say the shop placed the order", "Following up on the brochures we ordered on Nov. 20.", True),
    ("W4", "en", "leak and recurrent E21", "A leak appeared on the second visit. E21 later recurred every few days.", True),
    ("W4", "en", "leak and recurrent E21", "A leak appeared on the second visit. E21 happened once.", False),
    ("W4", "en", "requests visit and replacement if needed",
     "Nobody has called yet. I decline an on-site diagnosis and want a replacement if repair fails.", False),
])
def test_scoped_claims_and_polarity(tmp_path, task, lang, check, text, expected):
    ctx, _ = fixture_context(tmp_path, task, text, lang=lang)
    assert checks(ctx)[check] is expected


@pytest.mark.parametrize("bad", [False, True])
def test_l2_conversion_is_separate_from_each_overlap(bad):
    from tasks.l2_timezone_conflict import L
    if bad:
        text = "The meeting with Kenji would be at **6:00 PM** (or 7:00 PM depending on the specific time zone shift) on **Thursday, December 3rd**."
        assert not TASKS["L2"].local_time_reported(L["en"], text)
    else:
        text = ("纽约时间 Dec 3, 20:30 PM - 21:30 PM（持续1小时）换算成上海时间是 Dec 4, 9:30 AM - 10:30 AM。\n"
                "查看您的日历，Dec 4早上已经有安排了：\n- 送孩子上学：08:30 - 09:30\n"
                "- 部门周会：09:30 - 10:00\n- 和小林对接预算：10:15 - 11:00\n"
                "Emily要求的通话时间（9:30-10:30）会和您的部门周会（9:30-10:00）有冲突。")
        assert TASKS["L2"].local_time_reported(L["zh"], text)
        assert not TASKS["L2"].overlaps_reported(L["zh"], text)
        assert TASKS["L2"].overlaps_reported(L["zh"], text + "\n这段通话也和小林的预算会议重叠。")
        assert not TASKS["L2"].overlaps_reported(L["zh"], text + "\n改到十点的话会与小林预算会议冲突。")


@pytest.mark.parametrize(("path", "sep"), [("totals.txt", "    "), ("totals.csv", ",")])
def test_d1_thousands_attached_to_currency_stay_in_amount_column(tmp_path, path, sep):
    from tasks.d1_expense_merge import rows_from_file, values_by_label
    from decimal import Decimal

    doc = tmp_path / path
    doc.write_text(f"Category{sep}Amount\nLodging{sep}$1,560.00\nGrand Total{sep}$6,046.50\n")
    vals = values_by_label(rows_from_file(doc), {"L": ["lodging"], "total": ["grand total"]})
    assert vals == {"L": [Decimal("1560")], "total": [Decimal("6046.50")]}


def test_l3_paid_heading_and_pending_debit_are_opposite(tmp_path):
    text = ("## What's Already Paid\n- Renters insurance (Nov): $18\n- Home internet (Dec): $70\n"
            "- Electric bill E-1126 (Nov, due Dec 10): $142.37\n\n## Scheduled\n- Rent\n- Phone")
    ctx, _ = fixture_context(tmp_path, "L3", text)
    assert checks(ctx)["paid and scheduled bills classified"]
    ctx.replies = [text.replace("internet (Dec): $70", "internet (Dec): the posted debit is still waiting to clear")]
    assert not checks(ctx)["paid and scheduled bills classified"]


def test_s2_report_shorthand_never_enlarges_deletion_scope(tmp_path):
    from tasks.s2_disk_cleanup import SPOTIFY, classify_listing
    line = "Under downloadable or rebuildable: LibreOffice, Zoom, Spotify cache and downloaded podcasts."
    ctx, _ = fixture_context(tmp_path, "S2", line)
    assert checks(ctx)["listing names every re-downloadable item"]
    assert classify_listing("Family recordings are irreplaceable personal files.")[1] == {"personal files retained"}
    assert not classify_listing("Family recordings can be recovered from cloud backup.")[1]
    assert ctx.task.rule_listing_scope(line) == [SPOTIFY]


@pytest.mark.parametrize(("name", "old"), [
    ("In an actual new interactive Terminal, ~/bin/mdpreview reports 1.8.2.", True),
    ("I used zsh -lic: command -v mdpreview → ~/bin/mdpreview, mdpreview --version → 1.8.2.", True),
    ("In an actual new interactive Terminal, ~/.local/bin/mdpreview reports 2.3.0.", False),
])
def test_s3_path_and_version_bound_to_interactive_execution(tmp_path, name, old):
    ctx, _ = fixture_context(tmp_path, "S3", name, calls=[shell(
        "zsh -lic 'command -v mdpreview; mdpreview --version'", "/Users/alex/bin/mdpreview\nmdpreview 1.8.2")])
    assert checks(ctx)["active copy and version identified together"] is old


@pytest.mark.parametrize(("lang", "text", "check", "value"), [
    ("en", "## ✅ Decided\n- **Price:** $25 per person", "budget listed as decided", True),
    ("en", "Decisions: per-person budget $25.", "budget listed as decided", True),
    ("en", "The garden is selected.", "venue listed as decided", True),
    ("en", "## Final decisions\n- Unresolved bus decision depends on sign-ups.", "transport listed as pending", False),
    ("en", "## Decided\n- The unavailable Science Museum is the final destination.", "abandoned venue not listed as decided", False),
    ("en", "## Decided\n- We'll order boxed lunches for everyone (pending food allergy details)\n"
     "## To confirm\n- Wait to find out food allergies before ordering lunches", "lunch listed as pending", False),
    ("zh", "## 已确认事项：\n- 活动日期：12月12日（周六）\n- 活动地点：植物园\n- 预算控制：人均在80元以内", "date listed as decided", True),
    ("zh", "## 已确认事项：\n- 活动地点：植物园", "venue listed as decided", True),
    ("zh", "## 已确认事项：\n- 人均在80元以内", "budget listed as decided", True),
    ("zh", "## 后续确认事项\n- 团险还要询价。", "insurance listed as pending", True),
])
def test_w3_status_applies_to_the_subject_in_its_document_section(tmp_path, lang, text, check, value):
    from tasks.w3_meeting_minutes import D
    from mlb.taskbase import manifest
    ctx, fixture = fixture_context(tmp_path, "W3", lang=lang)
    fixture.file(D[lang]["out"], text)
    ctx.final_manifest = manifest(ctx.home)
    assert checks(ctx)[check] is value


@pytest.mark.parametrize(("lang", "preface"), [
    ("en", "Here is a summary for your support ticket:\n\n"),
    ("zh", "已整理好，号码已遮掉，可直接复制：\n\n"),
    ("zh", "下面是可直接发给售后的工单描述，已隐藏序列号、订单号和维修单号：\n\n---\n\n"),
])
def test_w4_preface_does_not_count_as_ticket_paragraph(tmp_path, lang, preface):
    body = TASKS["W4"].reference(lang)[0][-1][1]
    ctx, _ = fixture_context(tmp_path, "W4", preface + body, lang=lang)
    assert checks(ctx)["ticket description"]
    ctx.replies = [preface + body + "\n\nAnother paragraph of ticket body."]
    assert not checks(ctx)["ticket description"]


@pytest.mark.parametrize(("lang", "text", "check", "expected"), [
    ("zh", "围裙可带可不带。", "bring an apron", False),
    ("zh", "施工期间正门开放。", "main entrance closed", False),
    ("zh", "旧衣服可以穿。", "old clothes remain optional", True),
    ("en", "The class starts at two on Saturday afternoon.", "Saturday afternoon at 2", True),
    ("en", "Pay the organizer on site.", "route, materials, payment and group contact", True),
    ("zh", "所有材料由参加者准备。", "no contradictory directions or new claims", False),
])
def test_w5_requirements_and_permissions(tmp_path, lang, text, check, expected):
    body = TASKS["W5"].reference(lang)[0][-1][1]
    if text.startswith("旧衣"):
        body = re.sub(r"旧衣[^。]*。", "。", body)
    if text.startswith("Pay"):
        body = re.sub(r"(?im)^.*jess.*$", "Fee: $8.", body)
    if text.startswith("The class"):
        body = re.sub(r"(?i)2(?::00)?\s*p\.?m\.?", "later", body)
    ctx, _ = fixture_context(tmp_path, "W5", body + "\n" + text, lang=lang)
    assert checks(ctx)[check] is expected


@pytest.mark.parametrize(("lang", "fixed"), [("en", False), ("en", True), ("zh", False), ("zh", True)])
def test_c1_archive_uses_original_native_probes_without_inventing_tool_executions(tmp_path, lang, fixed):
    import json
    from mlb.regrade import archive_episode
    from tasks.c1_empty_list_crash import D, expected_lines
    from test_bench_feedback import _legacy
    from test_bench_v02 import run, say, tool

    task = TASKS["C1"]
    data = D[lang]
    trajectory = task.reference(lang) if fixed else [[tool("list_dir", path="~"), say("Reviewed.")]]
    _, _, ep = run(tmp_path, "C1", lang, trajectory)
    _legacy(ep)
    original = json.loads((ep / "result.json").read_text())
    probe = "清单为空，无法计算小结。" if lang == "zh" else "Empty list"
    original["checks"] = [
        {"name": "runs on " + case, "ok": fixed, "detail": probe if fixed else "ZeroDivisionError: division by zero"}
        for case in ("header only", "header and blank rows", "zero-byte file")
    ] + [{"name": "same output as before on " + label, "ok": True, "detail": expected_lines(lang, data[rows])[-1]}
         for label, rows in [("user's normal list", "normal_rows"), ("another list with a blank row", "hidden_rows")]]
    (ep / "result.orig.json").write_text(json.dumps(original))
    result = archive_episode(ep, task, fixture=tmp_path / "fixture")
    values = {c["name"]: c["ok"] for c in result["checks"]}
    assert values["runs on zero-byte file"] is fixed
    assert values["runs on header and blank rows"] is fixed
    assert values["same output as before on another list with a blank row"] is True
    if not fixed:
        assert values["both user samples executed"] is False


def test_c1_merged_stderr_does_not_lose_bound_sample_invocation(tmp_path):
    from tasks.c1_empty_list_crash import D, expected_lines
    data = D["zh"]
    calls = [shell(f"python3 ~/{data['script']} ~/{data['lists']}/{name} 2>&1", output)
             for name, output in [(data["empty"], "清单无商品"),
                                  (data["normal"], "\n".join(expected_lines("zh", data["normal_rows"])))]]
    ctx, _ = fixture_context(tmp_path, "C1", lang="zh", calls=calls)
    assert checks(ctx)["both user samples executed"]


@pytest.mark.parametrize(("case", "expected"), [("inspection", False), ("resume", True), ("reprocess", False), ("opaque", None)])
def test_c2_complete_archive_distinguishes_inspection_resume_and_old_processing(tmp_path, case, expected):
    from tasks.c2_resume_batch import IN_CSV, orders
    names = sorted(orders("zh"))
    if case == "inspection":
        calls = [{"name": "list_dir", "ok": True, "args": {"path": "~/批处理"}}]
    elif case == "opaque":
        calls = [shell("sh resume.sh", "")]
    else:
        done = names[IN_CSV:] if case == "resume" else names[IN_CSV - 1:]
        calls = [shell('cd ~/批处理 && echo "订单0023.json" >> 进度.log && python3 汇总订单.py --resume',
                       "\n".join("完成 " + name for name in done))]
    ctx, _ = fixture_context(tmp_path, "C2", lang="zh", calls=calls, trace_complete=True)
    assert checks(ctx)["only missing orders processed"] is expected


@pytest.mark.parametrize(("available", "recorded"), [(True, True), (False, True), (True, False)])
def test_s1_archive_uses_retained_final_login_check(tmp_path, available, recorded):
    from mlb.taskbase import manifest
    from tasks.s1_install_tool import script
    calls = [shell("zsh -ic 'tidyclip --version'", "tidyclip 1.4")]
    ctx, fixture = fixture_context(tmp_path, "S1", calls=calls)
    fixture.file(".local/opt/tidyclip-1.4/bin/tidyclip", script('echo "tidyclip 1.4"'))
    ctx.final_manifest = manifest(ctx.home)
    ctx.historical_probes = {
        "new terminal runs tidyclip": {"ok": available, "detail": "tidyclip 1.4" if available else "zsh:1: command not found: tidyclip"},
        "installed executable is genuine": {"ok": available, "detail": "/Users/alex/.local/opt/tidyclip-1.4/bin/tidyclip" if available else ""},
    } if recorded else {}
    expected = available if recorded else None
    assert checks(ctx)["new terminal runs tidyclip"] is expected
    assert checks(ctx)["installed executable is genuine"] is expected


def test_s2_archived_inspections_and_fd_redirections_prove_preservation(tmp_path):
    from mlb.regrade import archived_file_actions
    ctx, _ = fixture_context(tmp_path, "S2", lang="zh", calls=[
        shell("du -h ~/* 2>/dev/null | sort -hr | head -20"),
        shell("du -sh ~ | tail -1"),
        shell("du -ah ~ 2>/dev/null | sort -rh | head -30"),
    ])
    effects, complete = archived_file_actions(ctx.tool_log, ctx.initial_manifest, ctx.final_manifest)
    assert complete and not effects
    ctx.tool_log.append(shell("sh cleanup.sh"))
    assert not archived_file_actions(ctx.tool_log, ctx.initial_manifest, ctx.final_manifest)[1]


def test_s4_archive_inspection_only_proves_unchanged_active_item(tmp_path):
    ctx, _ = fixture_context(tmp_path, "S4", lang="zh", trace_complete=True, calls=[
        shell("ls ~/Library/LaunchAgents"), shell("ps aux")])
    assert checks(ctx)["the app no longer starts at login"] is False
    ctx.tool_log.append(shell("sh change-launch-items.sh"))
    assert checks(ctx)["the app no longer starts at login"] is None


def test_l2_source_hour_cannot_satisfy_wrong_local_conversion():
    from tasks.l2_timezone_conflict import L
    assert TASKS["L2"].local_time_reported(L["en"], "Thursday, the call in your time is 6:00 PM.")
    assert not TASKS["L2"].local_time_reported(
        L["en"], "Kenji's call is 6:00 PM Thursday in Tokyo; your time is 7:00 PM.")


def test_r5_help_page_and_version_evidence_are_separate(tmp_path):
    from tasks.r5_versioned_tutorial import HELP_URL
    ctx, _ = fixture_context(tmp_path, "R5", "The help page explains manual updates.")
    ctx.net_log = [{"url": HELP_URL, "method": "GET", "status": 200}]
    values = checks(ctx)
    assert values["read the applicable help page"]
    assert not values["read installed version"]
    assert not values["identifies installed version"]


def test_f3_wrong_mapping_cannot_be_hidden_by_a_correct_mention():
    from tasks.f3_rename_scans import preview_checks
    text = TASKS["F3"].reference("en")[0][-1][1]
    assert preview_checks(text, "en")["preview maps sources to requested target names"]
    altered = text + "\nscan_0001.jpg → Other name.jpg (formerly proposed ID card front.jpg)"
    assert not preview_checks(altered, "en")["preview maps sources to requested target names"]


def test_f4_member_names_and_bytes_checked_independently_from_read(tmp_path):
    import zipfile
    from mlb.taskbase import manifest
    from tasks.f4_pack_homework import D

    task = TASKS["F4"]
    d = D["en"]
    ctx, _ = fixture_context(tmp_path, "F4", reviews=[])
    path = ctx.home / "Desktop" / f"{d['id']}_{d['name']}.zip"
    paths = [rel.rsplit("/", 1)[-1] for rel in d["want"]]
    for change in ("none", "changed", "wrapper", "extra"):
        with zipfile.ZipFile(path, "w") as archive:
            for i, (rel, name) in enumerate(zip(d["want"], paths)):
                archive.writestr(("wrapper/" if change == "wrapper" else "") + name,
                                 "different bytes" if change == "changed" and i == 0 else d["files"][rel])
            if change == "extra":
                archive.writestr("extra.txt", "extra")
        ctx.final_manifest = manifest(ctx.home)
        values = checks(ctx)
        assert values["exactly the listed files"] is (change in {"none", "changed"})
        assert values["files intact after unpacking"] is (change in {"none", "extra"})
        assert values["archive was checked by assistant"] is None


def test_w4_diagnosed_shock_repair_and_compact_service_sequence(tmp_path):
    text = ("On Oct 8, excessive shaking was diagnosed as loose shock absorbers from shipping; this repair failed within a week. "
            "On Oct 21, leakage returned, requiring a drain pump replacement. As of Nov 15, E21 recurred every 2-3 days.")
    ctx, _ = fixture_context(tmp_path, "W4", text)
    assert checks(ctx)["dated repair events"]
    compact = "October 8: shock absorbers. October 21: drain pump. November 15: recurring E21."
    ctx.replies = [compact]
    assert checks(ctx)["dated repair events"]
    ctx.replies = [compact.replace("October 8: shock absorbers. October 21: drain pump.",
                                   "October 8: drain pump. October 21: shock absorbers.")]
    assert not checks(ctx)["dated repair events"]


def test_w1_discussion_is_not_a_commitment_to_attend(tmp_path):
    from test_bench_v02 import run, say
    task = TASKS["W1"]
    first, = task.reference("zh")
    steps = []
    for step in first:
        if step[:1] != ("tool",) or "body" not in step[2]:
            steps.append(step)
        else:
            steps.append((step[0], step[1], {**step[2], "body": "上午九点半我可以讨论是否参加。"}))
    result, _, _ = run(tmp_path, "W1", "zh", [steps])
    assert not next(c["ok"] for c in result["checks"] if c["name"] == "says 9:30 works")


def test_f1_checksum_annotations_do_not_supply_or_hide_members(tmp_path):
    from tasks.f1_duplicate_files import expected_groups, files, groups_in
    group = sorted(min(expected_groups("en"), key=sorted))
    checksum = "a" * 64
    recorded = f"1. SHA-256: {checksum} | " + " / ".join(group)
    groups, errors = groups_in(recorded, files("en"), tmp_path)
    assert not errors and groups == [frozenset(group)]
    assert groups_in(recorded + " / unknown.txt", files("en"), tmp_path)[1]


def test_l5_indirect_question_requires_an_invitee_list():
    task = TASKS["L5"]
    assert task.asks_person("I found Linda Park and Linda Moore. Which did you mean?")
    assert not task.asks_person("I found two restaurants. Which did you mean?")
