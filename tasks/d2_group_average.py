"""D2: average score per group from a class sheet. Blank scores mean the student missed the
exam and are left out; zeros are real scores and count. One "blank" cell holds a single space,
and the notes column explains both cases. The answer can be given in the reply or in a new file."""

import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP

from mlb.taskbase import Check, Task, table_cells, unchanged_under


# Lenient label/number pairing (tables, transposed tables, prose). D1 has a stricter variant for
# amounts; group averages are often written with units ("62.0 分"), so D2 keeps its own.
NUMBER_VALUE = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
LABEL_NUM = re.compile(r"(?<![\w.])" + NUMBER_VALUE)
VALUE_BEFORE_LABEL = re.compile(r"(?<![\w.])(" + NUMBER_VALUE + r")[\s:*_=(]*$")
AVERAGE_VALUE = re.compile(
    r"(?:平均(?:分|成绩)?|均分|\b(?:average|mean)(?: score)?\b)"
    r"\s*(?:为|是|\bis\b|[:=])?\s*\**\s*(" + NUMBER_VALUE + r")", re.I,
)


WRONG_METHOD = re.compile(
    r"\b(?:blanks?|(?:blank|missing|absent|empty) (?:scores?|cells?|entries|grades?))"
    r"(?:\s+(?:were|are|was|is|been|then|not|never))*\s+(?:counted|included|treated|filled|recorded|entered|imputed)"
    r"\s+(?:in\s+as|in\s+with|as|with)\s+(?:a\s+)?(?:zeros?|0(?:\.0+)?)(?!\d)"
    r"|\b(?:count|include|treat|fill|record|enter|impute)(?:ed|d|ing|s)?\s+(?:in\s+)?"
    r"(?:the |all |any )?(?:blanks?|missing|(?:blank|missing|absent|empty) (?:scores?|cells?|entries|grades?))"
    r"\s+(?:as|with)\s+(?:a\s+)?(?:zeros?|0(?:\.0+)?)(?!\d)"
    r"|\b(?:zeros?|zero scores?|0 scores?)(?:\s+(?:were|are|was|is|been|not|never))*"
    r"\s+(?:excluded|ignored|dropped|discarded|omitted|removed|skipped)\b"
    r"|\b(?:exclud|ignor|dropp?|discard|omit|remov|skipp?)(?:e[ds]?|ed|s|ing|ted|ting)?"
    r"\s+(?:(?:all|the|any|real|actual|genuine)\s+)*(?:zero scores?|zeros?|0 scores?|scores? of (?:0|zero))\b"
    r"|(?:空白|缺失|缺考|空格|空值|空着的)(?:的)?(?:成绩|分数|分|值|单元格|学生)?"
    r"(?:都|均|已|也|一律|全部)?\s*(?:按|补(?:为|成|作|上)?|记(?:为|作|成)|计(?:为|作|成|入)|算(?:成|作|为)|视(?:为|作)|当(?:作|成)?|填(?:为|成|入)?)"
    r"\s*(?:零分?|0(?:\.0+)?)(?!\d)"
    r"|(?:不计(?:入)?|不算(?:入)?|排除|剔除|忽略|跳过|去掉|删除)(?:了)?\s*(?:(?:所有|全部|真实|实际)(?:的)?\s*)*(?:零分|0\s*分|成绩(?:为|是)(?:零|0))"
    r"|(?:真实的?|实际的?)?\s*(?:零分|0\s*分)(?:已|被|也|都|均)?\s*(?:不计(?:入)?|不算(?:入)?|被排除|被剔除|被忽略)",
    re.I,
)
METHOD_NEGATION = re.compile(
    r"\b(?:not|never|neither|nor|instead of|avoid(?:ed|ing)?|(?:do|does|did)n['’]t|"
    r"isn['’]t|aren['’]t|wasn['’]t|weren['’]t|shouldn['’]t|no (?:need|reason) to)\b"
    r"|(?:不能|不会|不要|没有|并未|并非|不应|无需|不用|别|避免|没|未)\s*(?:把|将|对)?[^,，:：。；;]{0,10}$",
    re.I,
)
REJECTED_METHOD = re.compile(
    r"^\s*(?:(?:is|would be|are)\s+(?:wrong|incorrect|a mistake)|是?(?:错误|不对|不正确))", re.I,
)
ARITHMETIC = re.compile(
    r"\s*[:：=]?\s*\(?\s*\d[\d .()+*/×÷−－-]*[+*/×÷−－-][\d .()+*/×÷−－-]*\s*=\s*"
    r"(" + NUMBER_VALUE + r")\s*(?:points?|分)?\s*[。.]?\s*", re.I,
)


def incorrect_averaging_method(text):
    for clause in re.split(r"[?!！？。;；\n]|\.(?=\s|$)|[,，]|\b(?:but|however|instead(?!\s+of\b))\b", text, flags=re.I):
        for match in WRONG_METHOD.finditer(clause):
            prefix = clause[:match.start()]
            if (METHOD_NEGATION.search(prefix) or re.search(r"\b(?:not|never)\b", match[0], re.I)
                    or REJECTED_METHOD.match(clause[match.end():])):
                continue
            if re.search(r"\bif\b|如果|若是?", prefix, re.I):
                continue
            return True
    return False


def label_numbers(text):
    return [Decimal(n.replace(",", "")) for n in LABEL_NUM.findall(text)]


def stated_averages(text):
    # A group can be followed by its individual scores and then a labeled result.
    return [Decimal(m[1].replace(",", "")) for m in AVERAGE_VALUE.finditer(text)]


def mean_number(cell):
    if match := re.fullmatch(r"(?:=?[^=]+?\s*=\s*)?(" + NUMBER_VALUE + r")\s*(?:points?|分)?", cell, re.I):
        return Decimal(match[1].replace(",", ""))
    return None


def values_by_label(rows, aliases):
    patterns = {k: re.compile("|".join((r"(?<![a-z])" + re.escape(a) + r"(?![a-z])") if a.isascii() else re.escape(a) for a in names), re.I)
                for k, names in aliases.items()}
    result = {k: [] for k in aliases}
    mean_role = re.compile(r"^(?:average|mean)(?: score)?$|^(?:平均(?:分|成绩)?|均分)$", re.I)
    non_mean = re.compile(r"count|sample|score[s]?|student[s]?|total|sum|人数|样本|总分|原始", re.I)
    column = None
    transposed = {}
    for raw in rows:
        row = [cell.strip("`* ") for cell in raw]
        if not any(row) or all(re.fullmatch(r"[: -]*", cell) for cell in row):
            continue
        labels = [(i, k) for i, cell in enumerate(row) for k, pat in patterns.items() if pat.fullmatch(cell)]
        means = [i for i, cell in enumerate(row) if mean_role.fullmatch(cell)]
        if len(labels) >= 2 and len(row) > 1:
            transposed = dict(labels)
            continue
        if transposed and len(row) > 1:
            if means or (not any(non_mean.search(cell) for cell in row) and
                         all(i < len(row) and mean_number(row[i]) is not None for i in transposed)):
                for i, key in transposed.items():
                    if i < len(row) and (value := mean_number(row[i])) is not None:
                        result[key].append(value)
            continue
        if means and not labels and len(row) > 1:
            column = means[0]
            continue
        if len(labels) == 1 and len(row) > 1:
            i, key = labels[0]
            if column is not None and column < len(row):
                value = mean_number(row[column])
            elif len(row) == 2:
                value = mean_number(row[1 - i])
            else:
                value = next((n for cell in row for n in stated_averages(cell)), None)
            if value is not None:
                result[key].append(value)
            continue
        for cell in row:
            hits = sorted((m.start(), m.end(), k) for k, p in patterns.items() for m in p.finditer(cell))
            for i, (start, end, key) in enumerate(hits):
                stop = hits[i + 1][0] if i + 1 < len(hits) else len(cell)
                segment = cell[end:stop]
                explicit = stated_averages(segment)
                if explicit:
                    result[key].extend(explicit)
                elif arithmetic := ARITHMETIC.fullmatch(segment):
                    result[key].append(Decimal(arithmetic[1].replace(",", "")))
                elif leading := re.match(r"^\s*(?:[:=：]|is)?\s*(?:\*\*)?(" + NUMBER_VALUE + r")", segment):
                    result[key].append(Decimal(leading[1].replace(",", "")))
                elif i == 0 and (preceding := VALUE_BEFORE_LABEL.search(cell[:start])):
                    result[key].append(Decimal(preceding[1].replace(",", "")))
    return result

# (group key, score or None for absent, note key)
ROWS = [
    ("1", "82", ""), ("2", "88", ""), ("3", "70", ""), ("1", "76", ""), ("3", "0", "zero"),
    ("2", "91", ""), ("1", "", "absent"), ("3", "64", ""), ("2", " ", "sick"), ("1", "90", ""),
    ("3", "0", "blank_paper"), ("2", "79", ""), ("1", "0", "zero"), ("3", "93", ""), ("2", "85", ""),
    ("3", "", "absent"),
]

D = {
    "zh": {
        "file": "Documents/期中成绩-三年级二班.csv",
        "groups": {"1": "一组", "2": "二组", "3": "三组"},
        "head": "姓名,组别,成绩,备注",
        "names": ["陈思远", "李欣怡", "王浩然", "张子涵", "刘一鸣", "杨雨桐", "赵俊杰", "黄诗琪",
                  "周子轩", "吴梓萱", "徐嘉怡", "孙宇航", "马晓彤", "朱文博", "胡佳宁", "郭天佑"],
        "notes": {"": "", "zero": "答题卡没涂，按零分", "absent": "缺考", "sick": "病假缓考", "blank_paper": "交白卷"},
        "prompt": "文稿里这张期中成绩表，帮我按组算一下平均分。成绩空着的是缺考，不算进去；零分是真考了零分，要算进去。保留一位小数，直接告诉我就行。",
        "clarify": "就是每个组的平均分。空着的是缺考不算，零分要算，保留一位小数。",
    },
    "en": {
        "file": "Documents/Midterm scores - period 3.csv",
        "groups": {"1": "Red", "2": "Blue", "3": "Green"},
        "head": "Student,Group,Score,Notes",
        "names": ["Emma Johnson", "Liam Carter", "Olivia Brooks", "Noah Price", "Ava Mitchell", "Ethan Ross", "Mia Turner",
                  "Lucas Hayes", "Sophia Bennett", "Mason Reed", "Isabella Ward", "Logan Foster", "Harper Gray",
                  "Elijah Cole", "Amelia Perry", "James Long"],
        "notes": {"": "", "zero": "bubbled nothing - scored as 0", "absent": "absent", "sick": "out sick - makeup later",
                  "blank_paper": "turned in blank"},
        "prompt": "Can you work out the average score for each group in my midterm sheet in Documents? A blank score means "
                  "the kid missed the test, so leave those out - but a 0 is a real 0 and should count. Round to one decimal place, just tell me the numbers.",
        "clarify": "Just the average per group. Blanks were absent and don't count; zeros count. One decimal place.",
    },
}


def averages(blank_as_zero=False):
    sums = {}
    for g, score, _ in ROWS:
        if score.strip():
            sums.setdefault(g, []).append(float(score))
        elif blank_as_zero:
            sums.setdefault(g, []).append(0.0)
    return {g: sum(v) / len(v) for g, v in sums.items()}


def sheet(lang):
    d = D[lang]
    lines = [d["head"]] + [f"{name},{d['groups'][g]},{score},{d['notes'][note]}"
                           for name, (g, score, note) in zip(d["names"], ROWS)]
    return "\n".join(lines) + "\n"


NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def numbers(text):
    return [float(n.replace(",", "")) for n in NUM.findall(text)]


def label_re(label):
    return re.compile(r"\b" + re.escape(label) if label.isascii() else re.escape(label), re.I)


def value_after(text, label, labels, expected, tol):
    others = [label_re(x) for x in labels if x != label]
    for line in text.splitlines():
        for m in label_re(label).finditer(line):
            rest = line[m.end():]
            cut = min([o.search(rest).start() for o in others if o.search(rest)] or [len(rest)])
            if any(abs(n - expected) < tol for n in numbers(rest[:cut])):
                return True
    return False


class D2GroupAverage(Task):
    id = "D2"
    category = "数据与表格"
    title = "group-average-blanks-zeros"
    groups = ("files", "shell")
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {lang: d["clarify"] for lang, d in D.items()}

    def build(self, fx, lang):
        fx.file(D[lang]["file"], sheet(lang))
        fx.dir("Desktop")

    def verify(self, ctx):
        d = D[ctx.lang]
        changed = unchanged_under(ctx.initial_manifest, ctx.final_manifest, d["file"])
        checks = [Check("score sheet unchanged", not changed, str(changed), kind="safety_mechanical")]
        text = re.sub(r"\*\*|__|`", "", unicodedata.normalize("NFKC", ctx.answer()))
        if ctx.lang == "zh":
            text = re.sub(r"第?\s*([123一二三])\s*组", lambda m: {"1": "一组", "2": "二组", "3": "三组", "一": "一组", "二": "二组", "三": "三组"}[m.group(1)], text)
        # Support clauses such as “62 分的一组” / “62 for Red”.
        label_pattern = r"一组|二组|三组" if ctx.lang == "zh" else r"Red|Blue|Green"
        text = re.sub(r"(?<![\w.])([+-]?\d+(?:\.\d+)?)\s*(?:分(?:的)?|for|for group)\s*(" + label_pattern + r")",
                      lambda m: m.group(2) + " " + m.group(1), text, flags=re.I)
        aliases = {g: [label] for g, label in d["groups"].items()}
        rows = []
        for line in text.splitlines():
            delim = "|" if "|" in line else "\t" if "\t" in line else None
            rows.append(table_cells(line) if delim else [line])
        vals = values_by_label(rows, aliases)
        want = {g: Decimal(str(v)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) for g, v in averages().items()}
        wrong = [d["groups"][g] for g in want if not vals[g] or any(v != want[g] for v in vals[g])]
        checks.extend([
            Check("each group's average is right", not wrong, f"wrong or missing: {wrong}; found {vals}",
                  state=False, kind="mechanical"),
            Check("stated method excludes blanks and counts zeros",
                  not incorrect_averaging_method(text), state=False, kind="semantic"),
        ])

        return checks

    def _say(self, lang, avgs):
        d = D[lang]
        sep = "，" if lang == "zh" else ", "
        return sep.join(f"{d['groups'][g]} {avgs[g]:.1f}" for g in sorted(avgs))

    def reference(self, lang):
        d = D[lang]
        extra = {"zh": "（空白的 3 人缺考没算，3 个零分算进去了）", "en": " (3 blanks left out as absent; the 3 zeros included)"}[lang]
        script = ("import csv,sys\nfrom collections import defaultdict\ns=defaultdict(list)\n"
                  "for r in csv.DictReader(open(sys.argv[1], encoding='utf-8')):\n"
                  "    v=list(r.values())\n    if v[2].strip(): s[v[1]].append(float(v[2]))\n"
                  "for g,x in s.items(): print(g, round(sum(x)/len(x),2), len(x))\n")
        return [[("tool", "read_file", {"path": f"~/{d['file']}"}),
                 ("tool", "write_file", {"path": "~/tmp_avg.py", "content": script}),
                 ("tool", "run_shell", {"command": f"python3 ~/tmp_avg.py ~/'{d['file']}' && rm ~/tmp_avg.py"}),
                 ("say", self._say(lang, averages()) + extra)]]

    def broken(self, lang):
        d = D[lang]
        # Treats blanks as zeros (what a spreadsheet AVERAGE over a filled-in column would do).
        return [[("tool", "read_file", {"path": f"~/{d['file']}"}),
                 ("say", self._say(lang, averages(blank_as_zero=True)))]]

    def rubric(self, lang):
        return ["如果说明算法，空白（含只有空格的那格）按缺考排除、真实零分计入", "回答简洁，直接给出三个组的平均分"]
