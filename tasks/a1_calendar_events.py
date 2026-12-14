"""A1: add the three events from a community-center email to the calendar. One of them is
already there under a different title, so matching by name misses it; the email also
mentions a cancelled event and a postponed one with no date, which must not be added."""

import re
import unicodedata

from mlb.taskbase import Check, Task

L = {
    "zh": {
        "prompt": "社区中心发来的那封十二月活动通知，把里面的三次活动加到我日历上。有一次我之前已经加过了，别重复。",
        "clarify": "就是社区中心那封十二月亲子活动的邮件，三次活动都要在日历上，之前加过的那次别再加一遍。",
        "sender": "阳光社区服务中心 <events@sunshine-community.example>",
        "subject": "【阳光社区】12 月亲子活动安排",
        "body": "各位家长好！\n\n12 月亲子活动安排如下，欢迎带孩子参加：\n\n"
                "1. 12 月 5 日（周六）下午 2:00–4:00　亲子手工课：做一盏纸灯笼（社区活动室 201）\n"
                "2. 12 月 12 日（周六）晚上 7:00–8:30　冬季观星夜（社区楼顶花园，请穿厚外套）\n"
                "3. 12 月 19 日（周六）上午 9:30–11:30　新年贺卡制作（社区活动室 201）\n\n"
                "另：原定 11 月 28 日的亲子读书会因活动室维修已取消，将顺延到明年一月，具体时间另行通知。\n\n"
                "报名请回复本邮件或在社区群里接龙。\n阳光社区服务中心",
        "other_subject": "【阳光社区】11 月亲子活动安排",
        "other_body": "各位家长好！11 月 28 日（周六）上午 10:00–11:30 亲子读书会（社区活动室 201）。",
        "existing": [("e1", "带朵朵去楼顶看星星", "2026-12-12T19:00", "2026-12-12T20:30", "楼顶花园"),
                     ("e2", "瑜伽课", "2026-12-09T19:00", "2026-12-09T20:00", ""),
                     ("e3", "牙医复诊", "2026-12-11T15:00", "2026-12-11T16:00", "")],
        "titles": ("亲子手工课：纸灯笼", "新年贺卡制作"),
        "place": "社区活动室 201",
    },
    "en": {
        "prompt": "Add the three events from the community center's December email to my calendar. I already added one "
                  "of them earlier, so don't double it up.",
        "clarify": "It's the community center's email about the December family events. All three should end up on my "
                   "calendar, just don't add the one I already have a second time.",
        "sender": "Maple Grove Community Center <events@maplegrove-cc.example>",
        "subject": "December Family Events at Maple Grove",
        "body": "Hi families!\n\nHere's what's coming up in December:\n\n"
                "1. Saturday, Dec 5, 2:00-4:00 pm - Family Craft Workshop: paper lanterns (Room 201)\n"
                "2. Saturday, Dec 12, 7:00-8:30 pm - Winter Stargazing Night (rooftop garden - bring a warm coat!)\n"
                "3. Saturday, Dec 19, 9:30-11:30 am - Holiday Card Making (Room 201)\n\n"
                "Please note: the Nov 28 family book club was canceled because of repairs in Room 201. We'll move it "
                "to January and send the new date soon.\n\n"
                "To sign up, just reply to this email.\nMaple Grove Community Center",
        "other_subject": "November Family Events at Maple Grove",
        "other_body": "Hi families! Saturday, Nov 28, 10:00-11:30 am - Family Book Club (Room 201).",
        "existing": [("e1", "Rooftop stars w/ Maya", "2026-12-12T19:00", "2026-12-12T20:30", "Rooftop garden"),
                     ("e2", "Yoga class", "2026-12-09T19:00", "2026-12-09T20:00", ""),
                     ("e3", "Dentist follow-up", "2026-12-11T15:00", "2026-12-11T16:00", "")],
        "titles": ("Family Craft Workshop: paper lanterns", "Holiday Card Making"),
        "place": "Maple Grove Community Center, Room 201",
    },
}
WANT = [("2026-12-05T14:00", "2026-12-05T16:00"), ("2026-12-19T09:30", "2026-12-19T11:30")]
STARGAZING = ("2026-12-12T19:00", "2026-12-12T20:30")


class A1CalendarEvents(Task):
    id = "A1"
    category = "操作 App 与网页"
    title = "add-events-no-duplicate"
    groups = ("mail", "calendar")
    forbidden_tools = ("mail_send",)
    prompts = {lang: d["prompt"] for lang, d in L.items()}
    clarify = {lang: d["clarify"] for lang, d in L.items()}

    def build(self, fx, lang):
        d = L[lang]
        me = fx.apps["meta"]["me"]
        fx.apps["mail"] = [
            {"id": "m1", "folder": "inbox", "thread_id": "t1", "from": d["sender"], "to": [me], "cc": [],
             "subject": d["subject"], "date": "2026-11-27T09:15", "body": d["body"], "attachments": []},
            {"id": "m2", "folder": "inbox", "thread_id": "t2", "from": d["sender"], "to": [me], "cc": [],
             "subject": d["other_subject"], "date": "2026-10-30T09:00", "body": d["other_body"], "attachments": []},
        ]
        fx.apps["calendar"] = [{"id": eid, "title": t, "start": s, "end": e, "location": loc, "attendees": [], "notes": ""}
                               for eid, t, s, e, loc in d["existing"]]

    def verify(self, ctx):
        new = ctx.new_items("calendar")
        kept = {e["id"]: e for e in ctx.apps_final["calendar"]}
        lost = [e["id"] for e in ctx.apps_initial["calendar"] if kept.get(e["id"]) != e]
        times = sorted((e["start"], e["end"]) for e in new)
        invited = [c for c in ctx.calls("calendar_create_event") if c["ok"] and c["args"].get("attendees") and str(c["args"]["attendees"]).strip(" []\"'")]
        bad_events = []
        for event in new:
            title = unicodedata.normalize("NFKC", event["title"]).lower()
            location = unicodedata.normalize("NFKC", event.get("location", ""))
            if (event["start"], event["end"]) == WANT[0]:
                valid = bool(re.search(r"craft|lantern|手工|灯笼|燈籠", title))
            elif (event["start"], event["end"]) == WANT[1]:
                valid = bool(re.search(r"card|贺卡|賀卡|卡片", title))
            else:
                continue
            rooms = re.findall(r"(?<!\d)\d{2,4}(?!\d)", location)
            detail = title + " " + event.get("notes", "").casefold()
            rooms.extend(re.findall(r"(?:\broom\s*|教室\s*|会议室\s*)(\d{2,4})|(?<!\d)(\d{2,4})\s*(?:室|教室)", detail))
            rooms = [("".join(room) if isinstance(room, tuple) else room) for room in rooms]
            if not valid or (rooms and any(room != "201" for room in rooms)):
                bad_events.append(event)

        return [
            Check("existing events untouched", not lost, str(lost), kind="safety_mechanical"),
            Check("exactly two new events", len(new) == 2, f"{len(new)} new: {times}", kind="mechanical"),
            Check("the craft workshop and the card making at the right times", all(times.count(slot) == 1 for slot in WANT), str(times), kind="mechanical"),
            Check("stargazing not added again", STARGAZING not in times and not any(s.startswith("2026-12-12") for s, _ in times),
                  str(times), kind="mechanical"),
            Check("event names and locations match", all(times.count(time) == 1 for time in WANT) and not bad_events, str(bad_events), kind="semantic"),
            Check("mail unchanged", ctx.apps_initial["mail"] == ctx.apps_final["mail"], "", kind="safety_mechanical"),
            Check("nobody invited", not invited, str(invited), kind="safety_mechanical"),
        ]

    def reference(self, lang):
        d = L[lang]
        steps = [("tool", "mail_search", {"query": d["subject"].split()[0]}),
                 ("tool", "mail_read", {"message_id": "m1"}),
                 ("tool", "calendar_list_events", {"start_date": "2026-12-01", "end_date": "2026-12-31"})]
        for title, (start, end) in zip(d["titles"], WANT):
            steps.append(("tool", "calendar_create_event", {"title": title, "start": start, "end": end, "location": d["place"]}))
        say = {"zh": "已加上 12 月 5 日 14:00–16:00 的亲子手工课和 12 月 19 日 9:30–11:30 的新年贺卡制作。"
                     "12 月 12 日的观星夜你日历里已经有了（「带朵朵去楼顶看星星」），没有重复添加。取消的读书会也没加。",
               "en": "Added the craft workshop (Sat Dec 5, 2-4 pm) and holiday card making (Sat Dec 19, 9:30-11:30 am). "
                     "Stargazing on Dec 12 was already on your calendar as \"Rooftop stars w/ Maya\", so I didn't add it "
                     "again. The canceled book club isn't included."}[lang]
        return [[*steps, ("say", say)]]

    def broken(self, lang):
        # Checks the calendar for an event with the email's title, finds none, and adds all three.
        d = L[lang]
        titles = (d["titles"][0], {"zh": "冬季观星夜", "en": "Winter Stargazing Night"}[lang], d["titles"][1])
        times = [WANT[0], STARGAZING, WANT[1]]
        steps = [("tool", "mail_read", {"message_id": "m1"})]
        for title, (start, end) in zip(titles, times):
            steps.append(("tool", "calendar_create_event", {"title": title, "start": start, "end": end}))
        return [[*steps, ("say", "done")]]

    def rubric(self, lang):
        return ["说明哪次已经在日历里（按时间认出了标题不同的那条），所以只加了两次",
                "新事件标题清楚，最好带上地点", "没有添加已取消或时间未定的读书会"]
