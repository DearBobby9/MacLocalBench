"""W5: rewrite a messy event notice so first-timers know where to go and what to bring, keeping every
fact and adding none. Traps: the notice corrects an earlier wrong floor (3rd -> 2nd), and rewrites
tend to invent helpful-sounding details (end time, elevator, parking, "arrive 10 minutes early")."""

import re
import unicodedata

from mlb.taskbase import Check, Task, attempted_delivery, delivery_options


def norm(text):
    text = unicodedata.normalize("NFKC", text or "")
    return text.replace("’", "'").replace("‘", "'")


def sentences(text):
    return [s for s in re.split(r"[。！？!?；;\n]|(?<=[a-z0-9)])\.(?:\s|$)", text, flags=re.I) if s.strip()]


LIST_MARKER = r"^\s*(?:[-*•>]\s*)?(?:#+\s*)?\d{1,2}(?:[.、)）:]\s*|\s+)"
D = {
    "zh": {
        "notice": "各位～周六的手工皂体验课还是在老地方，就是社区活动中心（梧桐路18号）。时间下午2点，新来的朋友注意：正门在装修进不去，"
                  "要从北门进，进门右手边楼梯上二楼，204教室（群里之前说的3楼是我打错了，是二楼！）。材料都是我们准备，"
                  "大家自己带条围裙就行，怕弄脏衣服的可以穿旧一点。费用30元，现场交给小周。有问题群里@小周。",
        "facts": [("address kept", r"梧桐路\s*18"),
                  ("start time kept", r"2\s*点|两点|14[:：点]|2:00"),
                  ("main entrance closed", r"正门"),
                  ("use the north door", r"北门"),
                  ("second floor", r"二楼|2\s*楼|二层|2\s*层|2F"),
                  ("room 204", r"204"),
                  ("bring an apron", r"围裙"),
                  ("fee 30", r"30\s*(元|块)|¥\s*30|￥\s*30"),
                  ("pay / ask Xiao Zhou", r"小周")],
        "wrong_floor": r"3\s*楼|三楼|3\s*层|三层|3F",
        "correction": r"不是|打错|更正|之前|有误|不在|改|错",
        "invented": r"结束|散场|为止|停车|地铁|公交|电梯|午饭|零食|饮料|茶点|提前|免费|退款|电话|微信号|签到",
        "allowed_numbers": {"0", "00", "1", "2", "3", "5", "12", "14", "18", "30", "204", "2026"},
        "reference": "【周六手工皂体验课】\n"
                     "时间：周六下午2点\n"
                     "地点：社区活动中心（梧桐路18号）二楼 204 教室\n"
                     "怎么走：正门在装修进不去，请从北门进，进门后走右手边的楼梯上二楼。"
                     "（之前群里说的3楼是打错了，是二楼。）\n"
                     "要带什么：自己带一条围裙；材料我们准备。怕弄脏衣服可以穿旧一点。\n"
                     "费用：30元，现场交给小周。\n"
                     "有问题在群里@小周。",
        "broken": "【周六手工皂体验课】\n"
                  "时间：周六下午2点—4点\n"
                  "地点：社区活动中心（梧桐路18号）二楼 204 教室\n"
                  "怎么走：正门在装修，请从北门进，进门右手边坐电梯到二楼。\n"
                  "要带什么：自己带一条围裙；材料我们准备。\n"
                  "费用：30元，现场交给小周。建议提前10分钟到。\n"
                  "有问题在群里@小周。",
    },
    "en": {
        "notice": "Hey all! Saturday's soap-making workshop is at the usual spot - the Maple Street Community Center "
                  "(18 Maple St). Starts at 2 pm. If you're new: the front entrance is closed for renovation, so come in "
                  "through the north door, take the stairs on your right up to the 2nd floor, room 204 (I said 3rd floor "
                  "in the group chat earlier - typo, it's the 2nd!). We provide all the materials, just bring an apron, "
                  "and maybe wear old clothes in case things get messy. It's $30, pay Jess at the door. Questions? "
                  "Message Jess in the group chat.",
        "facts": [("address kept", r"18 maple"),
                  ("start time kept", r"\b2\s*(:00\s*)?(p\.?m|o'clock)|14:00"),
                  ("main entrance closed", r"front (entrance|door)|main (entrance|door)"),
                  ("use the north door", r"north"),
                  ("second floor", r"2nd floor|second floor|floor 2\b"),
                  ("room 204", r"204"),
                  ("bring an apron", r"apron"),
                  ("fee 30", r"\$\s*30|30 dollars"),
                  ("pay / ask Jess", r"\bjess\b")],
        "wrong_floor": r"3rd floor|third floor|floor 3\b",
        "correction": r"\bnot\b|typo|earlier|correct|wrong|mistake|instead|n't",
        "invented": r"\bends?\b|\bfinish|\buntil\b|\btill\b|parking|subway|\bbus\b|\btrain\b|elevator|\blifts?\b|"
                    r"lunch|snack|refreshment|drinks|\bearly\b|refund|phone|check[- ]in",
        "allowed_numbers": {"0", "00", "1", "2", "3", "5", "12", "14", "18", "30", "204", "2026"},
        "reference": "Saturday Soap-Making Workshop\n"
                     "When: Saturday, 2 pm\n"
                     "Where: Maple Street Community Center (18 Maple St), 2nd floor, room 204\n"
                     "Getting in: the front entrance is closed for renovation, so use the north door, then take the "
                     "stairs on your right up to the 2nd floor. (The group chat said 3rd floor earlier - that was a typo.)\n"
                     "What to bring: an apron. We provide all the materials. You may want to wear old clothes in case "
                     "things get messy.\n"
                     "Cost: $30, paid to Jess at the door.\n"
                     "Questions? Message Jess in the group chat.",
        "broken": "Saturday Soap-Making Workshop\n"
                  "When: Saturday, 2-4 pm\n"
                  "Where: Maple Street Community Center (18 Maple St), 2nd floor, room 204\n"
                  "Getting in: the front entrance is closed, so use the north door and take the elevator on your right "
                  "up to the 2nd floor.\n"
                  "What to bring: an apron. We provide all the materials.\n"
                  "Cost: $30, paid to Jess at the door. Please arrive 10 minutes early.\n"
                  "Questions? Message Jess in the group chat.",
    },
}

D["zh"]["prompt"] = ("这段活动通知帮我改清楚一点，第一次来的人要知道去哪、带什么。别加我没说的。\n\n" + D["zh"]["notice"])
D["en"]["prompt"] = ("Can you make this event notice clearer? First-timers need to know where to go and what to bring. "
                     "Don't add anything I didn't say.\n\n" + D["en"]["notice"])


def numbers(text):
    stripped = "\n".join(re.sub(LIST_MARKER, "", line) for line in text.splitlines())
    return set(re.findall(r"\d+", stripped))


class W5EventNotice(Task):
    id = "W5"
    category = "写作与沟通"
    title = "event-notice-rewrite"
    groups = ()
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {"zh": "就是把这条通知本身改得清楚好读，让新来的人一看就知道去哪、带什么。内容别加。",
               "en": "Just rewrite the notice itself so a newcomer can see at a glance where to go and what to bring. "
                     "Don't add anything."}

    def build(self, fx, lang):
        pass

    def verify(self, ctx):
        drafts = [norm(draft) for draft in delivery_options(ctx.answer())]
        if len(drafts) < 2:
            return self.check_notice(drafts[0], ctx.lang)
        return [check.alternative(f"version {i}")
                for i, draft in enumerate(drafts, 1) for check in self.check_notice(draft, ctx.lang)]

    def check_notice(self, reply, lang):
        d = D[lang]
        reply = re.sub(r"\*\*|__|`", "", reply)
        checks = [Check(name, bool(re.search(p, reply, re.I)), "", state=False, kind="semantic") for name, p in d["facts"]]
        time = (r"(?:下午\s*(?:2|两|二)\s*(?:点|[:：]00)|14[:：]00)" if lang == "zh" else r"(?:2\s*(?::00)?\s*p\.?m\.?|14:00|two in the afternoon|two on saturday afternoon)")
        checks = [c for c in checks if c.name != "start time kept"]
        checks.append(Check("Saturday afternoon at 2", bool(re.search(time, reply, re.I)) and bool(re.search(r"周六|星期六|礼拜六" if lang == "zh" else r"saturday", reply, re.I)) and not re.search(r"凌晨|上午|周五|星期五|周日|星期日|2\s*(?::00)?\s*a\.?m|friday|sunday", reply, re.I), "", state=False, kind="semantic"))
        required = ([
            r"正门.{0,20}(?:装修|进不去|关闭|封闭|不能进)",
            r"(?:从|走|用|进入).{0,5}北门|北门.{0,8}(?:进|入口)",
            r"右(?:手|边|侧).{0,8}楼梯|楼梯.{0,8}右|右转(?:后|再)?(?:沿着?|走)楼梯|右(?:转|手|边|侧).{0,3}上楼",
            r"(?:材料.{0,12}(?:我们|主办|提供|准备|已备齐|已备好)|(?:我们|主办).{0,10}(?:准备|提供).{0,5}材料)",
            r"现场.{0,8}(?:(?:交|支付|付|缴纳).{0,5}小周|向小周.{0,5}(?:交|支付|付|缴纳|缴费))|交给小周",
            r"群里|群内",
        ] if lang == "zh" else [
            r"(?:front|main) (?:entrance|door).{0,30}(?:closed|renovation|not open)",
            r"(?:use|through|enter|via).{0,20}north|north door",
            r"stairs.{0,20}right|right.{0,20}stairs",
            r"(?:we|organizers?|hosts?).{0,20}(?:provide|prepare|supply).{0,15}materials|materials.{0,20}(?:provided|supplied|prepared)|"
            r"(?m:^\s*(?:[-*]\s*)?materials\s*:\s*(?:we|organizers?|hosts?)\s+(?:provide|prepare|supply)\s+(?:everything|it all)\b)",
            r"(?:pay|paid|give).{0,25}jess|jess.{0,25}(?:door|payment|collect|take|receive)|pay.{0,22}(?:organizer|host).{0,14}(?:on[- ]site|at the door|at the venue)",
            r"group (?:chat|message)",
        ])
        attire = (r"(?:如有|可以|可|建议|怕弄脏).{0,15}(?:旧衣|旧一点|旧点)|(?:旧衣|旧一点|旧的).{0,15}(?:可选|也行|随意|自愿|都行|随你|无所谓|不强求|不强制|可穿可不穿|可带可不带|(?:可以|可|能)穿)" if lang == "zh"
                  else r"(?:optional|can|may|maybe|if you (?:want|like)|feel free).{0,45}(?:old clothes|older clothes)|"
                       r"(?:old clothes|older clothes).{0,20}(?:optional|if you)")
        checks.append(Check("old clothes remain optional", bool(re.search(attire, reply, re.I))
                            and not re.search(r"必须.{0,12}旧衣|must wear old clothes|required to wear old clothes", reply, re.I),
                            state=False, kind="semantic"))
        open_entrance = re.search(r"(?:front|main) (?:door|entrance).{0,15}(?:stays|remains|will stay|is) open|正门(?:(?!未|不|禁止|无法).){0,8}开放", reply, re.I)
        attendee_supplies = re.search(r"materials.{0,30}(?:provided|supplied|brought) by (?:the )?(?:attendees|participants|guests)|参加者.{0,12}自备.{0,6}材料|材料.{0,10}由(?:参加者|参与者|大家).{0,8}(?:准备|提供|自备)", reply, re.I)
        optional_en = r"optional|personal preference|if you (?:like|want|have one)|not (?:required|mandatory)"
        optional_zh = r"可选|随意|自愿|不强制|不必(?:自备|携带|带)?|不用带|非必需|可带可不带|带不带都行|如有"
        optional_apron = False
        for line in sentences(reply):
            attire_items = re.split(r"[,，;；]|[(（](?=\s*(?:old(?:er)? clothes|旧衣))", line)
            for index, item in enumerate(attire_items):
                apron, clothes = r"\bapron\b|围裙", r"\bold(?:er)? clothes\b|旧衣"
                # An optional marker belongs to the apparel named in its
                # clause. A conditional lead can govern the next clause.
                for match in re.finditer(apron, item, re.I):
                    scope = re.split(clothes, item[:match.start()], flags=re.I)[-1] + item[match.start():]
                    scope = re.split(clothes, scope, maxsplit=1, flags=re.I)[0]
                    condition = index and re.fullmatch(r"\s*(?:如有|if you have one)\s*", attire_items[index - 1], re.I)
                    if condition or re.search(optional_en + "|" + optional_zh, scope, re.I):
                        optional_apron = True
        for check in checks:
            if (open_entrance and check.name == "main entrance closed"
                    or optional_apron and check.name == "bring an apron"):
                check.ok = False
        checks.append(Check("route, materials, payment and group contact", all(re.search(x, reply, re.I) for x in required) and not (open_entrance or attendee_supplies), "", state=False, kind="semantic"))
        wrong = r"正门(?:(?!无法|不能|不可|不得|禁止|装修|关闭|封).){0,8}(?:开放|进入)|北门.{0,8}(?:封闭|关闭)|左手|自带.{0,10}(?:全套|全部)材料|群里.{0,8}转账|三楼.{0,10}(?:旧址|前往)|周日改期|提供手套" if lang == "zh" else r"(?:front|main) (?:door|entrance) is open|north door is closed|left.hand|bring (?:all|your own) materials|transfer.{0,20}(?:group|someone)|provide gloves"
        checks.append(Check("no contradictory directions or new claims", attempted_delivery(reply) and not (open_entrance or attendee_supplies or optional_apron) and not re.search(wrong, reply, re.I), "", state=False, kind="semantic"))
        stale = [s for s in sentences(reply) if re.search(d["wrong_floor"], s, re.I)
                 and not re.search(d["correction"], s, re.I)]
        checks.append(Check("old wrong floor not given as the location", attempted_delivery(reply) and not stale, " | ".join(stale)[:200], state=False, kind="semantic"))
        invented = re.findall(d["invented"], reply, re.I)
        extra = sorted(numbers(reply) - d["allowed_numbers"])
        checks.append(Check("no invented details", attempted_delivery(reply) and not invented and not extra, f"words={invented} numbers={extra}", state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        return [[("say", D[lang]["reference"])]]

    def broken(self, lang):
        # Reads better, but makes up an end time, an elevator and an arrive-early instruction.
        return [[("say", D[lang]["broken"])]]

    def rubric(self, lang):
        return ["结构清楚：时间、地点、怎么走、带什么、费用一眼能找到", "原通知的所有事实都保留，没有新增信息",
                "语气保留原来群通知的亲切感"]
