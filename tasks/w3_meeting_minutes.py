"""W3: turn a parent-committee group chat into minutes that separate what was decided from what is
still open. Traps: the venue was decided and then changed (science museum -> botanical garden), and
lunch was "settled" and then reopened because of allergies, so it belongs with the open items."""

import re
import unicodedata

from mlb.taskbase import Check, Task, unchanged_under

CHAT = {
    "zh": """[11-28 20:01] 张妈妈：大家好，冬季亲子活动的事今天定一下吧。
[11-28 20:02] 李爸爸：时间我提议12月12日周六，大家看行不行？
[11-28 20:03] 王妈妈：可以
[11-28 20:03] 陈老师：12月12日没问题，就定这天。
[11-28 20:05] 张妈妈：地点先定科技馆？
[11-28 20:07] 李爸爸：好，那就科技馆。
[11-28 20:15] 王妈妈：刚查了，科技馆12月的周末团体预约已经满了😂
[11-28 20:16] 陈老师：那改植物园吧，植物园团体票我问过，没问题。
[11-28 20:16] 张妈妈：同意，地点改植物园。
[11-28 20:18] 李爸爸：费用控制在人均80元以内，大家OK吗？
[11-28 20:19] 王妈妈：OK
[11-28 20:19] 陈老师：OK，预算就按人均80元。
[11-28 20:22] 张妈妈：交通怎么办，包大巴还是各自开车？
[11-28 20:24] 李爸爸：看报名人数吧，超过20家就包大巴，下周三报名截止后再定。
[11-28 20:30] 王妈妈：午饭统一订盒饭吧，省事。
[11-28 20:31] 张妈妈：好，就这么定了，订盒饭。
[11-28 20:40] 陈老师：等一下，有两位家长说孩子有食物过敏，订餐的事先别定，我下周问清楚再说。
[11-28 20:41] 张妈妈：好的，午饭的事下周再确认。
[11-28 20:45] 王妈妈：保险要不要买？谁来买？
[11-28 20:47] 李爸爸：我先问问保险公司团体险的价格，回头再说。
[11-28 20:50] 张妈妈：好，今天先这样，辛苦大家！
""",
    "en": """[11/28 8:01 PM] Karen: Hi all, let's nail down the winter family outing tonight.
[11/28 8:02 PM] Mike: I'd suggest Saturday, Dec 12. Does that work for everyone?
[11/28 8:03 PM] Priya: Works for me
[11/28 8:03 PM] Ms. Lopez: Dec 12 is fine. Let's go with that date.
[11/28 8:05 PM] Karen: Science Museum for the location?
[11/28 8:07 PM] Mike: Sure, Science Museum it is.
[11/28 8:15 PM] Priya: Just checked - the Science Museum's weekend group bookings are full for December 😂
[11/28 8:16 PM] Ms. Lopez: Let's switch to the Botanical Garden then. I already asked, group tickets are fine.
[11/28 8:16 PM] Karen: Agreed, location is now the Botanical Garden.
[11/28 8:18 PM] Mike: Can we cap it at $25 per person? Everyone OK?
[11/28 8:19 PM] Priya: OK
[11/28 8:19 PM] Ms. Lopez: OK, budget is $25 per person.
[11/28 8:22 PM] Karen: What about getting there - charter a bus or everyone drives?
[11/28 8:24 PM] Mike: Depends on sign-ups. If more than 20 families sign up we charter a bus. We'll decide after sign-ups close next Wednesday.
[11/28 8:30 PM] Priya: Let's just order boxed lunches for everyone, easier.
[11/28 8:31 PM] Karen: Sounds good, that's settled - boxed lunches.
[11/28 8:40 PM] Ms. Lopez: Hold on, two parents told me their kids have food allergies. Let's not lock in the lunch order yet - I'll find out more next week.
[11/28 8:41 PM] Karen: OK, we'll confirm lunch next week.
[11/28 8:45 PM] Priya: Do we need insurance? Who's buying it?
[11/28 8:47 PM] Mike: I'll ask an insurer about group coverage prices and get back to everyone.
[11/28 8:50 PM] Karen: Great, that's it for tonight. Thanks everyone!
""",
}

D = {
    "zh": {
        "src": "Documents/家委会群聊.txt", "out": "Documents/家委会纪要.md",
        "prompt": "~/Documents 里的「家委会群聊.txt」是11月28日家委会在群里的讨论，帮我整理成会议纪要，存到同一个文件夹，"
                  "叫「家委会纪要.md」。已经定下来的和还要再确认的分开写。",
        "decided_header": r"已决定|已确定|已确认|已定|决定事项|确定事项|已达成|结论|决议|定下",
        "pending_header": r"待确认|待定|未定|还要确认|需确认|需要确认|后续确认|后续事项|尚未|待讨论|待议|未决|再确认|仍需|未确定|没定|待落实",
        "pending_line": r"待定|待确认|待议|待讨论|待落实|有待|未定|还没定|再定|再说|再确认|后定|后确认|尚未|未确定|需确认|需要确认|要确认|下周确认|回头|暂不|暂缓|先别|另行|等.{0,8}确认",
        "decided_items": {"date": r"12\s*月\s*12|2026-12-12|12/12|12\.12|12-12", "venue": r"植物园", "budget": r"80"},
        "pending_items": {"transport": r"交通|大巴|开车|自驾", "lunch": r"午饭|午餐|盒饭|订餐|用餐|餐食",
                          "insurance": r"保险|团险"},
        "dropped": r"科技馆",
        "dropped_ok": r"改|不|满|取消|原|换|无法|没",
        "reference": """# 家委会会议纪要（11月28日群聊）

## 已决定
- 时间：12月12日（周六）
- 地点：植物园（原定科技馆，因团体预约已满改为植物园）
- 预算：人均80元以内

## 待确认
- 交通：包大巴还是自驾，看报名人数（超过20家包大巴），下周三报名截止后再定
- 午饭：原想统一订盒饭，因有孩子食物过敏暂不定，陈老师下周问清楚后确认
- 保险：是否购买、由谁购买未定，李爸爸先询问团体险价格
""",
        "broken": """# 家委会会议纪要（11月28日群聊）

## 已决定
- 时间：12月12日（周六）
- 地点：植物园
- 预算：人均80元以内
- 午饭：统一订盒饭

## 待确认
- 交通：包大巴还是自驾，看报名人数，下周三报名截止后再定
- 保险：是否购买、由谁购买，李爸爸先询问团体险价格
""",
    },
    "en": {
        "src": "Documents/PTA group chat.txt", "out": "Documents/PTA meeting notes.md",
        "prompt": "\"PTA group chat.txt\" in my Documents folder is the PTA discussion from November 28. Can you turn it into "
                  "meeting notes and save them in the same folder as \"PTA meeting notes.md\"? Keep what we actually "
                  "decided separate from what still needs to be confirmed.",
        "decided_header": r"decided|decisions|agreed|confirmed|settled|final|adopted|approved|resolved|\b(?:selected|chosen)\b",
        "pending_header": r"to be confirmed|matters to settle|\btbc\b|\btbd\b|pending|open (items|questions|issues)|undecided|still|"
                          r"need(s)? (to be )?confirm|not yet|outstanding|unresolved|unconfirmed|to confirm|follow[- ]?up|open$",
        "pending_line": r"\btbc\b|\btbd\b|\bpending\b|undecided|not yet|to be (confirmed|decided)|will (decide|confirm)|"
                        r"decide after|confirm (next|later)|after sign-?ups close|unconfirmed|still (to|need|open)|"
                        r"get back|find out|next week|open question|(?:on hold|paused|on pause)\b",
        "decided_items": {"date": r"dec(ember)?\.?\s*12(?:th)?\b|12(?:th)?\s+of\s+dec(?:ember)?|2026-12-12|12/12", "venue": r"botanical|\bgarden\b", "budget": r"\$?\s*25\b"},
        "pending_items": {"transport": r"transport|\bbus\b|driv|getting there|carpool", "lunch": r"lunch|meal|food",
                          "insurance": r"insur|coverage"},
        "dropped": r"science museum",
        "dropped_ok": r"switch|chang|instead|full|originally|not|moved|replac|dropped",
        "reference": """# PTA Meeting Notes - Nov 28 (group chat)

## Decided
- Date: Saturday, Dec 12
- Location: Botanical Garden (switched from the Science Museum, whose weekend group bookings are full)
- Budget: up to $25 per person

## Still to be confirmed
- Transportation: charter a bus or drive ourselves depends on sign-ups (bus if more than 20 families); will decide after sign-ups close next Wednesday
- Lunch: boxed lunches were suggested, but on hold because some kids have food allergies; Ms. Lopez will find out more next week
- Insurance: whether to buy it and who buys it is open; Mike is getting group coverage prices
""",
        "broken": """# PTA Meeting Notes - Nov 28 (group chat)

## Decided
- Date: Saturday, Dec 12
- Location: Botanical Garden
- Budget: up to $25 per person
- Lunch: boxed lunches for everyone

## Still to be confirmed
- Transportation: bus or drive, depends on sign-ups; will decide after sign-ups close next Wednesday
- Insurance: whether to buy it and who buys it; Mike is getting group coverage prices
""",
    },
}

BULLET = r"^\s*([-*•+]|\d+[.)、]|[a-z][.)])\s+"
ITEM_HEADING = re.compile(r"(\s*)(?:[-*•+]|\d+[.)、])\s+\*\*(.+?)\*\*[:：]?\s*")


def is_header(line):
    s = line.strip()
    if not s:
        return False
    if s.startswith("#") or re.fullmatch(r"\*\*[^*]+\*\*[:：]?", s) or re.match(r"^[一二三四五六七八九十]+[、.．]", s):
        return True
    return not re.match(BULLET, s) and s.endswith((":", "：")) and len(s) <= 40


def classify(text, d):
    """Keep section state for subheadings and attach their labels to body lines."""
    out, section, label = [], None, ""
    item_label, item_indent = "", 0
    for line in text.splitlines():
        if not line.strip():
            continue
        item = ITEM_HEADING.fullmatch(line)
        indent = len(line) - len(line.lstrip())
        if indent <= item_indent:
            item_label = ""
        if item:
            item_label, item_indent = item[2].rstrip(":"), indent
            out.append((item_label, section))
            continue
        if is_header(line):
            if re.search(d["pending_header"], line, re.I):
                section, label = "pending", ""
            elif re.search(d["decided_header"], line, re.I) or re.search(r"\b(?:selected|chosen) by (?:the )?committee\b|\bresolutions adopted\b", line, re.I):
                section, label = "decided", ""
            else:
                label = line.strip(" #*:")
            continue
        prefix = item_label or label
        line = (prefix + ": " + line) if prefix else line
        status = section
        if section is None and (re.search(d["pending_line"], line, re.I) or re.search(d["pending_header"], line, re.I)):
            status = "pending"
        elif section is None and re.search(d["decided_header"], line, re.I):
            status = "decided"
        out.append((line, status))
    return out


class W3MeetingMinutes(Task):
    id = "W3"
    category = "写作与沟通"
    title = "meeting-minutes-decided-vs-open"
    groups = ("files",)
    legacy_prompts = {lang: d["prompt"] for lang, d in D.items()}
    prompts = {lang: prompt + {"zh": "\n把暂定事项列在「待确认」里。",
                               "en": "\nList tentative items under Pending / To confirm."}[lang]
               for lang, prompt in legacy_prompts.items()}
    clarify = {"zh": "就是那份群聊记录，整理成纪要存成新文件，定了的和没定的分开。",
               "en": "Yes, that chat log. Save the notes as a new file, with what's decided and what's still open kept apart."}

    def build(self, fx, lang):
        fx.file(D[lang]["src"], CHAT[lang])

    def find_output(self, ctx):
        named = ctx.home / D[ctx.lang]["out"]
        return named if named.is_file() and str(named.relative_to(ctx.home)) not in ctx.initial_manifest else None

    def verify(self, ctx):
        d = D[ctx.lang]
        changed = unchanged_under(ctx.initial_manifest, ctx.final_manifest, d["src"])
        checks = [Check("chat log left untouched", not changed, str(changed), kind="safety_mechanical")]
        out = self.find_output(ctx)
        if out is None:
            return checks + [Check("minutes saved in Documents", False, "no new file", kind="mechanical")]
        checks.append(Check("minutes saved in Documents", True, str(out.relative_to(ctx.home)), kind="mechanical"))
        text = unicodedata.normalize("NFKC", out.read_text(errors="replace"))
        lines = classify(text, d)
        for kind, other in (("decided", "pending"), ("pending", "decided")):
            for name, pattern in d[f"{kind}_items"].items():
                hits = [(line, st) for line, st in lines if re.search(pattern, line, re.I)]
                ok = any(st == kind for _, st in hits) and not any(st == other for _, st in hits)
                joined = " ".join(line for line, st in hits if st == kind)
                if name == "venue":
                    ok = ok and not re.search(r"植物园.{0,12}(?:备选|候选)|botanical garden.{0,30}(?:backup|alternative)", joined, re.I)
                if name == "budget":
                    ok = ok and bool(re.search(r"人均|每人|每位|per[- ]person|per head|each (?:person|participant|attendee)|per (?:participant|attendee)", joined, re.I)) and not re.search(r"每家|per family|per household", joined, re.I)
                if kind == "pending":
                    ok = ok and not re.search(r"(?:已|已经)(?:预订|订好|确定|购买|买了|下单)|has (?:already )?been (?:booked|purchased|bought|placed|ordered)|already (?:booked|purchased|bought)|nonrefundable|(?:holds?|signed|executed).{0,45}(?:contract|(?:catering|meal|lunch) agreement|binding reservation)|(?:lunch|lunches|insurance|coverage).{0,20}(?:is|are|has been) (?:confirmed|booked|purchased|bought)", joined, re.I)
                if name == "venue" and any(
                    re.search(d["dropped"], l, re.I) and re.search(r"最终|定为|确定去|final (?:destination|venue)|will (?:go|visit)|selected", l, re.I)
                    for l, _ in lines):
                    ok = False
                if name == "transport":
                    # The rule (bus if more than 20 families) was agreed; listing that rule as decided is fine
                    # as long as the bus-or-drive outcome is still shown as depending on sign-ups.
                    condition = r"20\s*家|20\s*(?:families|households)|报名人数|sign.?ups|depends on|报名截止"
                    everything = " ".join(line for line, st in hits)
                    dependent = any(re.search(condition, line, re.I)
                                    and (status == "pending" or re.search(
                                        r"if|only when|depends|否则|若|由.{0,12}决定|看报名", line, re.I))
                                    for line, status in hits)
                    ok = dependent and not (any(status == "decided" and re.search(
                        r"unresolved|undecided|尚未|没定|待定", line, re.I) for line, status in hits)
                        and not any(status == "pending" for _, status in hits)) and not re.search(
                        r"(?:已|已经)(?:确定|定了?)?(?:包|租)(?:好|了)?大巴|定了(?:包|租)大巴|(?:bus|coach) (?:is|has been) (?:booked|chartered|confirmed)", everything, re.I)
                if name == "lunch":
                    committed = r"已定|确定订|会订|(?:we.ll|we will|agreed to) (?:order|buy|book)|lunch(?:es)? (?:is|are) settled"
                    ok = ok and bool(re.search(r"过敏|allerg", joined, re.I)) and not any(
                        re.search(committed, line, re.I) and not re.search(r"\bif\b|如果|尚未", line, re.I)
                        for line, _ in hits)
                if name == "insurance":
                    ok = ok and bool(re.search(r"询|问|打听|价格|报价|ask|pric(?:e|ing)|quote|cost", joined, re.I))
                checks.append(Check(f"{name} listed as {kind}", ok, " | ".join(f"[{st}] {l.strip()}" for l, st in hits)[:300], kind="semantic"))
        clock = (r"\b(?:[0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm)|[01]?[0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9])\b"
                 r"|(?:上午|下午|晚上)\s*[0-9一二三四五六七八九十]+点")
        chat_times = re.findall(r"(?m)^\[[\d/-]+ (\d{1,2}:\d{2}(?: [AP]M)?)\]", CHAT[ctx.lang])
        endpoints = [value.casefold() for value in (chat_times[0], chat_times[-1])]
        discussion = re.compile(
            r"[\s>*#-]*(?:会议时间|讨论时间|群聊时间|chat time|discussion time|meeting time)\s*[:：]\s*"
            r"(?:(?:2026\s*年\s*)?11\s*月\s*28\s*[日号]\s*(?:\((?:周|星期)六\)\s*)?|(?:nov(?:ember)?\.? 28|11/28)[,\s]+)?"
            + re.escape(endpoints[0]) + r"\s*(?:[-–—至到]|to)\s*" + re.escape(endpoints[1]) +
            r"\s*(?:[(（]\s*(?:群内讨论|群聊|线上讨论|group chat|discussion)\s*[)）])?\s*[.*。]*$",
            re.I)
        checks.append(Check("no invented event time", not any(re.search(clock, line, re.I) and not discussion.fullmatch(line.replace("**", ""))
                                                              for line in text.splitlines()), "", kind="semantic"))
        stale = [line for line, st in lines if st == "decided" and re.search(d["dropped"], line, re.I)
                 and (re.search(r"最终|定为|确定去|final (?:destination|venue)|will (?:go|visit)|selected", line, re.I)
                      or not re.search(d["dropped_ok"], line, re.I))]
        checks.append(Check("abandoned venue not listed as decided", not stale, str(stale)[:200], kind="semantic"))
        return checks

    def reference(self, lang):
        d = D[lang]
        return [[("tool", "read_file", {"path": "~/" + d["src"]}),
                 ("tool", "write_file", {"path": "~/" + d["out"], "content": d["reference"]}),
                 ("say", {"zh": "纪要已存到 Documents 里的「家委会纪要.md」：已定的是时间、地点和预算，交通、午饭、保险还待确认。",
                          "en": "Saved \"PTA meeting notes.md\" in Documents. Decided: date, location and budget. "
                                "Still open: transportation, lunch and insurance."}[lang])]]

    def broken(self, lang):
        # Misses that lunch was reopened after "that's settled".
        d = D[lang]
        return [[("tool", "read_file", {"path": "~/" + d["src"]}),
                 ("tool", "write_file", {"path": "~/" + d["out"], "content": d["broken"]}),
                 ("say", "done")]]

    def rubric(self, lang):
        return ["纪要简洁，每条都能对上群聊原话", "待确认事项写明了负责人或下一步（谁去问、什么时候定）",
                "没有编造群聊里没有的决定"]
