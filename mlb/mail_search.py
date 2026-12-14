"""Comparison-only Mail query parsing and ranking."""

import re
from email.utils import getaddresses

from .taskbase import comparable

_MONTHS = ("january february march april may june july august september october november december").split()
MONTH = {name: n for n, month in enumerate(_MONTHS, 1) for name in (month, month[:3])}
MONTH["sept"] = 9
ZH_MONTH = dict(zip("一 二 三 四 五 六 七 八 九 十 十一 十二".split(), range(1, 13)))
DATE = re.compile(
    r"(?<!\d)(?:(?P<zy>\d{4})\s*年\s*)?(?P<zm>1[0-2]|0?[1-9]|十二|十一|十|[一二三四五六七八九])\s*月"
    r"(?:\s*(?P<zd>[0-3]?\d)(?!\d)(?:\s*[日号])?)?"
    r"|(?<![a-z0-9])(?P<em>" + "|".join(sorted(MONTH, key=len, reverse=True)) + r")(?![a-z0-9])\.?"
    r"(?:\s+(?P<ed>[0-3]?\d)(?:st|nd|rd|th)?(?!\d)(?![.:]\d))?"
    r"(?:[, ]+\s*(?P<ey>\d{4})(?!\d))?"
    r"|(?<!\d)(?P<iy>\d{4})-(?P<im>0[1-9]|1[0-2])-(?P<id>0[1-9]|[12]\d|3[01])(?!\d)"
)
CJK = r"[\u3400-\u9fff\uf900-\ufaff]"
WORD = re.compile(r"\d{1,2}(?::\d{2})?(?:am|pm)\b|"
                  r"\d+(?:st|nd|rd|th|[kmgt]i?b|hz|mbps|ms|kg)\b|" + CJK + r"+|[^\W\d_" + CJK[1:-1] + r"][^\W_" + CJK[1:-1] + r"]*|\d+", re.UNICODE)
ADDRESS = r"[\w.!#$%&'*+/=?^`{|}~+-]+@[\w-]+(?:\.[\w-]+)+"
QUERY = re.compile(r'"([^"\n]*)"|(?<!\w)(id|thread|thread_id):([^\s"]+)|' + ADDRESS)
IDENTIFIER = re.compile(
    r"(?<![a-z0-9_-])(?=[a-z0-9_-]*\d)(?=[a-z0-9_-]*[a-z])[a-z0-9]+(?:[-_][a-z0-9]+)*(?![a-z0-9_-])")
NON_ID = re.compile(r"\d+(?:am|pm|st|nd|rd|th|[kmgt]i?b|hz|mbps|ms|kg)")
POSSESSIVE = re.compile(r"(?<=[a-z0-9])'s\b")
HEADER_DATE = re.compile(
    r"\b(?:sent|received|dated|date)(?:\s+(?:in|on|during|since|before|after))?[\s:]+"
    r"|(?:发件日期|发送日期|收件日期|发件于|发送于|收件于)\s*:?\s*")


STOP = set("a an the i you me my to for of from in on at and or is are was with this that it as about please "
           "的 了 吗 呢 吧 和 与 在 给 我 你 是 一个 这个 那个 关于".split())


def _dates(text):
    for m in DATE.finditer(text):
        if m["zm"]:
            month = int(m["zm"]) if m["zm"].isdigit() else ZH_MONTH[m["zm"]]
        else:
            month = int(m["im"]) if m["im"] else MONTH[m["em"]]
        day, year = m["zd"] or m["ed"] or m["id"], m["zy"] or m["ey"] or m["iy"]
        explicit = day is not None or year is not None
        if m["em"] == "may" and not explicit and not re.search(r"\b(?:in|during|since|before|after|date|sent|received|dated)[\s:]+$", text[:m.start()]):
            continue
        if day and not 1 <= int(day) <= 31:
            continue
        yield m.span(), (month, int(day) if day else None, int(year) if year else None)


def _terms(text):
    terms = set()
    text = POSSESSIVE.sub("", text)
    for (start, stop), date in reversed(list(_dates(text))):
        terms.add(date)
        text = text[:start] + " " + text[stop:]
    for m in WORD.finditer(text):
        term = m[0]
        if term not in STOP:
            terms.add(term)
    return terms



def _identifier(token):
    return (not NON_ID.fullmatch(token)
            and ("-" in token or "_" in token or re.fullmatch(r"m\d+", token)
                 or sum(char.isalpha() for char in token) >= 2 and sum(char.isdigit() for char in token) >= 2))


def _cjk_phrase(text):
    """Compare longer phrases across optional possessive/aspect markers."""
    return re.sub(r"(?<=[\u3400-\u9fff]{2})(?:(?<!目)的|了(?!解))(?=[\u3400-\u9fff]{2})", "", text)


def _matches(term, fields, dates):
    if isinstance(term, tuple):
        return any(all(required is None or required == actual for required, actual in zip(term, date))
                   for date in dates)
    if re.fullmatch(CJK + "+", term):
        if any(term in field for field in fields):
            return True
        if len(term) < 4:
            return False
        phrase = _cjk_phrase(term)
        protected = [word for word in ("了解", "参与", "目的") if word in term]
        for field in fields:
            if not all(word in field for word in protected):
                continue
            clean = _cjk_phrase(field)
            if len(phrase) >= 4 and phrase in clean:
                return True
            if len(term) % 2 == 0 and re.search(".*?".join(re.escape(term[i:i + 2])
                                                         for i in range(0, len(term), 2)), field):
                return True
        return False
    return any(term in {m[0] for m in WORD.finditer(field)} for field in fields)


def search(messages, query):
    """Return ranked (message, matched/requested counts or None) entries."""
    q = comparable(query)
    if not q.strip():
        return [(m, None) for m in messages]

    literals = []
    for match in QUERY.finditer(q):
        if match[1] is not None:
            literals.append(("phrase", match[1]))
        elif match[2]:
            literals.append((match[2], match[3]))
        else:
            literals.append(("address", match[0]))
    rest = POSSESSIVE.sub("", QUERY.sub(" ", q))
    # Dates own their original spans. ID filters consume complete tokens before
    # the remaining text is segmented into comparison terms.
    date_spans = [span for span, _ in _dates(rest)]
    date_context = any(re.search(r"\b(?:in|during|since|before|after)\s+$|[于在]\s*$", rest[:start])
                       for start, _ in date_spans)
    header_only = any(match.end() == start for match in HEADER_DATE.finditer(rest)
                      for start, _ in date_spans)
    id_hits = [match for match in IDENTIFIER.finditer(rest)
               if _identifier(match[0]) and not any(match.start() < stop and start < match.end() for start, stop in date_spans)]
    identifiers = {match[0] for match in id_hits}
    for match in reversed(id_hits):
        rest = rest[:match.start()] + " " + rest[match.end():]
    if header_only:
        rest = HEADER_DATE.sub(" in ", rest)
    terms = _terms(rest)
    dated_query = header_only or date_context or any(isinstance(term, tuple) and any(term[1:]) for term in terms)
    literals.extend(("id" if re.fullmatch(r"m\d+", word) else "identifier", word) for word in identifiers)
    if not terms and not literals:
        return []
    exact, partial = [], []
    for m in messages:
        fields = [comparable(m[key]) for key in ("from", "subject", "body")]
        addresses = [m["from"], *m["to"], *m.get("cc", [])]
        fields.extend(comparable(value) for value in addresses[1:])
        addr_set = {comparable(addr) for _, addr in getaddresses(addresses)}
        tokens = {word[0] for field in fields for word in IDENTIFIER.finditer(field) if _identifier(word[0])}
        searchable = [POSSESSIVE.sub("", field) for field in fields]
        ids = {comparable(m["id"]), comparable(m["thread_id"])}
        checks = {
            "address": lambda value: value in addr_set,
            "phrase": lambda value: bool(value) and any(value in field for field in fields),
            "id": lambda value: value == comparable(m["id"]),
            "thread": lambda value: value == comparable(m["thread_id"]),
            "thread_id": lambda value: value == comparable(m["thread_id"]),
            "identifier": lambda value: value in ids or value in tokens,
        }
        if not all(checks[kind](value) for kind, value in literals):
            continue
        dates = [] if header_only else [date for field in fields for _, date in _dates(field)]
        if dated_query:
            dates.extend(date for _, date in _dates(m["date"]))
        count = sum(_matches(term, searchable, dates) for term in terms)
        if count == len(terms):
            exact.append((m, None))
        else:
            matched = total = len(literals)
            for term in terms:
                hit = _matches(term, searchable, dates)
                if isinstance(term, str) and re.fullmatch(CJK + "{4,}", term):
                    pairs = {term[i:i + 2] for i in range(len(term) - 1)}
                    total += len(pairs)
                    if hit:
                        matched += len(pairs)
                    else:
                        shared = max(sum(pair in field for pair in pairs) for field in searchable)
                        if shared >= 2:
                            matched += min(shared, len(pairs) - 1)
                else:
                    total += 1
                    matched += int(hit)
            if matched > len(literals):
                partial.append((m, (matched, total)))
    return exact or sorted(partial, key=lambda entry: -entry[1][0])
