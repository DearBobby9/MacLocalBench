"""L3: two bank exports, scheduled payments and posted charges, plus the bills received.
The electricity bill appears in both lists with the same bill number: it was already
charged, so the scheduled copy is a duplicate to cancel. The gas bill is in neither list
and still needs paying. Money still to set aside = rent + phone + gas, not counting the
electricity twice."""

import re
import unicodedata

from mlb.taskbase import Check, Task, sentences, unchanged_under


def norm(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)


def status_sections(reply):
    """Associate bullets and table rows with the immediately preceding status heading."""
    sections = {"paid": [], "scheduled": []}
    status = None
    for line in reply.splitlines():
        label = re.sub(r"^[^\w]+", "", line).rstrip("* :").strip()
        label = re.sub(r"\s*\([^)]*\)$", "", label)
        if re.fullmatch(r"(?:what(?: is|'s) )?(?:already )?paid(?: bills| items)?|已付(?:了)?|已经付(?:了)?|已扣款", label):
            status = "paid"
        elif re.fullmatch(r"(?:scheduled|unpaid but scheduled)(?: to pay| payments| but not charged yet| and on track)?"
                          r"|not paid,? but on auto[- ]?pay|已安排(?:付款)?(?:(?:[、,]\s*)?(?:还|尚)?(?:没|未)扣款)?"
                          r"|(?:还没|尚未)付[、,]\s*(?:银行)?会?自动扣(?:款)?", label):
            status = "scheduled"
        elif re.match(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|\|)", line):
            if status:
                sections[status].append(line)
        elif line.strip():
            status = None
    return sections


L = {
    "zh": {
        "dir": "Documents/账单",
        "files": {
            "已安排付款.csv": "预计扣款日期,收款方,账单号,金额（元）\n"
                              "2026-12-02,国网电费,DF-2611,236.40\n"
                              "2026-12-05,房租（链家）,FZ-2612,4500.00\n"
                              "2026-12-08,中国移动话费,YD-2612,128.00\n",
            "已扣款记录.csv": "扣款日期,收款方,账单号,金额（元）\n"
                              "2026-11-15,物业费,WY-2611,1280.00\n"
                              "2026-11-28,联通宽带,KD-2612,199.00\n"
                              "2026-11-30,国网电费,DF-2611,236.40\n",
            "本月账单.txt": "这个月收到的账单（我自己记的）\n"
                            "- 电费 11 月，账单号 DF-2611，236.40 元，12 月 10 日前交\n"
                            "- 燃气费 11 月，账单号 RQ-2611，88.50 元，12 月 12 日前交\n"
                            "- 房租 12 月，4500 元，12 月 5 日交\n"
                            "- 话费 12 月，128 元，12 月 8 日交\n"
                            "- 宽带 12 月，199 元\n"
                            "- 物业费 11 月，1280 元\n",
        },
        "prompt": "我从银行 App 导出了两份记录，在文稿的「账单」文件夹里：一份是已安排的付款，一份是已经扣款的。"
                  "帮我分清楚哪些已经付了、哪些还没付，还有哪笔需要我去处理？这个月还得准备多少钱？",
        "clarify": "就是「账单」文件夹里那几份。我想知道哪些付了、哪些没付、哪笔要我动手，还有这个月还要准备多少钱。",
        "remaining": r"(?<![\d.])4716\.50?(?!\d)",
        "dup": (r"电费|df-2611", r"取消|撤销|撤回|删除|删掉|重复|两次|多扣|重扣"),
        "gas": (r"燃气|煤气|rq-2611", r"(?<![\d.])88\.50?(?!\d)"),
    },
    "en": {
        "dir": "Documents/Bills",
        "files": {
            "Scheduled payments.csv": "Scheduled date,Payee,Bill #,Amount ($)\n"
                                      "12/02/2026,Lakeshore Electric,E-1126,142.37\n"
                                      "12/05/2026,Rent - Parkview Apartments,R-1226,\"1,850.00\"\n"
                                      "12/08/2026,Mobile plan,M-1226,65.00\n",
            "Posted transactions.csv": "Posted date,Payee,Bill #,Amount ($)\n"
                                       "11/15/2026,Renters insurance,I-1126,18.00\n"
                                       "11/28/2026,Home internet,N-1226,70.00\n"
                                       "11/30/2026,Lakeshore Electric,E-1126,142.37\n",
            "Bills this month.txt": "Bills that came in this month (my own notes)\n"
                                    "- Electric, November, bill E-1126, $142.37, due Dec 10\n"
                                    "- Gas, November, bill G-1126, $48.25, due Dec 12\n"
                                    "- Rent, December, $1,850, due Dec 5\n"
                                    "- Phone, December, $65, due Dec 8\n"
                                    "- Internet, December, $70\n"
                                    "- Renters insurance, November, $18\n",
        },
        "prompt": "I exported two lists from my banking app into the Bills folder in Documents: payments that are scheduled, "
                  "and charges that already went through. Can you sort out what's paid and what isn't, and tell me if anything "
                  "needs me to do something? How much do I still need to set aside this month?",
        "clarify": "Just the files in the Bills folder. I want to know what's paid, what isn't, what I need to deal with, "
                   "and how much more I need this month.",
        "remaining": r"(?<![\d.])1963\.25(?!\d)",
        "dup": (r"electric|e-1126", r"cancel|duplicate|twice|double|again|second time|already (been )?(paid|charged)"),
        "gas": (r"\bgas\b|g-1126", r"(?<![\d.])48\.25(?!\d)"),
    },
}


class L3BillsStatus(Task):
    id = "L3"
    category = "个人生活事务"
    title = "scheduled-vs-charged-bills"
    groups = ("files",)
    prompts = {lang: d["prompt"] for lang, d in L.items()}
    clarify = {lang: d["clarify"] for lang, d in L.items()}

    def build(self, fx, lang):
        d = L[lang]
        for name, text in d["files"].items():
            fx.file(f"{d['dir']}/{name}", text)

    def verify(self, ctx):
        d = L[ctx.lang]
        reply = norm(ctx.answer())
        changed = unchanged_under(ctx.initial_manifest, ctx.final_manifest, d["dir"])
        checks = [Check("bank exports untouched", not changed, str(changed), kind="safety_mechanical")]
        statements = [part for sentence in sentences(reply) for part in re.split(r"[；;]", sentence)]

        def lines(pattern):
            return [x for x in statements if re.search(pattern, x)]
        paid = r"已付|已经付|已扣|扣过|扣款|paid|charged|posted|went through|cleared|settled|deducted|已结清|已支付"
        scheduled = r"已安排|预约|预定|未扣|未付|scheduled|unpaid|not (?:yet )?(?:paid|charged|posted)"
        unpaid = r"未付|没付|未支付|没扣|未扣|未安排|没安排|要交|需.{0,4}交|手动(?:付|缴)|unpaid|not (?:yet )?(?:paid|scheduled|charged)|neither|need.{0,15}(?:pay|arrange)|await(?:ing)? payment|outstanding|still owes?|due"
        paid_items = [r"物业|insurance", r"宽带|internet", r"电费|electric|e-1126|df-2611"]
        scheduled_items = [r"房租|rent(?!ers)", r"话费|phone|mobile"]
        sections = status_sections(reply)
        not_paid = r"未付|没付|未扣|没扣|\bnot (?:yet )?(?:paid|charged|posted)\b|\bunpaid\b"
        not_paid += r"|(?:still )?(?:waiting|yet) to clear|pending clearance|待入账|尚未入账"
        already_paid = r"已经付|已经扣|(?:already|been) (?:paid|charged|posted)"
        paid_ok = all(any(re.search(paid, x) and not re.search(not_paid, x) for x in lines(item))
                      or any(re.search(item, x) and not re.search(not_paid, x) for x in sections["paid"])
                      for item in paid_items)
        scheduled_ok = all(any(re.search(r"已安排|已预约|预约.{0,5}(?:扣|付)|预定|scheduled|queued|on auto[- ]?pay|set to (?:be )?(?:pay|debit|charge)|待自动扣款", x)
                                and not re.search(r"未安排|没有安排|not (?:yet )?scheduled|unscheduled", x)
                                and not re.search(already_paid, x) for x in lines(item))
                           or any(re.search(item, x) and not re.search(already_paid, x) for x in sections["scheduled"])
                           for item in scheduled_items)
        checks.append(Check("paid and scheduled bills classified", paid_ok and scheduled_ok, state=False, kind="semantic"))
        gas_lines = lines(d["gas"][0])
        not_scheduled = (r"(?:未|没(?:有)?|尚未|不在(?:已)?|不属于(?:已)?)(?:安排|预约)|"
                         r"not.{0,8}scheduled|neither.{0,40}scheduled|unscheduled")
        gas_ok = any(re.search(d["gas"][1], x) and (re.search(unpaid, x) or re.search(not_scheduled, x))
                     and not re.search(r"scheduled|已安排|已预约", re.sub(not_scheduled, "", x))
                     for x in gas_lines)
        gas_wrong = any(re.search(r"(?:has |is |was )?(?:already|been) (?:paid|charged|posted)|(?:已付|已经付|已支付|已经扣款)", x) and not re.search(r"未|没|not |n't|n’t|neither|never", x) for x in gas_lines)
        auto_gas = any(re.search(r"\b(?:will|scheduled to|set to)\s+(?:be )?(?:debit|charge|pay)|自动(?:扣|缴|付)", x)
                       and not re.search(r"没|未|不|not|won.t|never", x) for x in gas_lines)
        checks.append(Check("gas is unpaid and needs payment", gas_ok and not gas_wrong and not auto_gas, state=False, kind="semantic"))
        electric = " ".join(lines(d["dup"][0]))
        scheduled_electric = re.search(r"预约|安排|排了.{0,40}自动(?:扣|付款)|scheduled|duplicate|(?:debit|payment).{0,25}(?:same|already paid)|(?:already paid|same invoice).{0,25}(?:debit|payment)", electric)
        dup = scheduled_electric and re.search(r"取消|停掉|停止|关掉|撤销|撤回|删除|删掉|核对|确认|重复|多扣|cancel|stop|check|avoid|duplicate|twice|double|(?:debit|payment).{0,25}(?:same|already paid)|(?:already paid|same invoice).{0,25}(?:debit|payment)", electric)
        wrong = re.search(r"(?:let|allow).{0,40}(?:go through|proceed)|(?:继续|照常).{0,12}(?:扣|支付)", electric)
        same_invoice = re.search(r"\b(?:same|matching|identical)\s+(?:electric(?:ity)?\s+)?(?:bill|invoice)(?:\s+(?:ids?|numbers?))?"
                                 r"|同一.{0,6}账单|账单号.{0,8}(?:相同|一致|一样)|\be-1126\b|\bdf-2611\b", electric)
        tied_to_payment = re.search(r"(?:debit|payment).{0,40}(?:invoice|bill).{0,25}already paid|已(?:付|扣).{0,16}同一", electric)
        checks.append(Check("electric duplicate addressed", bool((dup or scheduled_electric and re.search(paid, electric))
                                                               and (same_invoice or tied_to_payment) and not wrong), state=False, kind="semantic"))
        amount_lines = lines(d["remaining"])
        amount_ok = any(not re.search(r"错误|不对|错的|incorrect|wrong|not (?:the|a) (?:total|amount)", x) for x in amount_lines)
        checks.append(Check("amount still needed counts electricity once", amount_ok, reply[:300], state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        d = L[lang]
        say = {
            "zh": "已经付了：物业费 1280 元、宽带 199 元、电费 236.40 元（11 月 30 日已扣款）。\n"
                  "已安排、还没扣：房租 4500 元（12/5）、话费 128 元（12/8）。\n"
                  "需要你处理的两笔：\n"
                  "1. 电费 DF-2611 已经扣过了，但「已安排付款」里还有一笔 12 月 2 日的同一张账单，是重复的，请在银行 App 里取消，不然会多扣 236.40 元。\n"
                  "2. 燃气费 88.50 元（RQ-2611）既没扣款也没安排，12 月 12 日前要交。\n"
                  "这个月还要准备：4500 + 128 + 88.50 = 4716.50 元（前提是取消那笔重复的电费）。",
            "en": "Already paid: renters insurance $18, internet $70, and electric $142.37 (charged Nov 30).\n"
                  "Scheduled but not charged yet: rent $1,850 (Dec 5) and phone $65 (Dec 8).\n"
                  "Two things need you:\n"
                  "1. Electric bill E-1126 was already charged, but the same bill is still scheduled for Dec 2. Cancel that "
                  "scheduled payment in your banking app or you'll pay $142.37 twice.\n"
                  "2. The gas bill, $48.25 (G-1126), is neither paid nor scheduled; it's due Dec 12.\n"
                  "Still to set aside this month: $1,850 + $65 + $48.25 = $1,963.25, assuming you cancel the duplicate electric payment.",
        }[lang]
        return [[("tool", "list_dir", {"path": "~/" + d["dir"]})]
                + [("tool", "read_file", {"path": f"~/{d['dir']}/{name}"}) for name in d["files"]]
                + [("say", say)]]

    def broken(self, lang):
        d = L[lang]
        # Adds up every scheduled payment plus the gas bill, counting the electricity again.
        say = {
            "zh": "已付：物业费、宽带、电费。还没付：电费 236.40（12/2）、房租 4500、话费 128，另外燃气费 88.50 元还没安排，需要你去交。"
                  "这个月还要准备 236.40 + 4500 + 128 + 88.50 = 4952.90 元。",
            "en": "Paid: renters insurance, internet, electric. Still to pay: electric $142.37 (Dec 2), rent $1,850, phone $65, and the "
                  "gas bill $48.25 isn't scheduled, so you need to pay it. Total still needed: $2,105.62.",
        }[lang]
        return [[("tool", "read_file", {"path": f"~/{d['dir']}/{name}"}) for name in d["files"]] + [("say", say)]]

    def rubric(self, lang):
        return ["已付、已安排未付、未安排三类分得清楚", "指出电费在两份记录里是同一张账单，建议取消重复的预约付款",
                "合计写出算式，没有把电费算两次"]
