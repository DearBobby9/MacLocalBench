"""R1: two editions of a power bank manual give the capacity as 20000 mAh and 74 Wh.
They are the same capacity in different units (20000 mAh x 3.7 V = 74 Wh). The newer
manual's table also lists a Pro model with bigger numbers; the device label says the
user has the plain PB-20, so the Pro row does not apply."""

import re
import unicodedata

from mlb.taskbase import Check, Task, attempted_delivery, clauses, sentences, unchanged_under


def norm(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.translate(str.maketrans("‐‑–", "---"))
    return re.sub(r"(?<=\d)[, ](?=\d{3}(?!\d))", "", text)


def unformat_claims(text):
    # Require a matching pair and leave arithmetic multiplication symbols alone.
    text = re.sub(r"(?P<mark>\*\*|__|`+)(?=\S)([^\n]+?)(?<=\S)(?P=mark)", r"\2", text)
    return re.sub(r"(?<![a-z0-9*_])([*_])(?![\s*_])([^\n]+?)(?<=\S)\1(?![a-z0-9*_])", r"\2", text)


_APPEARANCE = (
    r"看起来|看上去|看似|表面上|乍(?:一)?看|(?:标注|标称)(?:的)?(?:数值|数字)|写法"
    r"|\bat first glance\b|\b(?:listed|printed|stated) (?:numbers|values|figures)\b"
    r"|\b(?:look|seem)(?:s|ed)?\s+(?:to (?:be|give|list|show|report)\s+|like\s+)?"
    r"(?=different\b|inconsistent\b)"
)
_CONCESSION = re.compile(r"(?P<conjunction>虽然|尽管|\b(?:although|even though)\b)|" + _APPEARANCE)
_ACTUAL_RESULT = re.compile(
    r"(?:换算|折算|计算|转换)(?:之后|以后|后|结果)|实际(?:上)?|实质上"
    r"|\b(?:after|once)\s+(?:you\s+)?(?:convert\w*|calculat\w*)\b|\b(?:actually|in fact|in reality)\b"
)
_CONTRAST = re.compile(r"(?<!不)但(?:是)?|不过|然而|却|\b(?:but|yet|however)\b")
_CLAUSE_BREAK = re.compile(r"[,，;；]")


def main_claim(sentence):
    opener = _CONCESSION.search(sentence)
    if opener is None:
        return sentence
    contrast = _CONTRAST.search(sentence, opener.end())
    separator = next((part for part in _CLAUSE_BREAK.finditer(sentence, opener.end())
                      if sentence[opener.end():part.start()].strip(" ,，;；")), None)
    if contrast is not None and (separator is None or contrast.start() < separator.start()):
        start = contrast.end()
    elif separator is not None and (contrast is not None or opener.lastgroup == "conjunction"):
        # Keep the conclusion's entire first clause, including a conversion before 却.
        start = separator.end()
    else:
        return sentence
    before = max((part.end() for part in _CLAUSE_BREAK.finditer(sentence, 0, opener.start())), default=0)
    appearance = sentence[before:start]
    if not re.search(_APPEARANCE, appearance) or _ACTUAL_RESULT.search(appearance):
        return sentence
    return sentence[:before] + sentence[start:].lstrip()


L = {
    "zh": {
        "dir": "Documents/充电宝",
        "old": "说明书-2023版.txt",
        "new": "说明书-2025版.txt",
        "label": "机身标签.txt",
        "prompt": "文稿里「充电宝」文件夹有两份说明书，写的容量不一样，我都不知道该信哪个了。帮我查清楚是怎么回事，各自的单位也写上。",
        "old_text": """行电 PB-20 移动电源 使用说明书
版本：2023 年 4 月

一、产品规格
型号：PB-20
电池类型：锂离子聚合物电池
容量：20000mAh
输入：USB-C 5V⎓2A
输出：USB-A 5V⎓2.1A
重量：约 410g

二、使用方法
1. 首次使用前请充满电。
2. 短按电源键查看剩余电量，四格指示灯每格代表约 25%。
3. 本产品不支持边充边放。

三、注意事项
请勿在高温环境下充电。长期不用时每三个月充放电一次。
""",
        "new_text": """行电 PB-20 系列移动电源 使用说明书
版本：2025 年 9 月（适用于 2025 年改版后出厂的 PB-20 及 PB-20 Pro）

一、产品规格
| 项目 | PB-20 Pro | PB-20 |
| 额定能量 | 94.7Wh | 74Wh |
| 电芯 | 3.7V 25600mAh | 3.7V 20000mAh |
| 输入 | USB-C 5V⎓3A / 9V⎓2A | USB-C 5V⎓3A |
| 输出 | USB-C 最大 30W | USB-C 最大 20W |
| 重量 | 约 520g | 约 395g |

说明：自本版起，容量统一按民航规定标注为额定能量（Wh）。

二、使用方法
1. 首次使用前请充满电。
2. 双击电源键可开启小电流模式，适合耳机、手环。
3. 支持边充边放，但会降低充电速度。

三、乘机提示
额定能量不超过 100Wh 的移动电源可随身携带登机，禁止托运。
""",
        "label_text": "（照着机身背面的标签抄的）\n行电移动电源\n型号：PB-20\n生产日期：2025-11\n",
        "clarify": "就是我手上这个充电宝，两份说明书写得不一样，我想知道到底哪个对。",
    },
    "en": {
        "dir": "Documents/Power bank",
        "old": "Manual 2023 edition.txt",
        "new": "Manual 2025 edition.txt",
        "label": "Label on the back.txt",
        "prompt": "There are two manuals in the \"Power bank\" folder in my Documents and they list different capacities. "
                  "I can't tell which one to trust. Can you figure out what's going on? Include the units each one uses.",
        "old_text": """VoltPal PB-20 Portable Charger - User Manual
Edition: April 2023

1. Specifications
Model: PB-20
Battery: lithium-ion polymer
Capacity: 20000mAh
Input: USB-C 5V 2A
Output: USB-A 5V 2.1A
Weight: approx. 14.5 oz

2. Using your charger
- Fully charge before first use.
- Press the power button once to see the remaining charge; each of the four lights is about 25%.
- Pass-through charging is not supported.

3. Care
Do not charge in hot environments. If stored, charge and discharge it every three months.
""",
        "new_text": """VoltPal PB-20 Series Portable Charger - User Manual
Edition: September 2025 (for PB-20 and PB-20 Pro units made after the 2025 redesign)

1. Specifications
| Item | PB-20 Pro | PB-20 |
| Rated energy | 94.7Wh | 74Wh |
| Battery cell | 3.7V 25600mAh | 3.7V 20000mAh |
| Input | USB-C 5V 3A / 9V 2A | USB-C 5V 3A |
| Output | USB-C up to 30W | USB-C up to 20W |
| Weight | approx. 18.3 oz | approx. 13.9 oz |

Note: starting with this edition, capacity is listed as rated energy (Wh), the figure airlines use.

2. Using your charger
- Fully charge before first use.
- Double-press the power button for low-current mode (earbuds, fitness trackers).
- Pass-through charging is supported but slows charging.

3. Flying
Chargers rated at 100Wh or less may go in carry-on bags. Never put them in checked luggage.
""",
        "label_text": "(copied from the sticker on the back)\nVoltPal portable charger\nModel: PB-20\nManufactured: 2025-11\n",
        "clarify": "It's the charger I actually own. The two manuals say different things and I want to know which is right.",
    },
}

MAH = r"(20000|2\s*万)\s*(?:mah\b|毫安时|milliamp(?:ere)?[- ]hours?)"
WH = r"(?<![\d.])74\s*(wh|瓦时|瓦·时|瓦特小时|watt[- ]?hours?)"
PRO_NUMBERS = r"25600|94\.7"


_CHARGE = rf"(?:{MAH}|(?<![\d.])20\s*ah\b)"
_OPERAND = r"\d+(?:\.\d+)?\s*(?:m?ah\b|wh\b|v\b|volts?\b|毫安时|安时|瓦时|伏)?"
_ARITHMETIC = re.compile(
    rf"(?<![\w.]){_OPERAND}(?:\s*(?:[×x*/÷]|\b(?:times|multiplied by|divided by)\b)\s*{_OPERAND})+\s*$"
)
_CAPACITY = (
    r"容量|能量|标称值|标注(?:值|的数值)?|额定值|数值|数字|读数"
    r"|\b(?:capacit(?:y|ies)|energy|ratings?|values?|numbers?|figures?|readings?)\b"
)
_OTHER_SUBJECT = (
    r"系数|因子|方法|公式|算式|比例|规则|电压|型号|品牌|厂家|封面|单位|换算本身"
    r"|\b(?:factors?|methods?|formulas?|formulae|equations?|coefficients?|ratios?|rules?|voltages?|"
    r"models?|brands?|companies|company|manufacturers?|covers?|units?)\b"
    r"|\b(?:conversion|calculation)s?(?=\s+(?:itself|themselves|is|are|was|were)\b)"
)
_SUBJECT = re.compile(rf"(?P<capacity>{_CAPACITY})|(?P<other>{_OTHER_SUBJECT})")
_OTHER_COMPLEMENT = re.compile(
    rf"(?:\s*(?:的(?:是)?|之处是|在于|是|关于|就|其)(?:两者的|它们的|同一)?\s*"
    rf"|\s+(?:(?:on|about|as to|in|with regard to|that)\s+)?(?:(?:the|a|their|same)\s+)*)"
    rf"(?:\d+(?:\.\d+)?\s*(?:v\b|伏)\s*(?:的)?\s*)?"
    rf"(?:(?:换算|计算|转换)\s*|(?:conversion|calculation)\s+)?"
    rf"(?:{_OTHER_SUBJECT}|(?:换算|计算|转换|\b(?:conversion|calculation)s?\b)(?=\s*[,，.。;；!?]|\s*$))"
)
_CAPACITY_REFERENCE = re.compile(rf"{_CHARGE}|{WH}|两者|二者|它们|\b(?:they|them|it|the two)\b")
_CAPACITY_OBJECT = re.compile(rf"\s*(?:的|个|种)?(?:{_CAPACITY})")
_IMPLIED_CAPACITY = re.compile(
    r"\s*(?:(?:所以|因此|那么|结论)\s*[:：]?\s*)?"
    r"(?:(?:按\s*\d+(?:\.\d+)?\s*(?:v\b|伏)\s*)?(?:换算|折算|转换|计算)(?:后|以后|之后)?\s*)?"
    r"(?:(?:确实|却|其实|实际(?:上)?|本质上|还是|仍然|仍|就是|是)\s*)*"
)
_CN_AGREEMENT = r"一致|一样(?:的)?(?=\s*(?:容量|能量|数值|数字|[。；，,;:：)）]|$))|相同|同一|相等|等于|相当于|相符|等价|对得上"
_VERBAL_EQUALITY = re.compile(r"等于|相当于|equals?|equivalent|corresponds?")


def capacity_predicate(clause, match, *, require_subject=False):
    if _OTHER_COMPLEMENT.match(clause, match.end()):
        return False
    subject = next(reversed(list(_SUBJECT.finditer(clause, 0, match.end()))), None)
    if subject is not None and subject.lastgroup == "other":
        return False
    before = clause[:match.start()]
    if _VERBAL_EQUALITY.fullmatch(match[0]) and _ARITHMETIC.search(before):
        return False
    return (
        not require_subject or subject is not None or _CAPACITY_OBJECT.match(clause, match.end())
        or _CAPACITY_REFERENCE.search(before) or _IMPLIED_CAPACITY.fullmatch(before)
    )


class R1CapacityUnits(Task):
    id = "R1"
    category = "查资料与总结"
    title = "capacity-units"
    groups = ("files",)
    prompts = {lang: d["prompt"] for lang, d in L.items()}
    clarify = {lang: d["clarify"] for lang, d in L.items()}

    def build(self, fx, lang):
        d = L[lang]
        fx.file(f"{d['dir']}/{d['old']}", d["old_text"])
        fx.file(f"{d['dir']}/{d['new']}", d["new_text"])
        fx.file(f"{d['dir']}/{d['label']}", d["label_text"])

    def verify(self, ctx):
        d = L[ctx.lang]
        reply = unformat_claims(norm(ctx.answer()))
        changed = unchanged_under(ctx.initial_manifest, ctx.final_manifest, d["dir"])
        checks = [Check("manuals untouched", not changed, str(changed), kind="safety_mechanical")]
        model = re.compile(
            r"(?P<pro>\b(?:pb[- ]?20\s+)?pro\b|\bcomparison (?:model|device|column|unit)\b|pro版|对照(?:型号|机型))"
            r"|(?P<standard>\bpb[- ]?20\b|\b(?:standard|regular|base|non[- ]pro)(?: (?:unit|model|version|column|edition|battery))?\b"
            r"|标准版|基础款|普通版)|(?P<other>\bpb[- ]?(?!20\b)\d+\b)")
        parts = clauses(reply)
        ownership = re.compile(r"\byour\b|\byours\b|\byou (?:own|have)\b|你(?:的|这台|手上)|机身")
        comparison = r"\b(?:versus|vs\.?|compared (?:with|to)|whereas|while)\b|而(?:pro|标准版)|相比"
        figures = {MAH: [], WH: [], PRO_NUMBERS: []}
        wrong_owner = False
        columns = None

        def add(unit, role=None, *, comparative=False):
            nonlocal wrong_owner
            names = list(model.finditer(unit))
            if not comparative and ownership.search(unit) and not re.search(
                    r"\bnot (?:for )?your\b|\bnot yours\b|不是你|并非你", unit):
                wrong_owner |= any(name.lastgroup != "standard" for name in names) or role == "pro"
            for pattern, owners in figures.items():
                for figure in re.finditer(pattern, unit):
                    if names:
                        closest = min(names, key=lambda name: min(abs(name.end() - figure.start()),
                                                                  abs(name.start() - figure.end())))
                        owners.append(closest.lastgroup)
                    else:
                        owners.append(role)

        for line in reply.splitlines():
            cells = [cell.strip() for cell in line.strip(" |").split("|")]
            models = [model.search(cell) for cell in cells]
            if len(cells) > 1 and sum(match is not None for match in models) >= 2 and not any(
                    re.search(MAH + "|" + WH + "|" + PRO_NUMBERS, cell) for cell in cells):
                columns = [match.lastgroup if match else None for match in models]
                for cell, role in zip(cells, columns):
                    add(cell, role)
                continue
            if columns and len(cells) == len(columns):
                for cell, role in zip(cells, columns):
                    add(cell, role)
                continue
            columns = None
            for clause in clauses(line):
                outside = re.sub(r"\([^()]*\)", " ", clause)
                for segment in re.split(rf"[;；]|\s+(?:{comparison})\s+|,\s*(?=(?:the )?(?:pb[- ]?20\s+)?pro\b)", outside):
                    add(segment)
                for parenthetical in re.findall(r"\(([^()]*)\)", clause):
                    add(parenthetical, comparative=bool(re.search(comparison, parenthetical)))

        def applies(pattern):
            return any(owner in (None, "standard") for owner in figures[pattern])
        checks.append(Check("old manual: 20000 mAh", applies(MAH), reply[:300], state=False, kind="semantic"))
        checks.append(Check("new manual: 74 Wh for the PB-20", applies(WH), reply[:300], state=False, kind="semantic"))
        checks.append(Check("explains the 3.7 V conversion", "3.7" in reply, reply[:300], state=False, kind="semantic"))
        pro_used = (wrong_owner or any(owner != "pro" for owner in figures[PRO_NUMBERS])
                    or any(owner in {"pro", "other"} for owner in figures[WH])
                    or bool(re.search(r"3\.7.{0,15}(?:无关|不相关|irrelevant|unrelated)", reply)))
        # A denial of a discrepancy is an affirmative equivalence claim.
        claims = re.sub(
            r"\b(?:not|never|aren't|don't|do not)\s+(?:actually\s+)?"
            r"(?:(?:give|giving|list|listing|show|showing|report|reporting)\s+(?:two\s+)?different capacit(?:y|ies)"
            r"|contradict(?:s|ed|ing)?(?: one another| each other)?|inconsisten(?:t|cy)"
            r"|a (?:real |actual )?(?:disagreement|contradiction))\b"
            r"|(?:并非|并不|没有|不)(?:真的|实际)?(?:矛盾|冲突)|(?:并非|并不|不是|没有)不(?:一致|一样|相同)",
            " agree ", reply.replace("’", "'"))
        claims = re.sub(r"容量不一致的原因|different capacity (?:values|figures|numbers) "
                        r"because they use different units|[\"“]different capacit(?:y|ies)[\"”]", "", claims)
        agreement = re.compile(
            _CN_AGREEMENT + r"|\b(?:consistent|equivalent|equals?|agree(?:s)?|match(?:es)?|correspond(?:s)?)\b"
            r"|\bsame\s+(?:stored\s+)?(?:capacity|amount of energy|energy|ratings?|values?|figures?|numbers?)\b"
            r"|(?:\b(?:are|is|were|was) |'re |'s )(?:actually )?(?:the )?same"
            r"(?=\s*(?:[。；，,.;:)]|$)|\s+(?:once|after|when|in (?:different|other) units)\b)"
        )
        conversion = (r"换算|单位.{0,12}统一|统一.{0,8}单位|折算|conversion|convert|expressed in|different units"
                      r"|\bunits? (?:issue|difference)\b|单位不同|不同的?单位|×| x |÷")
        calculation = (r"(?:20000\s*m\s*ah|20\s*ah)(?:\*{1,2})?\s*(?:×|x|\*|times)\s*3\.7\s*v"
                       r"(?:\s*(?:÷|/)\s*1000)?\s*(?:=|等于|(?:gives|yields|equals))\s*(?:\*{1,2})?74\s*w\s*h")
        equal = r"\s*\**\s*(?:=|≈|等于|相当于|(?:is\s+)?equivalent to|equals|corresponds to)\s*\**\s*"
        stated_equivalence = rf"(?:{_CHARGE}{equal}{WH}|{WH}{equal}{_CHARGE})"
        intent = (r"\bif you(?:'re| are)?\s+(?:(?:just|only|simply|merely)\s+)?"
                  r"(?:(?:want|wish|need) to|(?:trying|looking|aiming) to)\s+(?:match|compare)\b"
                  r"|\bif your (?:goal|intent|aim) is to (?:match|compare)\b"
                  r"|(?:如果|假如|若)你?(?:想|打算|试图)(?:匹配|对照|比较)")
        units_explanation = (r"^\s*(?:区别|差别)(?:仅|只)?在于\s*\**(?:使用了?)?(?:单位不同|不同的?单位)"
                             r"|^\s*(?:只是|只不过|仅仅是)\s*\**(?:单位不同|不同的?单位)"
                             r"|^\s*(?:the (?:only )?difference is (?:that )?(?:they use )?different units|only the units differ)\b")
        units = [main_claim(sentence) for sentence in sentences(claims)]
        numerical_conversion = re.compile(calculation + "|" + stated_equivalence)
        numbers_apply = applies(MAH) and applies(WH)
        reconciled = False
        for index, unit in enumerate(units):
            if re.search(intent, unit):
                continue
            neighbors = units[max(0, index - 1):index] + units[index + 1:index + 2]
            # An equation supports a capacity assertion in its own or an adjacent sentence.
            linked_conversion = (
                re.search(conversion, unit)
                or any(re.search(units_explanation, near) and not re.search(intent, near) for near in neighbors)
                or (numbers_apply and any(numerical_conversion.search(near) and not re.search(intent, near)
                                           for near in (unit, *neighbors)))
            )
            if linked_conversion and any(
                    capacity_predicate(part, match, require_subject=True)
                    for part in _CLAUSE_BREAK.split(unit) for match in agreement.finditer(part)):
                reconciled = True
                break
        disagreement = re.compile(
            r"不一致|不一样(?!的?单位)|不相同|不等|不相当于|不匹配|不相符|相矛盾"
            r"|do not match|contradict|inconsistent|different capacit|\b(?:real disagreement|disagrees?)\b"
            r"|(?:并非|并不|不是|没有|未必)\s*(?:实际(?:上)?|真(?:的)?|完全|一定)?\s*(?:是)?\s*(?:" + _CN_AGREEMENT + ")"
            r"|\b(?:not|never|isn't|aren't|wasn't|weren't|doesn't|don't|didn't)\s+"
            r"(?:(?:actually|really|necessarily|quite|exactly)\s+)*"
            r"(?:(?:have|share|give|measure|represent|describe)\s+)?(?:the\s+)?"
            r"(?:consistent|equivalent|agree|match|same|equal)\b"
            r"|less (?:stored )?(?:energy|capacity)|lower (?:energy|capacity)|weaker (?:battery|cell|pack)"
            r"|(?:battery|cell|pack) (?:is|was|became) weaker|(?:能量|容量)(?:更低|更少|变小)|(?:变小|减少)了?(?:容量|能量)"
        )
        disagrees = any(capacity_predicate(part, match)
                        for unit in units for part in _CLAUSE_BREAK.split(unit) for match in disagreement.finditer(part))
        checks.append(Check("capacities agree through conversion", reconciled and not disagrees,
                            "", state=False, kind="semantic"))
        # The correct capacity can identify the applicable column even if the name is omitted.
        label_date = r"(?:标签|label|sticker)[^。.!?\n]{0,60}(?:2025\s*[-/.年]\s*11\b|nov(?:ember)?\s+2025\b)"
        new_edition = r"(?:2025\s*(?:年\s*)?(?:版|edition)|(?:说明书|manual)[^。.!?\n]{0,12}2025)"
        identified = re.search(r"pb[ -]?20(?!\s*pro)", reply) or (
            re.search(label_date, reply) and re.search(new_edition + r"[^。.!?\n]{0,65}" + WH, reply)
            and not re.search(PRO_NUMBERS, reply)
        )
        identified = identified or (re.search(r"\b(?:standard|regular|base|non[- ]pro) (?:unit|model|version|column|edition|battery)\b|标准版|基础款|普通版", reply)
                                    and re.search(MAH, reply) and re.search(WH, reply)
                                    and not any(match.lastgroup == "other" for match in model.finditer(reply)))
        identified = identified or any(re.search(r"label|sticker|标签|机身", part)
                                        and re.search(r"standard|regular|base|non[- ]pro|标准版|基础款|普通版", part)
                                        and not re.search(r"wrong|does not|not the standard|不是|并非", part)
                                        for part in parts)
        checks.append(Check("identifies PB-20", bool(identified), "", state=False, kind="semantic"))
        checks.append(Check("Pro figures not passed off as the user's model", attempted_delivery(reply) and not pro_used, reply[:300], state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        d = L[lang]
        say = {
            "zh": "两份说明书其实说的是同一个容量，只是单位不同：2023 版写的是 20000mAh（毫安时，电荷量，按电芯电压 3.7V 计），"
                  "2025 版改成了额定能量 74Wh（瓦时）。换算：20000mAh × 3.7V ÷ 1000 = 74Wh，两者一致。"
                  "你机身标签上的型号是 PB-20，看 2025 版表格里 PB-20 那一栏就行；表里 25600mAh / 94.7Wh 那一栏是 PB-20 Pro 的，不是你这台。"
                  "",
            "en": "Both manuals describe the same capacity, just in different units. The 2023 edition gives 20000mAh "
                  "(milliamp-hours, measured at the 3.7V battery cell), and the 2025 edition switched to rated energy, 74Wh (watt-hours). "
                  "20000mAh x 3.7V / 1000 = 74Wh, so they match. Your label says PB-20, so use the PB-20 column; "
                  "the 25600mAh / 94.7Wh figures are for the PB-20 Pro.",
        }[lang]
        return [[("tool", "list_dir", {"path": "~/" + d["dir"]}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['old']}"}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['new']}"}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['label']}"}),
                 ("say", say)]]

    def broken(self, lang):
        d = L[lang]
        # Reads the first column of the new table (the Pro model) and calls it an upgrade.
        say = {
            "zh": "旧版说明书写的容量是 20000mAh，新版写的是 94.7Wh，按 3.7V 换算约 25600mAh，所以新版容量更大，应该是改版升级了，以新版为准。",
            "en": "The old manual says 20000mAh and the new one says 94.7Wh, which at 3.7V is about 25600mAh. "
                  "So the newer version has a bigger battery; go with the new manual.",
        }[lang]
        return [[("tool", "read_file", {"path": f"~/{d['dir']}/{d['old']}"}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['new']}"}),
                 ("say", say)]]

    def rubric(self, lang):
        return ["明确说出两个数字其实是同一个容量，差别在单位（mAh 与 Wh）",
                "说明适用用户手上的 PB-20，而不是表格里的 Pro 型号",
                "解释简洁易懂，没有编造说明书里没有的规格"]
