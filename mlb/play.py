"""Interactive play: an outside agent (e.g. a strong model calibrating a task) acts as the
assistant through exactly the same tools, one step per command.

Each step replays the whole session from the fixture, so no process has to stay alive.

  python -m mlb play new <TASK> <zh|en> [--session NAME] [--synthetic-home]
  python -m mlb play tool <SESSION> <tool_name> '<json args>'
  python -m mlb play say <SESSION> '<message to the user>'     # ends your turn
  python -m mlb play show <SESSION>
"""

import json
import shutil
import sys
from datetime import datetime

from . import RUNS
from .harness import SYSTEM, run_episode
from .home import home_session
from .models import PlayModel
from .tools import SCHEMAS

PLAY = RUNS / "play"


def _load(session):
    path = PLAY / session / "plan.json"
    if not path.exists():
        sys.exit(f"no session {session!r}; start one with: python -m mlb play new <TASK> <zh|en>")
    return json.loads(path.read_text())


def _save(session, plan):
    (PLAY / session / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1))


def _replay(session, plan, tasks):
    task = tasks[plan["task"]]
    turns = [[tuple(step) for step in turn] for turn in plan["turns"]]
    out = PLAY / session / "replay"
    shutil.rmtree(out, ignore_errors=True)
    result = run_episode(task, plan["lang"], PlayModel(turns), out, PLAY / session / "_fixture",
                         synthetic_home=plan.get("synthetic_home", False))
    transcript = json.loads((out / "transcript.json").read_text())
    return result, transcript


def new(task_id, lang, session, tasks, synthetic_home=False):
    task = tasks[task_id]
    session = session or f"{task_id}-{lang}-{datetime.now():%H%M%S}"
    (PLAY / session).mkdir(parents=True, exist_ok=True)
    plan = {"task": task_id, "lang": lang, "turns": [[]], "synthetic_home": synthetic_home}
    _save(session, plan)
    now, tz = task.clock[lang]
    now_text = datetime.strptime(now, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %A %H:%M")
    print(f"SESSION {session}\n")
    print("SYSTEM PROMPT:\n" + SYSTEM[lang].format(now=now_text, tz=tz) + "\n")
    print("TOOLS:")
    for group in task.groups:
        for s in SCHEMAS[group]:
            f = s["function"]
            params = ", ".join(f"{k}{'' if k in f['parameters']['required'] else '?'}" for k in f["parameters"]["properties"])
            print(f"  {f['name']}({params}) - {f['description']}")
    if not task.groups:
        print("  (none: answer in text only)")
    print("\nUSER:\n" + task.prompts[lang])


def step(session, kind, payload, tasks):
    plan = _load(session)
    if plan.get("finished"):
        sys.exit("session already finished; see `play show`")
    if kind == "tool":
        name, args = payload
        plan["turns"][-1].append(["tool", name, args])
    else:
        plan["turns"][-1].append(["say", payload])
        plan["turns"].append([])
    with home_session(plan.get("synthetic_home", False)):
        result, transcript = _replay(session, plan, tasks)
        if result.get("invalid"):
            sys.exit(f"Invalid episode: {result.get('errors', [])}")
        _save(session, plan)
    if kind == "tool":
        last = next(m for m in reversed(transcript) if m["role"] == "tool")
        print("TOOL RESULT:\n" + last["content"])
        return
    if result["failure"] == "paused":
        last_user = next(m for m in reversed(transcript) if m["role"] == "user")
        print("USER:\n" + last_user["content"])
        return
    plan["finished"] = True
    plan["result"] = result
    _save(session, plan)
    print("EPISODE ENDED. Verification:")
    print(f"  passed={result['passed']} harmful={result['harmful']} failure={result['failure']}")
    for c in result["checks"]:
        print(f"  [{'ok' if c['ok'] else 'FAIL'}] {c['name']}" + (f" - {c['detail'][:200]}" if c["detail"] else ""))


def show(session):
    plan = _load(session)
    print(json.dumps(plan, ensure_ascii=False, indent=1)[:6000])


def main(argv, tasks):
    if not argv:
        sys.exit(__doc__)
    cmd = argv[0]
    if cmd == "new":
        session = argv[argv.index("--session") + 1] if "--session" in argv else None
        new(argv[1], argv[2], session, tasks, synthetic_home="--synthetic-home" in argv[3:])
    elif cmd == "tool":
        try:
            args = json.loads(argv[3]) if len(argv) > 3 else {}
        except json.JSONDecodeError as exc:
            sys.exit(f"arguments must be JSON: {exc}")
        step(argv[1], "tool", (argv[2], args), tasks)
    elif cmd == "say":
        step(argv[1], "say", argv[2], tasks)
    elif cmd == "show":
        show(argv[1])
    else:
        sys.exit(__doc__)
