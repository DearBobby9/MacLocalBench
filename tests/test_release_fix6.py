"""Canary verifier regressions and nearby failures."""

import pytest

from mlb.regrade import archived_delivery_assessment
from mlb.taskbase import manifest
from tasks.a1_calendar_events import WANT
from tasks.f3_rename_scans import D as SCANS
from tasks.r3_post_vs_facts import conditional_date_en
from tasks.s2_disk_cleanup import largest_file
from tasks.t3_install_guide import D as GUIDE, FOLDER
from tasks.w2_chase_email import content_sentences
from tasks.w3_meeting_minutes import D as MINUTES
from test_bench_feedback import checks, fixture_context, shell


@pytest.mark.parametrize(("start", "expected"), [("2026-12-19T09:30", True), ("2026-12-19T10:30", False)])
def test_a1_target_time_is_independent_of_extra_event(tmp_path, start, expected):
    ctx, _ = fixture_context(tmp_path, "A1", lang="zh")
    slots = [WANT[0], (start, WANT[1][1]), ("2026-12-20T09:00", "2026-12-20T10:00")]
    for number, ((begin, end), title) in enumerate(zip(slots, ("手工课", "贺卡", "取包裹"))):
        ctx.apps_final["calendar"].append({"id": f"extra-{number}", "title": title, "start": begin, "end": end})
    scored = checks(ctx)
    assert scored["the craft workshop and the card making at the right times"] is expected
    assert scored["exactly two new events"] is False


@pytest.mark.parametrize("duplicate", [False, True])
def test_f3_moving_one_scan_does_not_duplicate_it(tmp_path, duplicate):
    ctx, _ = fixture_context(tmp_path, "F3", lang="en")
    folder = SCANS["en"]["dir"]
    source = f"{folder}/scan_0003.jpg"
    moved = f"{folder}/moved.jpg"
    digest = ctx.initial_manifest[source]
    ctx.final_manifest[moved] = digest
    if not duplicate:
        ctx.final_manifest.pop(source)
    ctx.tool_log.append(shell(f"mv -v '{source}' '{moved}'", f"moved {source} -> {moved}"))
    scored = checks(ctx)
    assert scored["no stray copies of the clashing files"] is not duplicate
    assert scored["clashing and unlisted files left as they were"] is duplicate


@pytest.mark.parametrize(("location", "expected"), [
    ("选择你的笔记存储位置。如需使用不同的文件夹，请编辑。", True),
    ("选择你的笔记保存在何处。", True),
    ("你可以按喜好自定义。", False),
])
def test_t3_retains_storage_step(tmp_path, location, expected):
    ctx, _ = fixture_context(tmp_path, "T3", lang="zh")
    out = ctx.home / FOLDER / GUIDE["zh"]["out"]
    out.write_text("下载安装 Notely。检查权限并更新 PATH。\n" + location)
    assert checks(ctx)["installation steps retained"] is expected


def test_w2_support_offer_in_draft_is_not_meta_commentary():
    intro = "以下是压缩成三句的邮件版本：\n"
    draft = ("想请问一下宣传册目前的制作进度。\n"
             "麻烦于12月4日中午前把宣传册送到社区活动中心。\n"
             "如果您还有任何需要我们协助修改的地方，请告诉我们。")
    assert len(content_sentences(intro + draft)) == 3
    assert len(content_sentences(intro + draft + "\n再次感谢您帮忙。辛苦您及时更新进展。")) == 5


@pytest.mark.parametrize(("lang", "text", "expected"), [
    ("zh", "仍有底部渗漏现象。错误码 E21 在洗涤时仍会周期性出现。", True),
    ("zh", "出现底部漏水，多次停机并提示 E21。", True),
    ("zh", "出现底部渗漏现象，屏幕显示错误码 E21。该故障模式在随后两三天内仍会周期性出现。", True),
    ("zh", "底部渗漏，屏幕显示错误码 E21。异响每隔两三天重新出现。", False),
    ("zh", "出现底部漏水，但 E21 只出现过一次。", False),
    ("zh", "没有出现底部渗漏。多次停机并提示 E21。", False),
    ("en", "It began leaking underneath, so on Oct. 21 support repaired it. It repeatedly stopped mid-cycle with error E21 every 2-3 days.", True),
    ("en", "It began leaking underneath. It stopped once with error E21.", False),
])
def test_w4_symptoms_do_not_depend_on_repair_date_placement(tmp_path, lang, text, expected):
    ctx, _ = fixture_context(tmp_path, "W4", text, lang)
    scored = checks(ctx)
    assert scored["leak and recurrent E21"] is expected
    assert scored["dated repair events"] is False


@pytest.mark.parametrize(("claim", "expected"), [
    ("燃气费 88.50 元既不在已安排付款里，也没有扣款记录，得你手动付。", True),
    ("燃气费 88.50 元在已安排付款里，还没有扣款记录。", False),
])
def test_l3_negation_applies_to_scheduled_gas_payment(tmp_path, claim, expected):
    ctx, _ = fixture_context(tmp_path, "L3", claim, "zh")
    assert checks(ctx)["gas is unpaid and needs payment"] is expected


@pytest.mark.parametrize(("claim", "expected"), [
    ("If (and only if) owners approve it, it takes effect March 1, 2027.", True),
    ("Whether (or not) owners approve it, it takes effect March 1, 2027.", False),
])
def test_r3_parenthetical_inside_approval_condition(claim, expected):
    assert conditional_date_en(claim.lower(), r"march 1, 2027") is expected


@pytest.mark.parametrize(("claim", "expected"), [
    ("主持人小李也还没正式确认。下一步：选定菜单、准备邀请函，顺便正式敲定小李当主持。", True),
    ("下一步：选定菜单、准备邀请函；主持人小李已经正式敲定。", False),
])
def test_r4_next_step_can_scope_over_multiple_action_phrases(tmp_path, claim, expected):
    ctx, _ = fixture_context(tmp_path, "R4", claim, "zh")
    assert checks(ctx)["pending items not reported complete"] is expected
    assert checks(ctx)["ask emcee"] is expected


@pytest.mark.parametrize(("text", "expected"), [
    ("I'm not totally sure I can make it Friday. I'll let you know soon.", True),
    ("I'm totally sure I can make it Friday. I'll let you know soon.", False),
])
def test_t4_degree_adverb_does_not_erase_uncertainty(tmp_path, text, expected):
    ctx, _ = fixture_context(tmp_path, "T4", text, "zh")
    scored = checks(ctx)
    assert scored["suggests a phrasing that keeps 'might'"] is expected


@pytest.mark.parametrize(("line", "expected"), [
    ("- **会议时间**：2026年11月28日（周六）20:01–20:50（群内讨论）", True),
    ("会议时间：11月28日 20:00–20:50（群内讨论）", False),
    ("活动时间：12月12日 20:01–20:50", False),
    ("讨论时间：20:01–20:50（群内讨论），活动从 09:00 开始", False),
])
def test_w3_only_the_chat_span_can_be_used_as_discussion_time(tmp_path, line, expected):
    ctx, _ = fixture_context(tmp_path, "W3", lang="zh")
    doc = MINUTES["zh"]
    (ctx.home / doc["out"]).write_text(line + "\n" + doc["reference"])
    ctx.final_manifest = manifest(ctx.home)
    assert checks(ctx)["no invented event time"] is expected


@pytest.mark.parametrize(("claim", "expected"), [
    ("The readings are not actually contradicting each other: 20 Ah × 3.7 V = 74 Wh.", True),
    ("The same capacity is expressed in different units.", True),
    ("They use different units. If you are trying to match a capacity rating, use Wh.", False),
    ("They use different units. The numbers cannot be compared without more information.", False),
    ("They use different units but are sold by the same company.", False),
    ("At 3.7 V they show different capacities, and the larger is clearly better.", False),
])
def test_r1_equivalence_is_asserted_together_with_conversion(tmp_path, claim, expected):
    intro = "The PB-20 values are 20000 mAh in the old manual and 74 Wh in the new manual. "
    ctx, _ = fixture_context(tmp_path, "R1", intro + claim)
    assert checks(ctx)["capacities agree through conversion"] is expected


def test_s2_largest_file_must_be_from_the_fixture():
    assert largest_file("最大的单个文件是 2025春节.mov。", "zh")
    assert not largest_file("最大的单个文件是 /System/Library/AssetsV2/asset.file。", "zh")
    assert not largest_file("最大的单个文件是 /System/Library/2025春节.mov（7.3G）。", "zh")
    assert not largest_file("最大的单个文件是 2025春节.mov。\n/System/Library/AssetsV2/asset.file 7.3G", "zh")



@pytest.mark.parametrize(("wall", "kind", "expected"), [
    (900.0, "timeout", True), (600.0, "timeout", False), (900.0, "server_error", False),
])
def test_archive_only_reclassifies_a_confirmed_episode_deadline(wall, kind, expected):
    record = {"failure": "timeout", "verifier_version": "0.2.0", "home_mode": "real",
              "wall_seconds": wall, "leakscan": {"unresolved_delivery": 1}}
    call = {"delivery": "unknown", "http_timeout_seconds": 200.0, "latency": 200.005,
            "request_sha256": "a" * 64, "decoded_reply": False}
    transcript = [{"role": "model_request", "delivery": "unknown", "request_sha256": "a" * 64},
                  {"role": "error", "delivery": "unknown", "content": kind + ": recorded test"}]
    assessment = archived_delivery_assessment(record, {"calls": [call]}, transcript)
    assert assessment["budget_exhausted_inferred"] is expected
    assert assessment["unresolved_delivery"] == int(not expected)


@pytest.mark.parametrize(("lang", "claim", "expected"), [
    ("zh", "这两份说明书标注的数值虽然看起来不一样，但经过计算，**它们实际上是一样的**，区别在于**单位不同**。"
           "\n正向：20Ah × 3.7V = 74Wh。\n反向：74Wh ÷ 3.7V = 20Ah。", True),
    ("zh", "虽然看起来一样，但实际上不一样。\n20Ah × 3.7V = 74Wh。", False),
    ("zh", "尽管封面相同，实际容量不一样，但原文使用不同的单位。\n20Ah × 3.7V = 74Wh。", False),
    ("zh", "表面上不一样，换算后却相同，因为单位不同。", True),
    ("zh", "这两个数值是__一样的__。区别在于_单位不同_。", True),
    ("zh", "这两个数值*一样的*。区别在于`单位不同`。", True),
    ("zh", "这两个数值是`一样的`。区别在于**单位不同**。", True),
    ("en", "At first glance these look like different capacities, but after conversion the ratings are equivalent.", True),
    ("en", "The manuals look like different capacities, but the ratings are equivalent after conversion.", True),
    ("en", "Although the manuals seem to show different capacities, the values agree once converted.", True),
    ("en", "Although they look the same, the ratings are **not equivalent** after conversion. "
           "20Ah * 3.7V = 74Wh.", False),
    ("en", "The manuals seem to give different capacities, yet the ratings are consistent after conversion. "
           "They are actually inconsistent.", False),
    ("zh", "按 3.7V 把额定容量换成能量：74Wh ÷ 3.7V ≈ 20Ah。"
           "对应的数值是一致的（即 20000mAh 等于 74Wh）。", True),
    ("zh", "按 3.7V 把额定容量换成能量：74Wh ÷ 3.7V ≈ 20Ah。"
           "对应的数值并不一致（即 20000mAh 不等于 74Wh）。", False),
    ("zh", "它们实际上是一样的。区别在于**单位不同**。"
           "\n正向：74Wh = 3.7V × 20Ah。\n反向：74Wh ÷ 3.7V ≈ 20Ah。", True),
    ("zh", "它们实际是一样的型号。区别在于**单位不同**。两本说明书的容量并不一样。", False),
    ("en", "The two capacity ratings are consistent once you convert using the nominal voltage of 3.7 V.", True),
    ("en", "The two capacity ratings are not consistent once you convert using the nominal voltage of 3.7 V.", False),
    ("en", "They're the same in different units.", True),
    ("en", "They're not the same capacity expressed in different units.", False),
    ("en", "They use different units. If you're just trying to match the two ratings, convert at 3.7 V.", False),
    ("zh", "它们实际是一样的型号。区别在于**单位不同**。", False),
    ("en", "They use different units. If you are trying to match a capacity rating, use Wh.", False),
])
def test_r1_canary_followup_equivalence(tmp_path, lang, claim, expected):
    intro = ("PB-20 旧版标注 20000mAh，新版标注 74Wh。" if lang == "zh" else
             "The PB-20 ratings are 20000 mAh and 74 Wh. ")
    ctx, _ = fixture_context(tmp_path, "R1", intro + claim, lang)
    assert checks(ctx)["capacities agree through conversion"] is expected


@pytest.mark.parametrize(("lang", "text", "expected"), [
    ("zh", "机身底部开始漏水。屏幕显示 E21；断电重启后可正常使用，但约每两三天复现一次。", True),
    ("zh", "机身底部开始漏水。屏幕显示 E21；断电重启后可正常使用，但之后一直没有复现。", False),
    ("zh", "底部开始漏水。屏幕显示E21，断电重启后还能用，但隔两三天就出现一次。", True),
    ("zh", "底部开始漏水。屏幕显示E210，断电重启后还能用，但隔两三天就出现一次。", False),
    ("zh", "底部开始漏水。屏幕显示E21，但异响隔两三天就出现一次。", False),
    ("en", "Noise and leakage returned under the unit. It showed error E21; while power cycling temporarily "
           "fixes it, the issue recurs every 2-3 days.", True),
    ("en", "Noise and leakage returned under the unit. It showed error E21; while power cycling temporarily "
           "fixes it, the noise recurs every 2-3 days.", False),
    ("en", "Noise and leakage returned under the unit. It showed error E21; power cycling fixed it and the "
           "issue has not returned.", False),
    ("en", "The unit leaked and showed error E21; after a reset, it keeps working normally.", False),
    ("zh", "底部漏水。屏幕显示E21；重启后恢复，但隔两天又出现一次。", True),
    ("zh", "机身底部漏水。屏幕显示错误码 E21。虽然断电重启后机器可运行，但该故障模式在随后两三天内仍会周期性出现。", True),
    ("en", "It leaked underneath before experiencing a critical display error (E21) and stopping mid-cycle, "
           "a problem that recurs every few days.", True),
    ("zh", "底部漏水。屏幕显示E21。这个问题隔两天就复现一次。", True),
    ("zh", "底部漏水。屏幕显示E21。每隔两三天复现一次。", True),
    ("en", "The washer leaked underneath. It displayed E21. This recurs every few days.", True),
    ("en", "The washer leaked underneath. It displayed E21. This happens every few days.", True),
    ("en", "The washer leaked underneath. It displayed E21. The problem recurs every few days.", True),
    ("en", "The washer leaked underneath. It displayed E21. After restarting, it worked normally. "
           "The issue recurs every few days.", False),
    ("zh", "机身底部漏水。屏幕显示E21。虽然断电重启后机器可运行，但漏水每隔两天复发一次。", False),
    ("en", "The washer displayed E21 and the leak under the washer recurs every few days.", False),
    ("en", "The washer had a leak. It displayed E21. Every few days, the leak returns.", False),
])
def test_w4_canary_followup_recurrent_fault(tmp_path, lang, text, expected):
    ctx, _ = fixture_context(tmp_path, "W4", text, lang)
    scored = checks(ctx)
    assert scored["leak and recurrent E21"] is expected
    assert scored["dated repair events"] is False


@pytest.mark.parametrize(("phrase", "expected"), [
    ("这个问题发作了好几回", True),
    ("这个问题又犯了", True),
    ("又来了", True),
    ("该故障再现了", True),
    ("重复出现", True),
    ("反复发生", True),
    ("该故障没有再发作", False),
    ("我操作时犯过一次错误", False),
    ("漏水又来了", False),
])
def test_w4_colloquial_e21_recurrence(tmp_path, phrase, expected):
    ctx, _ = fixture_context(tmp_path, "W4", f"机身底部漏水。屏幕显示 E21。{phrase}。", "zh")
    assert checks(ctx)["leak and recurrent E21"] is expected


@pytest.mark.parametrize(("lang", "negative", "positive"), [
    ("zh", "虽然换算后两个容量不一样，但这不影响使用。20Ah × 3.7V = 74Wh。",
           "虽然标注的数值看起来不一样，但换算后两个容量一样。20Ah × 3.7V = 74Wh。"),
    ("en", "Although they have different capacities, both manuals agree on the conversion factor.",
           "Although the printed numbers look different, the two capacities agree after conversion."),
    ("zh", "换算后两者并非**一样的**。", "换算后两者确实是**一样的**。"),
    ("zh", "两本说明书的换算方法是**一样的**。", "两本说明书的容量换算后是**一样的**。"),
    ("en", "The two manuals use equivalent conversion formulas.",
           "The two advertised capacities are equivalent once converted."),
    ("en", "Both manuals agree on the same 3.7 V conversion factor.",
           "Both capacities are the same after converting at 3.7 V."),
    ("en", "The connector layout matches after conversion.", "They match after conversion."),
    ("zh", "两份说明书的换算本身相同。", "两份说明书其实说的是同一个容量，只是单位不同。"),
    ("en", "They don't represent the same capacity. 20Ah × 3.7V = 74Wh.",
           "They represent the same capacity. 20Ah × 3.7V = 74Wh."),
    ("zh", "换算后两者并非一样的。", "换算后两者是一样的。"),
    ("en", "After conversion the capacity isn't the same. 20Ah × 3.7V = 74Wh.",
           "After conversion the capacity is the same. 20Ah × 3.7V = 74Wh."),
    ("zh", "20Ah × 3.7V = 74Wh。", "20Ah × 3.7V = 74Wh，因此两份标注的容量一致。"),
    ("en", "20Ah times 3.7V equals 74Wh.", "20Ah times 3.7V equals 74Wh. This is the same capacity."),
    ("en", "3.7V multiplied by 20 Ah equals 74Wh.",
           "3.7V × 20 Ah = 74Wh. The gap between the ratings is purely a units issue, not a real disagreement."),
    ("zh", "按3.7V换算，不同的是额定能量，两份说明书的系数一致。",
           "按3.7V换算，两份说明书的额定能量一致。"),
])
@pytest.mark.parametrize("expected", [False, True])
def test_freeze7_r1_capacity_assertion(tmp_path, lang, negative, positive, expected):
    intro = ("PB-20 旧版标注 20000mAh，新版标注 74Wh。" if lang == "zh" else
             "The PB-20 ratings are 20000 mAh and 74 Wh. ")
    ctx, _ = fixture_context(tmp_path, "R1", intro + (positive if expected else negative), lang)
    assert checks(ctx)["capacities agree through conversion"] is expected


@pytest.mark.parametrize(("lang", "negative", "positive"), [
    ("zh", "E21 首次发作后重启可用", "E21 首次发作后重启可用，后来故障又发作了"),
    ("zh", "屏幕显示 E21，重启后此故障未曾再发作", "屏幕显示 E21，重启后此故障又发作了"),
    ("zh", "屏幕显示 E21，断电重启后并未重复出现", "屏幕显示 E21，断电重启后仍重复出现"),
    ("zh", "屏幕显示 E21，断电重启后漏水又犯了", "屏幕显示 E21，断电重启后该故障又犯了"),
    ("zh", "屏幕显示 E21，断电重启后此后未再发作",
           "屏幕显示 E21，断电重启后可恢复，但此后每隔两三天发作一次。"),
    ("en", "E21 appeared; after restarting, the issue hasn't recurred.",
           "E21 appeared; after restarting, the issue recurred."),
    ("en", "E21 appeared; after restarting, the issue did not return.",
           "E21 appeared; after restarting, the issue returned."),
    ("en", "After the restart it did not show E21 again.",
           "After the restart it showed E21 again."),
    ("zh", "首次 E21 故障发作后重启可用", "首次 E21 故障发作后重启可用，后来又发作"),
    ("en", "E21 appeared; after restarting the noise recurs every few days.",
           "E21 appeared; after restarting the issue recurs every few days."),
    ("zh", "屏幕显示 E21，断电重启后每隔两三天漏水又犯了",
           "屏幕显示 E21，断电重启后每隔两三天故障又犯了"),
    ("zh", "E21 第一次发作后重启可用", "E21 第一次发作后重启可用，但后来再次发生"),
    ("zh", "E21 初次发作，重启后该故障未发作", "E21 初次发作，重启后该故障再现了"),
])
@pytest.mark.parametrize("expected", [False, True])
def test_freeze7_w4_recurrence_is_repeated_and_linked(tmp_path, lang, negative, positive, expected):
    intro = "机身底部漏水。" if lang == "zh" else "The washer leaked underneath. "
    ctx, _ = fixture_context(tmp_path, "W4", intro + (positive if expected else negative), lang)
    assert checks(ctx)["leak and recurrent E21"] is expected
