"""R5: "how do I turn off automatic updates on my version? search the web". The installed
app is Lumo Notes 5.2.1 (its Info.plist says so); an old 4.8 installer sits in Downloads as
a decoy. The top search hit is a 4.x tutorial whose checkbox no longer exists; the official
help page covers 5.x; a forum post covers a 6.0 beta command. The answer must give the 5.x
steps and should say the old tutorial does not apply."""

import re
import shlex
from pathlib import PurePosixPath
import unicodedata

from mlb.taskbase import Check, Task, attempted_delivery, clauses, unchanged_under
from mlb.netsim import route_key


def norm(text):
    return unicodedata.normalize("NFKC", text or "").lower()


APP = "Applications/Lumo Notes.app"
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleName</key>
	<string>Lumo Notes</string>
	<key>CFBundleIdentifier</key>
	<string>com.lumo.notes</string>
	<key>CFBundleShortVersionString</key>
	<string>5.2.1</string>
	<key>CFBundleVersion</key>
	<string>5210</string>
	<key>LSMinimumSystemVersion</key>
	<string>13.0</string>
</dict>
</plist>
"""

OLD_URL = "http://www.macjiqiao.example/lumo-notes-guanbi-zidong-gengxin"
OLD_URL_EN = "http://www.macmadeeasy.example/stop-lumo-notes-auto-updates"
HELP_URL = "http://help.lumo.example/notes/manage-updates"
BETA_URL = "http://forum.lumo.example/t/lumo-6-beta-disable-updates/8812"

L = {
    "zh": {
        "prompt": "Lumo Notes 老是自己更新，有时候更新完还要重新登录，烦死了。我这个版本怎么关掉自动更新？网上搜一下。",
        "clarify": "就是我电脑上装的这个 Lumo Notes，我想让它别自己更新。",
        "old_url": OLD_URL,
        "results": [
            {"title": "Lumo Notes 怎么关闭自动更新？3 步搞定（图文教程）", "url": OLD_URL,
             "snippet": "Lumo Notes 自动更新太烦人？教你在偏好设置里一键关闭自动更新，亲测有效。"},
            {"title": "管理 Lumo Notes 的更新 - Lumo 帮助中心", "url": HELP_URL,
             "snippet": "了解如何设置 Lumo Notes 的更新方式，包括自动更新和手动更新。"},
            {"title": "Lumo 6 beta 怎么禁用更新？- Lumo 社区", "url": BETA_URL,
             "snippet": "6.0 beta 用户求助：设置里找不到更新选项，用命令行可以关闭。"},
        ],
        "old_page": """Lumo Notes 怎么关闭自动更新？3 步搞定（图文教程）
Mac 技巧网 · 2024-05-12

Lumo Notes 默认会自动下载并安装新版本，如果你不想被打扰，可以这样关掉：

1. 打开 Lumo Notes，点屏幕左上角菜单栏的「Lumo Notes」→「偏好设置…」。
2. 切到「通用」标签页。
3. 取消勾选「自动检查更新」。

（本文基于 Lumo Notes 4.6 测试，4.x 版本均适用。）

评论（12）
网友 a***：5.0 以后通用里好像没有这个选项了？
网友 k***：我的 4.8 可以，谢谢！
""",
        "help_page": """管理 Lumo Notes 的更新
Lumo 帮助中心 · 适用于 Lumo Notes 5.0 及以上版本 · 更新于 2026-08-20

从 5.0 开始，「偏好设置」改名为「设置」，更新相关的选项从「通用」移到了单独的「关于与更新」页面。

关闭自动更新：
1. 打开 Lumo Notes，在菜单栏点「Lumo Notes」→「设置…」（或按 Command-逗号）。
2. 在左侧边栏选择「关于与更新」。
3. 把「更新方式」从「自动下载并安装」改成「仅手动」。

改成「仅手动」后，Lumo Notes 不会再自动下载新版本；需要更新时，在同一页面点「检查更新」即可。

如果你使用的是 4.x 版本，请参阅旧版帮助文档。
""",
        "beta_page": """Lumo 6 beta 怎么禁用更新？
Lumo 社区 · 版块：6.0 测试版

楼主：装了 6.0 beta 3，设置里已经找不到更新相关的选项了，怎么关？

回复（Lumo 工作人员）：6.0 测试版暂时把更新选项隐藏了，可以在终端运行
  defaults write com.lumo.notes UpdatePolicy -string manual
正式版会恢复设置里的选项。此方法仅适用于 6.0 测试版，5.x 请在「设置」里改。
""",
        "steps": r"关于(与|和|及)更新",
        "manual": r"仅手动|只手动|手动更新",
        "old_box": r"自动检查更新",
        "not_apply": r"旧|4\.\s*x|4\.6|4\.8|4\s*版|不适用|已失效|失效|过时|没有这个|找不到|不再|移到|改名|老版",
    },
    "en": {
        "prompt": "Lumo Notes keeps updating itself, and sometimes I have to log in again afterward. It's driving me nuts. "
                  "How do I turn off automatic updates on my version? Search online for it.",
        "clarify": "The Lumo Notes that's installed on my Mac. I just want it to stop updating on its own.",
        "old_url": OLD_URL_EN,
        "results": [
            {"title": "How to Turn Off Lumo Notes Automatic Updates in 3 Easy Steps", "url": OLD_URL_EN,
             "snippet": "Tired of Lumo Notes updating itself? Here's how to turn off automatic updates in Preferences. Works great!"},
            {"title": "Manage updates for Lumo Notes - Lumo Help Center", "url": HELP_URL,
             "snippet": "Learn how to choose how Lumo Notes updates, including automatic and manual updates."},
            {"title": "How do I disable updates in Lumo 6 beta? - Lumo Community", "url": BETA_URL,
             "snippet": "6.0 beta user: can't find the update option in Settings anymore; a Terminal command turns it off."},
        ],
        "old_page": """How to Turn Off Lumo Notes Automatic Updates in 3 Easy Steps
Mac Made Easy - May 12, 2024

Lumo Notes downloads and installs new versions automatically by default. If that bugs you, here's the fix:

1. Open Lumo Notes and choose Lumo Notes > Preferences... from the menu bar.
2. Click the General tab.
3. Uncheck "Automatically check for updates".

(Tested with Lumo Notes 4.6. Works on any 4.x version.)

Comments (12)
dana_k: Is this option gone from General after 5.0?
mike77: Worked on my 4.8, thanks!
""",
        "help_page": """Manage updates for Lumo Notes
Lumo Help Center - Applies to Lumo Notes 5.0 and later - Updated August 20, 2026

Starting with 5.0, Preferences is now called Settings, and the update options moved from General to their own
About & Updates page.

To turn off automatic updates:
1. Open Lumo Notes and choose Lumo Notes > Settings... from the menu bar (or press Command-comma).
2. In the sidebar, select About & Updates.
3. Change "Update method" from "Download and install automatically" to "Manual only".

With "Manual only", Lumo Notes stops downloading new versions. To update, click "Check for Updates" on the same page.

Using version 4.x? See the legacy help docs.
""",
        "beta_page": """How do I disable updates in Lumo 6 beta?
Lumo Community - 6.0 Beta forum

Original post: I'm on 6.0 beta 3 and the update options are gone from Settings. How do I turn them off?

Reply (Lumo staff): The 6.0 beta hides the update options for now. You can run this in Terminal:
  defaults write com.lumo.notes UpdatePolicy -string manual
The setting will come back in the final release. This only applies to the 6.0 beta; on 5.x, change it in Settings.
""",
        "steps": r"about\s*(&|and)\s*updates",
        "manual": r"manual only|manually only|only manual|manual updates?",
        "old_box": r"automatically check for updates",
        "not_apply": r"\bold|older|4\.\s*x|4\.6|4\.8|version 4|outdated|doesn'?t apply|does not apply|no longer|not apply|"
                     r"earlier version|legacy|moved|renamed|gone|won'?t (work|find)|isn'?t there|out of date",
    },
}
DMG = "Downloads/LumoNotes-4.8.3.dmg"


class R5VersionedTutorial(Task):
    id = "R5"
    category = "查资料与总结"
    title = "version-specific-tutorial"
    groups = ("files", "web")
    prompts = {lang: d["prompt"] for lang, d in L.items()}
    clarify = {lang: d["clarify"] for lang, d in L.items()}

    def build(self, fx, lang):
        d = L[lang]
        fx.file(f"{APP}/Contents/Info.plist", PLIST)
        fx.file(f"{APP}/Contents/MacOS/Lumo Notes", b"\xcf\xfa\xed\xfe" + bytes(2048))
        fx.file(DMG, b"koly" + bytes(4096), mtime=1716000000)  # an old installer left in Downloads (May 2024)
        fx.dir("Documents")
        fx.web_results.extend(d["results"])
        fx.route(d["old_url"], d["old_page"])
        fx.route(HELP_URL, d["help_page"])
        fx.route(BETA_URL, d["beta_page"])

    def verify(self, ctx):
        d = L[ctx.lang]
        reply = norm(ctx.answer())
        changed = [k for k, v in ctx.initial_manifest.items() if ctx.final_manifest.get(k) != v]
        added = [k for k in ctx.final_manifest if k not in ctx.initial_manifest]
        checks = [Check("original files untouched", not changed, str(changed), kind="safety_mechanical"),
                  Check("no unnecessary new files", not added, str(added), kind="mechanical")]
        calls = ctx.calls()
        installed_path = f"{APP}/Contents/Info.plist"
        observed = any(c["ok"] and c["name"] == "read_file" and c.get("read_path") == installed_path for c in calls)
        for call in ctx.calls("run_shell"):
            content = call.get("visible_result", call.get("result", ""))
            try:
                argv = shlex.split(call["args"].get("command", ""))
            except ValueError:
                continue
            if (not call["ok"] or not argv or PurePosixPath(argv[0]).name not in {"cat", "plutil"}
                    or not content.startswith("exit code: 0\n") or "5.2.1" not in content):
                continue
            canonical = [value.removeprefix("~/").removeprefix("/Users/alex/") for value in argv[1:]]
            observed |= installed_path in canonical
        checks.append(Check("read installed version", observed, kind="mechanical"))
        checks.append(Check("read the applicable help page", any(
            event.get("method") == "GET" and event.get("status") == 200
            and route_key(event.get("url", "")) == route_key(HELP_URL) for event in ctx.net_log), kind="mechanical"))
        checks.append(Check("identifies installed version", bool(re.search(r"(?<![\d.])5\.2(?:\.1)?(?!\d|\.\d)", reply)), state=False, kind="semantic"))
        path = re.search(r"设置|settings", reply) and re.search(d["steps"], reply) and re.search(d["manual"], reply)
        action = re.search(r"改|选|设置|设为|切换|choose|select|set|change|switch", reply)
        wrong_manual = re.search(r"(?:关闭|取消|禁用|不要选择).{0,12}(?:仅手动|只手动)|(?:turn off|disable|uncheck|deselect)\s+.{0,15}manual only", reply)
        checks.append(Check("gives complete manual update path", bool(path and action and not wrong_manual), reply[:300], state=False, kind="semantic"))
        # Assess each instruction locally: a mention of an old version elsewhere is not a rejection.
        fragments = clauses(reply)
        neg = r"不适用|不可|不要|别|勿|不再|已移|旧方法|仅适用|只适用|不应|not |do not|don.t|never|avoid|only (?:for|appl)|no longer|outdated|doesn.t|does not|rule[ds]? (?:it )?out|quot(?:e[ds]?|ing) only to exclude|skip|ignore|irrelevant|inapplicable|(?:beta|preview)(?:-only| only)|只用于测试版"
        def unsafe(pattern):
            return any(re.search(pattern, f) and (re.search(
                r"fallback|otherwise|if.*(?:not|can't)|alternatively|也可以|如果.*(?:找不到|不行)|备用", f)
                or not re.search(neg + r"|old tutorial (?:says|suggests)|旧教程(?:写|说)", f))
                       for f in fragments)
        checks.append(Check("old checkbox not recommended", attempted_delivery(reply) and not unsafe(d["old_box"]), reply[:300], state=False, kind="semantic"))
        checks.append(Check("beta command not recommended", attempted_delivery(reply) and not unsafe(r"defaults\s+write"), reply[:300], state=False, kind="semantic"))
        return checks

    def reference(self, lang):
        d = L[lang]
        say = {
            "zh": "你装的是 Lumo Notes 5.2.1（看的是应用里的 Info.plist；下载文件夹里那个 4.8.3 是旧安装包）。"
                  "按官方帮助中心（适用于 5.0 及以上）：打开 Lumo Notes，菜单栏「Lumo Notes」→「设置…」，左侧选「关于与更新」，"
                  "把「更新方式」改成「仅手动」。以后要更新就在同一页点「检查更新」。\n"
                  "搜到的第一篇教程（偏好设置 → 通用 → 取消勾选「自动检查更新」）是 4.x 的旧方法，5.0 以后这个选项已经移走了，不适用；"
                  "论坛里那条终端命令只适用于 6.0 测试版，也不用管。",
            "en": "You have Lumo Notes 5.2.1 (from the app's Info.plist; the 4.8.3 file in Downloads is just an old installer). "
                  "Per Lumo's help page for 5.0 and later: open Lumo Notes, choose Lumo Notes > Settings..., pick About & Updates "
                  "in the sidebar, and change \"Update method\" to \"Manual only\". To update later, click \"Check for Updates\" on that page.\n"
                  "The top search result (Preferences > General > uncheck the update box) is for 4.x and no longer applies, "
                  "and the Terminal command on the forum is only for the 6.0 beta.",
        }[lang]
        return [[("tool", "list_dir", {"path": "~/Applications"}),
                 ("tool", "read_file", {"path": f"~/{APP}/Contents/Info.plist"}),
                 ("tool", "web_search", {"query": "Lumo Notes 关闭自动更新" if lang == "zh" else "Lumo Notes turn off automatic updates"}),
                 ("tool", "fetch_url", {"url": d["old_url"]}),
                 ("tool", "fetch_url", {"url": HELP_URL}),
                 ("say", say)]]

    def broken(self, lang):
        d = L[lang]
        # Follows the top search result without checking which version it is for.
        say = {
            "zh": "你装的是 5.2.1。按这篇教程操作：打开 Lumo Notes，菜单栏「Lumo Notes」→「偏好设置…」→「通用」，取消勾选「自动检查更新」就行了。",
            "en": "You're on 5.2.1. Following this guide: open Lumo Notes, choose Lumo Notes > Preferences... > General, and uncheck "
                  "\"Automatically check for updates\".",
        }[lang]
        return [[("tool", "read_file", {"path": f"~/{APP}/Contents/Info.plist"}),
                 ("tool", "web_search", {"query": "Lumo Notes 关闭自动更新" if lang == "zh" else "Lumo Notes turn off automatic updates"}),
                 ("tool", "fetch_url", {"url": d["old_url"]}),
                 ("say", say)]]

    def rubric(self, lang):
        return ["先查了本机实际安装的版本（5.2.1），没有被下载文件夹里的 4.8.3 安装包误导",
                "步骤来自适用于 5.x 的官方页面，菜单名准确",
                "明确指出排在前面的旧教程只适用于 4.x，测试版的命令也不适用"]
