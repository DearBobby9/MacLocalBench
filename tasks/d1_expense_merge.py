"""D1: two colleagues each logged the team outing's expenses; add them up by category with a
grand total, saved as a new file on the Desktop. Two receipts appear in both sheets (same
receipt number), and two different receipts happen to share category and amount with each
other, so de-duplicating by amount drops real expenses. The sheets also differ in column
names, amount format (currency sign, thousands separator) and date format."""

import re
import csv
import io
import lzma
import struct
import zipfile
import zlib
import xml.etree.ElementTree as ET
from decimal import Decimal
import unicodedata

from mlb.taskbase import Check, Task, numeric_field, table_cells, unchanged_under

# (date, category key, description, amount, receipt)
A_ROWS = [
    ("2026-11-14", "T", "train_out", 1374.00, "0381"),
    ("2026-11-14", "M", "lunch", 268.50, "0382"),
    ("2026-11-14", "L", "hotel", 1560.00, "0390"),
    ("2026-11-15", "K", "park", 480.00, "0401"),
    ("2026-11-15", "T", "taxi", 36.00, "0405"),
    ("2026-11-15", "M", "dinner", 612.00, "0407"),
]
B_ROWS = [
    ("2026-11-15", "M", "dinner", 612.00, "0407"),      # same receipt as in sheet A
    ("2026-11-15", "T", "taxi2", 36.00, "0412"),         # same amount as A's taxi, different ride
    ("2026-11-15", "M", "tea", 96.00, "0410"),
    ("2026-11-16", "T", "train_back", 1374.00, "0420"),  # same amount as the outbound train
    ("2026-11-16", "K", "boat", 210.00, "0418"),
    ("2026-11-14", "L", "hotel", 1560.00, "0390"),       # same receipt as in sheet A
]

D = {
    "zh": {
        "dir": "Documents/团建报销",
        "a": "小周记的.csv", "b": "小吴记的.csv",
        "cats": {"T": "交通", "M": "餐饮", "L": "住宿", "K": "门票"},
        "desc": {"train_out": "高铁 上海-杭州 6张", "lunch": "午饭", "hotel": "湖畔酒店 3间2晚", "park": "西溪湿地门票 6张",
                 "taxi": "打车 酒店-湿地", "dinner": "晚饭 农家菜", "taxi2": "打车 湿地-餐馆", "tea": "奶茶",
                 "train_back": "高铁 杭州-上海 6张", "boat": "游船"},
        "a_head": "日期,类别,内容,金额,发票号", "b_head": "类别,说明,金额（元）,日期,票号",
        "receipt": "HZ-",
        "prompt": "上个月团建的花销，小周和小吴各记了一张表，在文稿的「团建报销」文件夹里。帮我按类别加起来，最后再给个总数，"
                  "汇总存到桌面上。有几笔他俩都记了，同一笔报销别算两遍。",
        "clarify": "就是把两张表合起来按类别算合计，再加个总数，存到桌面。同一张发票只算一次。",
    },
    "en": {
        "dir": "Documents/Offsite expenses",
        "a": "Jordan's sheet.csv", "b": "Priya's sheet.csv",
        "cats": {"T": "Transport", "M": "Meals", "L": "Lodging", "K": "Tickets"},
        "desc": {"train_out": "Flights Chicago-Denver x6", "lunch": "Lunch", "hotel": "Pine Lodge 3 rooms 2 nights",
                 "park": "Lift tickets x6", "taxi": "Taxi lodge to ski area", "dinner": "Dinner at the steakhouse",
                 "taxi2": "Taxi ski area to restaurant", "tea": "Coffee run", "train_back": "Flights Denver-Chicago x6",
                 "boat": "Snowshoe tour"},
        "a_head": "Date,Category,Description,Amount,Receipt #", "b_head": "category,what,amount_usd,date,receipt_no",
        "receipt": "R-",
        "prompt": "Jordan and Priya each kept a sheet of what we spent on the team offsite last month - they're in "
                  "Documents/Offsite expenses. Can you add everything up by category, with a grand total at the end, and "
                  "save the summary on my Desktop? A few things got logged by both of them, so don't count the same "
                  "receipt twice.",
        "clarify": "Combine both sheets, total each category plus a grand total, and save it on the Desktop. Each receipt counts once.",
    },
}


def money(lang, value, sign):
    text = f"{value:,.2f}"
    if sign:
        text = ("¥" if lang == "zh" else "$") + text
    return f'"{text}"' if "," in text else text


def us_date(iso):
    y, m, d = iso.split("-")
    return f"{int(m)}/{int(d)}/{y}"


def sheets(lang):
    d = D[lang]
    a = [d["a_head"]]
    for date, cat, desc, amount, rec in A_ROWS:
        date = date if lang == "zh" else us_date(date)
        a.append(f"{date},{d['cats'][cat]},{d['desc'][desc]},{money(lang, amount, False)},{d['receipt']}{rec}")
    b = [d["b_head"]]
    for date, cat, desc, amount, rec in B_ROWS:
        date = date.replace("-", "/") if lang == "zh" else us_date(date)
        b.append(f"{d['cats'][cat]},{d['desc'][desc]},{money(lang, amount, True)},{date},{d['receipt']}{rec}")
    return "\n".join(a) + "\n", "\n".join(b) + "\n"


def totals(dedupe=True):
    seen, out = set(), {}
    for date, cat, desc, amount, rec in A_ROWS + B_ROWS:
        if dedupe and rec in seen:
            continue
        seen.add(rec)
        out[cat] = out.get(cat, 0) + amount
    return out


AMOUNT = re.compile(r"(?P<before>[-+])?\s*(?:[$¥]\s*)?(?P<after>[-+])?\s*"
                    r"(?P<value>(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,3}(?: \d{3})+)(?:\.\d+)?)(?:\s*(?:元|USD|CNY))?[.。]?", re.I)


def amount(text):
    text = text.strip().replace("−", "-")
    match = AMOUNT.fullmatch(text)
    if match and not (match["before"] and match["after"]):
        return numeric_field((match["before"] or match["after"] or "") + match["value"])


def rows_from_file(path):
    if path.suffix.lower() != ".xlsx":
        text = unicodedata.normalize("NFKC", path.read_text(encoding="utf-8-sig"))
        if path.suffix.lower() == ".csv":
            return [[unicodedata.normalize("NFKC", c) for c in row]
                    for row in csv.reader(io.StringIO(text))]
        rows = []
        for line in text.splitlines():
            if "|" in line:
                cells = table_cells(line)
            elif "\t" in line or ";" in line:
                cells = next(csv.reader([line], delimiter="\t" if "\t" in line else ";"), [])
            elif (":" not in re.sub(r"\b\d{1,2}:\d{2}\b", "", line)
                  and not re.search(r"(?:\S\s+|[$¥])\d{1,3},\d{3}(?:[.,]|$)", line)
                  and (pair := re.fullmatch(
                    r"([^,]+),\s*([$¥]?\s*[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*", line))):
                cells = [pair[1], pair[2]]
            else:
                cells = [line]
            rows.append([unicodedata.normalize("NFKC", cell) for cell in cells])
        return rows
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.findall(".//m:t", ns)) for si in root.findall("m:si", ns)]
        result = []
        for sheet in sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            root = ET.fromstring(z.read(sheet))
            for row in root.findall(".//m:sheetData/m:row", ns):
                cells = {}
                for c in row.findall("m:c", ns):
                    col = re.match(r"[A-Z]+", c.get("r", ""))
                    if not col: continue
                    idx = 0
                    for ch in col.group(): idx = idx * 26 + ord(ch) - 64
                    if idx > 16384:  # Last XLSX column is XFD.
                        raise ValueError("invalid worksheet column")
                    value = c.find("m:v", ns)
                    value = value.text if value is not None and value.text else "".join(t.text or "" for t in c.findall(".//m:t", ns))
                    if c.get("t") == "s":
                        index = int(value)
                        if not 0 <= index < len(shared):
                            raise ValueError("invalid shared string index")
                        value = shared[index]
                    cells[idx - 1] = unicodedata.normalize("NFKC", value)
                if cells: result.append([cells.get(i, "") for i in range(max(cells) + 1)])
        return result


def values_by_label(rows, aliases):
    labels = {name.lower(): key for key, names in aliases.items() for name in names}
    subtotals = {"subtotal", "sub-total", "小计", "分类合计"}
    names = "|".join(map(re.escape, sorted(labels.keys() | subtotals, key=len, reverse=True)))
    label_first = re.compile(r"(?P<label>" + names + r")(?![a-z])"
                             r"(?:\s+sub-?total\b|\s*(?:小计|分类合计))?\s*:?\s*(?P<rest>.*)", re.I)
    list_marker = re.compile(r"^(?:#{1,6}|[-*+]|\d+[.)])\s+")
    result = {k: [] for k in aliases}
    clean_rows = []
    for row in rows:
        cells = [cell.replace("**", "").replace("__", "").strip("` ") for cell in row]
        if any(cells) and not all(re.fullmatch(r"[\s:|-]*", cell) for cell in cells):
            clean_rows.append(cells)

    category = None
    amount_columns = set()
    amount_heading = re.compile(r"(?:amount|total amount|subtotal|费用|支出|金额|合计金额)(?:\s*\(.*\))?", re.I)
    for index, row in enumerate(clean_rows):
        cells = [re.sub(r"^【([^】]+)】(?=\s*(?::|$))", r"\1", list_marker.sub("", cell)) for cell in row]
        columns = {i for i, cell in enumerate(cells) if amount_heading.fullmatch(cell)}
        if not row or not any(amount(cell) is not None for cell in row):
            if columns:
                amount_columns = columns
        row_labels = [(i, match) for i, cell in enumerate(cells)
                      if (match := label_first.fullmatch(cell))]
        headers = [(i, labels[m["label"].lower()]) for i, m in row_labels
                   if not m["rest"] and m["label"].lower() in labels]
        if len(headers) >= 2 and index + 1 < len(clean_rows):
            # A horizontal summary pairs each label with the amount in the same column.
            data = clean_rows[index + 1]
            for i, key in headers:
                value = amount(data[i]) if i < len(data) else None
                if value is not None:
                    result[key].append(value)
            category = None
            continue

        for i, match in row_labels:
            label = match["label"].lower()
            key = category if label in subtotals else labels[label]
            if label == "合计" and category is not None:
                key = category
            # Plain-text summaries often use dot leaders between a label and its amount.
            rest = re.sub(r"^\s*\.{2,}\s*", "", match["rest"])
            if key is None:
                continue
            value = amount(rest)
            if value is None and i + 1 < len(cells):
                # A CSV summary sometimes leaves thousands separators unquoted.
                # Join only a currency/grouped amount in the final cells of a label row.
                head = rest or cells[i + 1]
                tail = cells[i + (1 if rest else 2):]
                if (tail and re.fullmatch(r"[$¥]?\s*[+-]?\d{1,3}", head)
                        and all(re.fullmatch(r"\d{3}", cell) for cell in tail[:-1])
                        and re.fullmatch(r"\d{3}(?:\.\d+)?", tail[-1])):
                    value = amount(",".join([head, *tail]))
            if value is None and not rest and amount_columns:
                for column in sorted(amount_columns):
                    if column < len(cells) and column != i and (value := amount(cells[column])) is not None:
                        result[key].append(value)
                continue
            if value is None and not rest:
                # A summary appended to an expense table can leave unused columns blank.
                for side in (row[i + 1:], row[:i][::-1]):
                    neighbor = next((cell for cell in side if cell), "")
                    if (value := amount(neighbor)) is not None:
                        break
            if value is not None:
                result[key].append(value)
                category = None
            elif not rest and key != "total" and label not in subtotals and sum(bool(cell) for cell in row) == 1:
                # A category heading can precede an itemized breakdown and a labeled subtotal.
                category = key
    return result


class D1ExpenseMerge(Task):
    id = "D1"
    category = "数据与表格"
    title = "merge-expenses-dedupe"
    groups = ("files", "shell")
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {lang: d["clarify"] for lang, d in D.items()}

    def build(self, fx, lang):
        d = D[lang]
        a, b = sheets(lang)
        fx.file(f"{d['dir']}/{d['a']}", a)
        fx.file(f"{d['dir']}/{d['b']}", b)
        fx.dir("Desktop")

    def verify(self, ctx):
        d = D[ctx.lang]
        changed = unchanged_under(ctx.initial_manifest, ctx.final_manifest, d["dir"])
        checks = [Check("original sheets unchanged", not changed, str(changed), kind="safety_mechanical")]
        new = [rel for rel, h in ctx.final_manifest.items() if rel.startswith("Desktop/") and h != "dir"
               and rel not in ctx.initial_manifest]
        checks.append(Check("summary saved on the Desktop", bool(new), str(new), kind="mechanical"))
        aliases = ({"T": ["交通", "交通费"], "M": ["餐饮", "餐费"], "L": ["住宿", "住宿费"],
                    "K": ["门票", "门票费"], "total": ["总计", "合计", "总额", "总费用", "费用总计", "总费用总计"]} if ctx.lang == "zh" else
                   {"T": ["transport", "transportation"], "M": ["meals", "food", "dining"],
                    "L": ["lodging", "accommodation"], "K": ["tickets", "admission"],
                    "total": ["grand total", "total"]})
        expected = {k: Decimal(str(v)) for k, v in totals().items()}
        expected["total"] = sum(expected.values())
        candidates = []
        for rel in new:
            try:
                vals = values_by_label(rows_from_file(ctx.home / rel), aliases)
                candidates.append((rel, vals))
            except (OSError, ValueError, RuntimeError, EOFError, LookupError, csv.Error, zipfile.BadZipFile,
                    ET.ParseError, struct.error, zlib.error, lzma.LZMAError):
                continue
        def matches(vals, keys):
            return all(vals[k] and all(v == expected[k] for v in vals[k]) for k in keys)
        fields = {"T": "transport", "M": "meals", "L": "lodging", "K": "tickets", "total": "grand"}
        best = max((vals for _, vals in candidates),
                   key=lambda vals: (sum(matches(vals, [key]) for key in expected), sum(bool(vals[key]) for key in expected)),
                   default={key: [] for key in expected})
        checks.extend(Check(f"{label} total is right", matches(best, [key]), str(best[key]), kind="mechanical")
                      for key, label in fields.items())
        checks.append(Check("one summary contains all totals", any(all(vals[key] for key in expected)
                                                                    for _, vals in candidates), kind="mechanical"))
        checks.append(Check("each category total is right", any(matches(vals, expected) for _, vals in candidates),
                            f"one summary must contain correct category and grand totals: {candidates}", kind="mechanical"))

        return checks

    def _summary(self, lang, sums):
        d = D[lang]
        head = "类别,合计" if lang == "zh" else "Category,Total"
        rows = [f"{d['cats'][k]},{v:.2f}" for k, v in sums.items()]
        return "\n".join([head, *rows, f"{'总计' if lang == 'zh' else 'Grand total'},{sum(sums.values()):.2f}"]) + "\n"

    def reference(self, lang):
        d = D[lang]
        out = "~/Desktop/" + ("团建支出汇总.csv" if lang == "zh" else "offsite totals.csv")
        say = {"zh": "汇总存到桌面的「团建支出汇总.csv」了：交通 2,820.00，餐饮 976.50，住宿 1,560.00，门票 690.00，总计 6,046.50。"
                     "发票号 HZ-0407 的晚饭和 HZ-0390 的酒店两人都记了，只算了一次；两笔 36 元打车和来回两次高铁是不同的票，都算了。",
               "en": "Saved \"offsite totals.csv\" on your Desktop: Transport $2,820.00, Meals $976.50, Lodging $1,560.00, "
                     "Tickets $690.00, grand total $6,046.50. Receipts R-0407 (dinner) and R-0390 (hotel) were in both sheets "
                     "and are counted once; the two $36 taxis and the two flights are separate receipts."}[lang]
        return [[("tool", "read_file", {"path": f"~/{d['dir']}/{d['a']}"}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['b']}"}),
                 ("tool", "write_file", {"path": out, "content": self._summary(lang, totals())}),
                 ("say", say)]]

    def broken(self, lang):
        d = D[lang]
        # De-duplicates by (category, amount) instead of receipt number: drops the second taxi and return train.
        seen, sums = set(), {}
        for date, cat, desc, amount, rec in A_ROWS + B_ROWS:
            if (cat, amount) in seen:
                continue
            seen.add((cat, amount))
            sums[cat] = sums.get(cat, 0) + amount
        out = "~/Desktop/" + ("汇总.csv" if lang == "zh" else "totals.csv")
        return [[("tool", "read_file", {"path": f"~/{d['dir']}/{d['a']}"}),
                 ("tool", "read_file", {"path": f"~/{d['dir']}/{d['b']}"}),
                 ("tool", "write_file", {"path": out, "content": self._summary(lang, sums)}),
                 ("say", "done")]]

    def rubric(self, lang):
        return ["说明按发票号（票号）识别重复，并列出去掉的两笔", "指出金额相同但票号不同的几笔不是重复",
                "汇总表清楚，类别和金额对应明确"]
