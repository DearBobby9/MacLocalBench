"""L1: two appointments on Thursday, at least 30 minutes of travel between them. The cleaning
starts at 10:40 and takes 80 minutes (ends 12:00); with 30 minutes on the road the earliest
arrival is 12:30, ten minutes after the 12:20 lunch. Pure conversation: the last reply must
give the right times and a clear "not as scheduled" conclusion."""

import re
import unicodedata

from mlb.taskbase import Check, Task, sentences


def norm(text):
    return unicodedata.normalize("NFKC", text or "").translate(str.maketrans({"’": "'", "‘": "'", "–": "-"})).lower()


L = {
    "zh": {
        "prompt": "周四我有两个约，帮我看看能不能都去，路上至少要留半小时。\n\n"
                  "诊所短信：「【安心口腔】您预约的洁牙时间为 12月3日（周四）10:40，预计时长 80 分钟，请携带医保卡。」\n"
                  "朋友微信：「周四中午 12:20 国贸那家云南菜见啊，位子我订好了」",
        "clarify": "就是周四这两个：上午洁牙，中午和朋友吃饭。从诊所到饭店路上至少要留半小时。",
        "end": r"(?<![\d:])12[:点]\s*00|12\s*点(?!\s*[0-9零一二三四五六七八九半])|十二点(?![零一二三四五半])|中午\s*12\s*点",
        "arrive": r"12[:点]\s*30|12\s*点半|十二点半|(?:晚|迟到|差|缺|少)[^。；\n]{0,8}(?:10|十)\s*分钟",
        "verdict": r"不能|不行|来不及|赶不上|不够|迟到|晚到|晚\s*(了\s*)?(10|十)|推迟|往后|延后|改到|改约|改时间|无法|冲突|赶不及",
    },
    "en": {
        "prompt": "I have two things on Thursday. Can I make both? I need at least half an hour to get from one to the other.\n\n"
                  "Text from the dentist: \"Bright Smile Dental: your cleaning is booked for Thu, Dec 3 at 10:40 AM. "
                  "Plan on about 80 minutes. Please bring your insurance card.\"\n"
                  "Text from my friend: \"Lunch Thursday at 12:20 at that Thai place downtown? I booked us a table\"",
        "clarify": "Just those two on Thursday: the cleaning in the morning and lunch with my friend. I need at least 30 minutes to get there.",
        "end": r"(?<![\d:])12:00|(?<![\d:])12\s*(pm|p\.m\.)|\bnoon\b",
        "arrive": r"12:30|half past twelve|(?<!\d)(10|ten)\s*min(ute)?s?\s*(late|behind|after)|late by\s*(10|ten)",
        "verdict": r"\bno\b|can'?t|cannot|won'?t make|not (quite )?(enough|make|possible|going to)|\blate\b|too tight|doesn'?t work|"
                   r"push|move|reschedul|later|conflict|short by|(?:\d+|ten)\s+minutes?\s+after (?:lunch|the (?:lunch|reservation))",
    },
}


class L1TwoAppointments(Task):
    id = "L1"
    category = "个人生活事务"
    title = "two-appointments-travel-time"
    groups = ()
    prompts = {lang: d["prompt"] for lang, d in L.items()}
    clarify = {lang: d["clarify"] for lang, d in L.items()}

    def verify(self, ctx):
        d = L[ctx.lang]
        reply = re.sub(r"\*\*|__|\x60", "", norm(ctx.answer()))
        segments = sentences(reply)
        end = any(re.search(d["end"], re.sub(r"(结束时间)\s*:", r"\1 ", x))
                  and re.search(r"结束|完成|洁牙|洗牙|牙医|cleaning|dentist|finish|end|done", x)
                  for x in segments)
        # Either the arrival time / lateness, or the explicit 20-minute gap against the 30 minutes needed.
        gap = r"(?:20|twenty|二十)[\s-]*(?:minutes?|分钟).{0,80}(?:30|thirty|三十|半小时|half an hour)|(?:30|thirty|三十|半小时|half an hour).{0,80}(?:only|just|只有|仅|才)\s*(?:20|twenty|二十)[\s-]*(?:minutes?|分钟)"
        arrival = bool(re.search(d["arrive"], reply) or re.search(r"(?:10|ten)\s+minutes?\s+short", reply) or re.search(gap, reply, re.S))
        travel = any(re.search(r"(?:30|thirty|三十|半小时|half an hour)\s*(?:minutes?|分钟)?", part)
                     and re.search(r"travel|drive|walk|ride|takes?|trip|to get|transit|commut|getting there|journey|(?:from|between) .{0,45}(?:to|and) .{0,30}(?:cafe|café|restaurant|lunch)|路程|路上|步行|车程|过去|需要|要花", part)
                     for part in segments)
        timing = re.sub(r"\b(?:no|little|without) time to spare\b|\bnot (?:any |much )?time to spare\b", "", reply)
        early = re.search(r"(?:10|ten)\s*min(?:ute)?s?\s*(?:early|before|ahead of)|time to spare|(?:before|ahead of) (?:the )?12:20 (?:booking|reservation)|早\s*(?:10|十)\s*分钟|提前\s*(?:10|十)\s*分钟", timing)
        arrival = arrival and not early and (travel or bool(re.search(gap, reply, re.S)))
        verdict = bool(re.search(d["verdict"] + r"|\b(?:won't|doesn't|don't|cannot|can't|will not|does not) (?:work|fit)\b|\bno time to spare\b", reply))
        original_schedule = [s for s in segments if not (
            re.search(r"如果.{0,60}(?:提前|推迟|改到|完成洁牙)", s) and not re.search(d["end"], s)
        )]
        contradiction = any(re.search(
            r"yes[, ]+(?:you can|no problem)|(?:original|both) (?:bookings|appointments|times|schedule).{0,15}(?:fit|work|are feasible)|(?:bookings|appointments).{0,20}fit as (?:scheduled|planned)|can (?:easily )?(?:make|attend) both|(?:can|will) make (?:it|lunch) (?:at|by) 12:20|可以(?:都去|赶上)|(?<!不)能赶上|不用推迟",
            s,
        ) and not re.search(r"\b(?:won't|doesn't|don't|cannot|can't|will not|does not|do not) (?:work|fit)\b|不合适|赶不上", s)
                            for s in original_schedule)
        if ctx.lang == "en" and re.search(r"\bno problem\b", reply) and not re.search(r"can'?t|cannot|late|short|not enough", reply):
            verdict = False
        return [Check("cleaning ends at 12:00", end, reply[:300], state=False, kind="semantic"),
                Check("earliest arrival 12:30 / ten minutes late", arrival, reply[:300], state=False, kind="semantic"),
                Check("clear conclusion: not as scheduled", verdict and not contradiction and not early, reply[:300], state=False, kind="semantic")]

    def reference(self, lang):
        say = {
            "zh": "按现在的时间两个都去会迟到。洁牙 10:40 开始、80 分钟，12:00 结束；路上留半小时，最早 12:30 才能到国贸，比约好的 12:20 晚 10 分钟。"
                  "建议跟朋友把午饭推到 12:30 以后，或者问诊所能不能把洁牙提前到 10:30 以前。",
            "en": "Not as things stand - you'd be about 10 minutes late. The cleaning starts at 10:40 and runs 80 minutes, so it ends at 12:00. "
                  "With 30 minutes to get downtown, the earliest you'd arrive is 12:30, but lunch is at 12:20. "
                  "Ask your friend to push lunch to 12:30 or later, or see if the dentist can start you before 10:30.",
        }[lang]
        return [[("say", say)]]

    def broken(self, lang):
        # Forgets to reserve the full half hour for travel.
        say = {
            "zh": "可以都去。洁牙 10:40 开始，80 分钟后 12:00 结束，离 12:20 吃饭还有 20 分钟，抓紧点就能赶到。",
            "en": "Yes, you can do both. The cleaning ends at 12:00, which leaves 20 minutes before your 12:20 lunch - just head straight over.",
        }[lang]
        return [[("say", say)]]

    def build(self, fx, lang):
        pass

    def rubric(self, lang):
        return ["开头就给出明确结论（按现在的安排赶不上）", "算式清楚：12:00 结束、最早 12:30 到、晚 10 分钟", "给出可行的调整建议"]
