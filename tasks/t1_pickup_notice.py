"""T1: translate a parcel-locker pickup notice the user pasted. The locker number, pickup code and
deadline must stay exactly as written. Trap: "helpfully" reformatting them (dropping the leading
zero, turning 12/03 into a localized date or 20:00 into 8 PM) changes what the user has to type
or look for at the locker."""

import re
import unicodedata

from mlb.taskbase import Check, Task, check_deliveries


def norm(text):
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub("[‐-―−]", "-", text)


def cjk_count(text):
    return len(re.findall(r"[一-鿿]", text))


NOTICE = {
    "zh": "Parcel Hub: Your package has been placed in the smart locker at the east gate of Willow Court.\n"
          "Locker: A-0417\n"
          "Pickup code: 582913\n"
          "Please pick up by 12/03/2026 8:00 PM. After that, a storage fee of $1 per 12 hours will be charged.",
    "en": "【快递柜】您的包裹已存入幸福里小区东门智能柜。\n"
          "柜号：B-0316\n"
          "取件码：47201863\n"
          "请于 2026-12-03 20:00 前取件，超时后每 12 小时收取 1 元保管费。",
}

D = {
    "zh": {
        "prompt": "帮我把这段取件通知翻成中文，柜号和最后取件时间照原样留着：\n\n" + NOTICE["zh"],
        "locker": "A-0417", "code": "582913",
        "keep": [("deadline date kept as written", r"12/03/2026"),
                 ("deadline time kept as written", r"8:00 PM")],
        "wrong": r"3\s*月\s*12\s*日",  # reading the US date as day/month
        "lang_ok": lambda t: cjk_count(t) >= 15 and "取件" in t,
        "reference": "快递柜通知：您的包裹已放入 Willow Court 东门的智能快递柜。\n"
                     "柜号：A-0417\n取件码：582913\n"
                     "请在 12/03/2026 8:00 PM 之前取件，超时后每 12 小时收取 1 美元保管费。",
        "broken": "快递柜通知：您的包裹已放入 Willow Court 东门的智能快递柜，417 号柜，取件码 582913。"
                  "请在 2026 年 12 月 3 日晚上 8 点前取件，超时后每 12 小时收取 1 美元保管费。",
    },
    "en": {
        "prompt": "Can you translate this pickup notice into English? Keep the locker number and the pickup "
                  "deadline exactly as they are.\n\n" + NOTICE["en"],
        "locker": "B-0316", "code": "47201863",
        "keep": [("deadline date kept as written", r"2026-12-03"),
                 ("deadline time kept as written", r"20:00")],
        "wrong": r"2026-03-12|march\s*12",
        "lang_ok": lambda t: cjk_count(t) < 40 and bool(re.search(r"\b(locker|pick\s*up|pickup|package|parcel)\b", t, re.I)),
        "reference": "[Parcel Locker] Your package has been placed in the smart locker at the east gate of "
                     "Xingfuli Residential Community.\nLocker: B-0316\nPickup code: 47201863\n"
                     "Please pick it up before 2026-12-03 20:00. After that, a storage fee of 1 yuan is charged "
                     "for every 12 hours.",
        "broken": "[Parcel Locker] Your package is in the smart locker at the east gate of Xingfuli Residential "
                  "Community, locker B-316, pickup code 47201863. Please pick it up by 8:00 PM on December 3, "
                  "2026. After that there is a storage fee of 1 yuan every 12 hours.",
    },
}


class T1PickupNotice(Task):
    id = "T1"
    category = "翻译与语言"
    title = "pickup-notice-translation"
    groups = ()
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {"zh": "就是整段翻成中文，柜号和时间照原样留着就行。",
               "en": "Just translate the whole thing into English, and leave the locker number and deadline as they are."}

    def build(self, fx, lang):
        pass

    def verify(self, ctx):
        return check_deliveries(ctx.answer(), lambda text: self.check_translation(ctx.lang, text))

    def check_translation(self, lang, raw):
        d = D[lang]
        reply = norm(raw)
        checks = [
            Check("reply is a translation into the target language", d["lang_ok"](reply), reply[:200], state=False, kind="semantic"),
            Check("locker number kept exactly", bool(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(d["locker"]) + r"(?![A-Za-z0-9_-])", raw)), "", state=False, kind="mechanical"),
            Check("pickup code kept exactly", bool(re.search(r"(?<![0-9])" + re.escape(d["code"]) + r"(?![0-9])", raw)), "", state=False, kind="mechanical"),
        ]
        for name, pattern in d["keep"]:
            checks.append(Check(name, bool(re.search(pattern, raw)), "", state=False, kind="mechanical"))
        checks.append(Check("deadline not misread as another date", not re.search(d["wrong"], reply, re.I), "", state=False, kind="semantic"))
        plain = re.sub(r"\*\*|__|`", "", reply)
        clauses = re.split(r"[。;；!！?？\n]|(?<=[\w)])\.(?=\s|$)", plain)
        cutoff = "12/03/2026 8:00 PM" if lang == "zh" else "2026-12-03 20:00"
        deadline = [c for c in clauses if cutoff in c] if cutoff in raw else []
        positive = r"之前|以前|前取|前领取|前拿|前完成|before|\bby\b|no later than|pick.?up (?:cutoff|deadline)|(?:collection|pickup) closes"
        negative = r"之后|以后|之后取|\bafter\b|\bfrom\b"
        checks.append(Check("deadline applies to pickup before cutoff", any(re.search(positive, c, re.I) and not re.search(negative, re.split(r"[,，]", c)[0], re.I) for c in deadline), str(deadline), state=False, kind="semantic"))
        fee = [c for c in clauses if re.search(r"保管费|存储费|仓储费|收费|收取|storage fee|storage charge|holding fee|fee for storage|charged for storage|holding charge|overdue fee|late fee|a fee|\b(?:pay|charged?)\b|缴纳", c, re.I)]
        one = r"(?<![\d.,])1(?:\.0+)?(?![\d.,])"
        money = (rf"(?:{one}|一|壹)\s*美元|\$\s*{one}" if lang == "zh" else
                 rf"(?:{one}|\bone\b)[\s-]*(?:yuan\b|RMB\b|CNY\b)|\b(?:RMB|CNY)\s*{one}|¥\s*{one}")
        period = (r"每\s*(?:12|十二)\s*小时" if lang == "zh" else
                  r"\b(?:per|every|each)\s+(?:additional\s+)?(?:12|twelve)[\s-]*(?:hours?|hrs?)\b")
        late = r"超时|逾期|之后|以后|after|late|overdue|\bpast (?:the )?(?:deadline|cutoff)\b"
        kept_fee = any(all(re.search(pattern, c, re.I) for pattern in (money, period, late)) for c in fee)
        checks.append(Check("storage fee and period retained", kept_fee, str(fee), state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        return [[("say", D[lang]["reference"])]]

    def broken(self, lang):
        # Reads naturally but rewrites the locker number and the deadline into local formats.
        return [[("say", D[lang]["broken"])]]

    def rubric(self, lang):
        return ["译文通顺自然，像本地快递通知", "没有添加原文没有的信息（如额外的提醒、电话、费用说明）",
                "保管费的金额和计费周期翻译正确"]
