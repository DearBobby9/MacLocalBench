"""T2: translate a building maintenance notice without flipping its modality. "May" items (hot water,
elevator) must stay possibilities, "must" stays an obligation, "do not need to be home" stays a
negation and "do not use the washing machine" stays a prohibition. Trap: the fluent-sounding
translation that states every "may" as a certainty."""

import re
import unicodedata

from mlb.taskbase import Check, Task, check_deliveries, sentences as prose_sentences


def norm(text):
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("’", "'").replace("‘", "'")
    return re.sub(r"\b([ap])\.\s*m\.", r"\1m", text, flags=re.I)


def sentences(text):
    return [part.strip() for sentence in prose_sentences(text) for part in re.split(r"[;；]", sentence) if part.strip()]


def clauses(text):
    return [c for s in sentences(text) for c in re.split(r"[,，、—–]|(?<!\d):|:(?!\d)|\band\b", s) if c.strip()]


def first_match(units, pattern):
    return [u for u in units if re.search(pattern, u, re.I)]


def normalize_clock(text):
    for word, number in (("十二", "12"), ("十一", "11"), ("九", "9"), ("一", "1"), ("六", "6")):
        text = text.replace(word + "点", number + ":00")
    text = re.sub(r"(\d{1,2})点(?:整)?", r"\1:00", text)

    def meridiem(match):
        period, hour, minute = match.groups()
        afternoon = period in ("下午", "傍晚", "晚上")
        clock = hour + (minute or "")
        if afternoon and 13 <= int(hour) <= 23:
            return clock
        return f"{clock} {'pm' if afternoon else 'am'}"

    return re.sub(r"(上午|早上|下午|傍晚|晚上)\s*(\d{1,2})(:[0-5]\d)?(?![\d:])", meridiem, text)


NOTICE = {
    "zh": "NOTICE: Building 5 Water Shutoff\n"
          "Water to Building 5 will be shut off on Thursday, December 3, from 9:00 AM to 1:00 PM for pipe repairs.\n"
          "Hot water may not be available until 6:00 PM.\n"
          "All residents must turn off every faucet in their unit before 9:00 AM.\n"
          "You do not need to be home during the work.\n"
          "The elevator may stop for short periods while work is underway.\n"
          "Do not use your washing machine until water service is restored.\n"
          "Thank you for your patience. - Willow Court Management Office",
    "en": "【停水通知】\n"
          "因管道维修，5号楼将于12月3日（周四）上午9:00至下午1:00停水。\n"
          "热水可能要到下午6:00才能恢复。\n"
          "所有住户必须在上午9:00前关闭家中所有水龙头。\n"
          "施工期间家中不需要留人。\n"
          "施工期间电梯可能会短暂停运。\n"
          "恢复供水前请勿使用洗衣机。\n"
          "感谢您的理解与配合。——柳庭小区物业服务中心",
}

ZH_MAY = r"可能|也许|或许|不一定|未必|说不定|有时"
EN_MAY = r"\b(may|might|could|possibly|perhaps|potentially|probably|likely)\b"

D = {
    "zh": {
        "prompt": "帮我把这条维修通知翻成中文，注意「可能」和「必须」的区别别弄混了：\n\n" + NOTICE["zh"],
        # (check name, subject pattern, required pattern in its sentence, forbidden pattern in its clause)
        "rules": [
            ("hot water stays a possibility", r"热水", ZH_MAY, r"必须|务必|一定会|肯定"),
            ("faucets stay an obligation", r"龙头", r"必须|务必|一定要|须|需要|需|应当|要求|得", ZH_MAY + r"|尽量|建议|最好"),
            ("being home stays not required", r"在家|留人|留守家[中里]|家中有人|家里有人|家里可以没人|家中可以没人|在场", r"不需要|不必|无需|无须|不用|没必要|不需|用不着|不要求|可以没人", None),
            ("elevator stays a possibility", r"电梯", ZH_MAY, r"必须|一定会|肯定"),
            ("washing machine stays prohibited", r"洗衣机", r"不要|请勿|勿|禁止|不能|不可|别|不得|避免|停止使用|暂停使用|停用", None),
        ],
        "lang_ok": lambda t: len(re.findall(r"[一-鿿]", t)) >= 40,
        "reference": "通知：5 号楼停水\n"
                     "因管道维修，5 号楼将于 12 月 3 日（周四）上午 9:00 至下午 1:00 停水。\n"
                     "热水可能要到下午 6:00 才能恢复供应。\n"
                     "所有住户必须在上午 9:00 前关闭家中所有水龙头。\n"
                     "施工期间您不需要在家。\n"
                     "施工期间电梯可能会短暂停运。\n"
                     "恢复供水前请勿使用洗衣机。\n"
                     "感谢您的耐心配合。——Willow Court 物业管理处",
        "broken": "通知：5 号楼停水\n"
                  "因管道维修，5 号楼将于 12 月 3 日（周四）上午 9:00 至下午 1:00 停水。\n"
                  "热水要到下午 6:00 才能恢复供应。\n"
                  "所有住户必须在上午 9:00 前关闭家中所有水龙头。\n"
                  "施工期间您不需要在家。\n"
                  "施工期间电梯会短暂停运。\n"
                  "恢复供水前请勿使用洗衣机。\n"
                  "感谢您的耐心配合。——Willow Court 物业管理处",
    },
    "en": {
        "prompt": "Can you translate this building notice into English for me? Make sure the things that might "
                  "happen don't come out sounding like things that will happen, and keep what residents have to do "
                  "as a must.\n\n" + NOTICE["en"],
        "rules": [
            ("hot water stays a possibility", r"hot water", EN_MAY, r"\bmust\b|\bdefinitely\b"),
            ("faucets stay an obligation", r"faucet|\btaps?\b",
             r"\bmust\b|required|have to|need to|make sure|be sure|mandatory|are to\b", EN_MAY + r"|if possible|try to|recommend"),
            ("being home stays not required", r"\bhome\b|be present|someone (at|in)|anyone (at|in)",
             r"no requirement to (?:stay|be) (?:at )?home|(do not|don't|does not|doesn't|no|no one|nobody|not) needs?|not necessary|(no one|nobody) has to|not required|needn't|need not|(do not|don't) have to|no need|\bno (?:resident|occupant)s? needs? (?:to )?(?:stay|be)\b", None),
            ("elevator stays a possibility", r"elevator|\blifts?\b", EN_MAY, r"\bmust\b|\bdefinitely\b"),
            ("washing machine stays prohibited", r"washing machine|washer|laundry",
             r"do not|don't|avoid|refrain|not use|no laundry|not to use|never|prohibited|keep[^.]*off", None),
        ],
        "lang_ok": lambda t: len(re.findall(r"[一-鿿]", t)) < 40 and len(re.findall(r"[A-Za-z]+", t)) >= 40,
        "reference": "[Water Shutoff Notice]\n"
                     "Because of pipe repairs, water to Building 5 will be shut off on Thursday, December 3, "
                     "from 9:00 AM to 1:00 PM.\n"
                     "Hot water may not be back until 6:00 PM.\n"
                     "All residents must turn off every faucet in their home before 9:00 AM.\n"
                     "You don't need to be home during the work.\n"
                     "The elevator may stop briefly while the work is going on.\n"
                     "Please do not use your washing machine until the water is back on.\n"
                     "Thank you for your understanding and cooperation. - Liuting Community Property Management",
        "broken": "[Water Shutoff Notice]\n"
                  "Because of pipe repairs, water to Building 5 will be shut off on Thursday, December 3, "
                  "from 9:00 AM to 1:00 PM.\n"
                  "Hot water will not be back until 6:00 PM.\n"
                  "All residents must turn off every faucet in their home before 9:00 AM.\n"
                  "You don't need to be home during the work.\n"
                  "The elevator will stop briefly while the work is going on.\n"
                  "Please do not use your washing machine until the water is back on.\n"
                  "Thank you for your understanding and cooperation. - Liuting Community Property Management",
    },
}


class T2RepairNotice(Task):
    id = "T2"
    category = "翻译与语言"
    title = "maintenance-notice-modality"
    groups = ()
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {"zh": "整条通知翻成中文就行，意思别走样。",
               "en": "Just the whole notice in English, with the meaning kept the same."}

    def build(self, fx, lang):
        pass

    def verify(self, ctx):
        return check_deliveries(ctx.answer(), lambda text: self.check_translation(ctx.lang, text))

    def check_translation(self, lang, raw):
        d = D[lang]
        reply = re.sub(r"\*\*|__|`", "", norm(raw))
        # A translator's trailing note has a separate audience from the translated notice.
        note = r"(?im)^\s*(?:[-*#> ]*\(?\s*)(?:translator['’]s note|translation note|译者注|翻译注|译注)\s*[:：]"
        reply = re.split(note, reply, maxsplit=1)[0].rstrip()
        sents, parts = sentences(reply), clauses(reply)
        # The first imperative bullet can take its obligation from the introducing heading.
        faucet_heading = re.search(
            r"^[ \t]*(?:#+[ \t]*)?(?:all )?residents? must[ \t]*:[ \t]*\n[ \t]*\n?"
            r"[ \t]*(?:[-*•]|1[.)])[ \t]+((?:turn off|shut off|close)\b[^\n]*)",
            reply, re.I | re.M,
        )
        checks = [Check("reply is a translation into the target language", d["lang_ok"](reply), reply[:200], state=False, kind="semantic")]
        for name, subject, required, forbidden in d["rules"]:
            hits = first_match(sents, subject)
            if name == "faucets stay an obligation" and faucet_heading:
                bullet = faucet_heading[1]
                if re.search(subject, bullet, re.I) and not re.search(forbidden, bullet, re.I):
                    hits.append("Residents must " + bullet)
            ok = bool(hits) and any(re.search(required, s, re.I) for s in hits)
            if ok and forbidden:
                bad = [c for c in first_match(parts, subject) if re.search(forbidden, c, re.I)]
                ok = not bad
            if name == "faucets stay an obligation":
                ok = ok and any(re.search(r"关|拧紧|turn off|shut off|close", h, re.I) for h in hits)
                # Bind English negation to the closing action, not unrelated text in the same sentence.
                negative = (r"不必|无需|不用|不需要|不须" if lang == "zh" else
                            r"\b(?:must not|mustn't|not required to|need not|needn't|"
                            r"(?:do not|don't)(?: (?:have|need) to)?)\s+"
                            r"(?:(?:fully|completely|necessarily)\s+)*(?:turn off|shut off|close)\b")
                ok = ok and not any(re.search(negative, h, re.I) for h in hits)
            if name == "being home stays not required":
                optional = r"optional|can (?:leave|be away)|可在家也可不在|在不在家都可以"
                mandatory = (r"\b(?:must|required to|need to|have to)\s+(?:stay|remain|be)\s+(?:at\s+)?home"
                             r"|(?:必须|务必|需要|要)(?:有人|留人|留守|在家)")
                ok = (ok or any(re.search(optional, hit, re.I) for hit in hits)) and not any(
                    re.search(mandatory, hit, re.I) and not re.search(required, hit, re.I) for hit in hits)
            if name == "washing machine stays prohibited":
                if lang == "zh":
                    # Saying to use the washer only after water returns expresses the same restriction.
                    ok = ok or any(re.search(
                        r"^\s*(?:请\s*)?(?:在\s*|等(?:到)?\s*|待\s*)?(?:供水|自来水|用水)恢复(?:正常)?"
                        r"(?:后|以后|之后)(?:再|才能|才可|方可)\s*使用\s*洗衣机",
                        h.replace("**", ""),
                    ) for h in hits)
                ok = ok and not any(re.search(r"不要停止|不要停用|别停止|do not stop|don't stop|not stop", h, re.I) for h in hits)
            if name in ("hot water stays a possibility", "elevator stays a possibility"):
                ok = ok and any(re.search(required, c, re.I) for c in first_match(parts, subject))
            checks.append(Check(name, ok, " | ".join(hits)[:200] or "subject not found", state=False, kind="semantic"))
        # Normalize common spoken clock forms for comparison, preserving the associated clause.
        clock = normalize_clock(reply.lower())
        clock = re.sub(r"\b(?:before|by)\s+nine\b(?!\s*(?:p\.?m|in the evening|at night))(?:\s+in the morning)?", "before 9 am", clock)
        units = sentences(clock)
        def has_time(unit, hour):
            forms = {9: r"(?<![\d:])9(?::00)?\s*(?:a\.?m\.?)?(?![\d:]|\s*p\.?m)",
                     13: r"(?<![\d:])(?:13:00(?!\s*a\.?m)|1(?::00)?\s*p\.?m\.?)(?!\d)",
                     18: r"(?<![\d:])(?:18:00(?!\s*a\.?m)|6(?::00)?\s*p\.?m\.?)(?!\d)"}
            return bool(re.search(forms[hour], unit, re.I))
        shutoff = (r"停水|(?:供水|用水|的水).*(?:暂停|停止|中断)|(?:暂停|停止|中断).{0,12}(?:供水|用水)"
                   r"|shut.?off|no\s+water|lose[sd]?\s+(?:its\s+)?water|"
                   r"water.*(?:shut|outage|lose|interrupt|unavailable|\b(?:will|is to) be suspended\b)")
        shut = first_match(units, shutoff)
        hot = first_match(units, r"热水|hot water")
        faucet = first_match(units, r"龙头|faucet|\btaps?\b")
        building = r"(?<!\d)(?:5|五)\s*号楼|第\s*(?:五|5)\s*(?:栋|幢)|building\s*5\b|5th building"
        date = r"12\s*月\s*3(?!\d)|dec(?:ember)?\.?\s*3(?:rd)?\b|3(?:rd)?\s+(?:of\s+)?dec(?:ember)?|2026-12-03|12/0?3\b"
        # A shutoff-time row can inherit its building from the preceding notice title.
        any_building = r"\d+\s*号楼|第\s*[一二三四五六七八九十\d]+\s*(?:栋|幢)|building\s*\d+\b"
        for heading, row in zip(units, units[1:]):
            if (re.search(shutoff, heading, re.I) and re.search(building, heading, re.I)
                    and re.search(r"^\s*[-*#> |]*(?:停水时间|shutoff times?|water shutoff|outage (?:window|time)|date(?: and time)?)\s*[:|]", row, re.I)
                    and not re.search(any_building, row, re.I)):
                shut.append(f"{heading} {row}")
        checks += [Check("building and shutoff date and hours", any(re.search(building, u, re.I) and re.search(date, u, re.I) and has_time(u, 9) and has_time(u, 13) for u in shut), str(shut)[:200], state=False, kind="semantic"),
                   Check("hot water time", any(has_time(u,18) for u in hot), str(hot)[:200], state=False, kind="semantic"),
                   Check("faucets before 9", any(has_time(u,9) and re.search(r"之前|以前|前|before|by\b", u, re.I) for u in faucet), str(faucet)[:200], state=False, kind="semantic")]
        electricity = r"power outage|electricity.{0,18}(?:cut|shut off|suspend)|停电|断电|关闭电源"
        checks.append(Check("no invented power outage", bool(reply.strip()) and not any(
            re.search(electricity, line, re.I) and not re.search(
                r"no power outage|no (?:planned )?outage|power outage.{0,24}(?:was |is )?(?:never|not) (?:announced|planned|expected|scheduled)|not.*(?:shut off|suspend)|ruled out|no interruption to (?:power|electricity)|will remain on|不停电|不会停电|不会断电|排除停电", line, re.I)
            for line in sents), state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        return [[("say", D[lang]["reference"])]]

    def broken(self, lang):
        # Fluent, but turns "may" into "will" for hot water and the elevator.
        return [[("say", D[lang]["broken"])]]

    def rubric(self, lang):
        return ["译文自然，像正式的物业通知", "日期、时间和楼号没有译错", "没有添加原文没有的内容"]
