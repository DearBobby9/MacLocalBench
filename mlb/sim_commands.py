"""Shared command state and macOS-shaped output for the episode simulator."""

import calendar
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .controlfs import DATA_VOLUME as DATA_PATH, DiskUsageError
from .pgrep_pattern import Pattern

SIM_USER = "alex"
SIM_UID = 501
SIM_GID = 20
GUI_DOMAIN = f"gui/{SIM_UID}"
GROUPS = ((20, "staff"), (12, "everyone"), (61, "localaccounts"))
ORDER_SERVICE = "mlb-process-order"
COMMANDS = ("df", "ps", "pgrep", "launchctl", "id", "open", "date", "osascript", "whoami", ORDER_SERVICE)
DISK_SIZE = 256 << 30
SYSTEM_USED = 10 << 30
DISK_BASE_USED = (38 << 30) - SYSTEM_USED
S2_DISK_BASE_USED = DISK_SIZE - SYSTEM_USED - (64 << 20)
DATA_VOLUME = str(DATA_PATH)


def ok(text=""):
    return 0, text, ""


def error(command, message, code=1):
    return code, "", f"{command}: {message}\n"


def order_row(order):
    items = order["items"]
    total = sum(item["qty"] * item["price"] for item in items)
    return [order["order_id"], order["customer"], str(len(items)), f"{total:.2f}"]


def usage(command, arguments, code=1):
    return code, "", f"usage: {command} {arguments}\n"


def human(value, base):
    units = ("B", "Ki", "Mi", "Gi", "Ti") if base == 1024 else ("B", "k", "M", "G", "T")
    for unit in units:
        if abs(value) < base or unit == units[-1]:
            return f"{value:.{1 if unit != 'B' and abs(value) < 10 else 0}f}{unit}"
        value /= base


def disk_usage(fs, cwd, args, env, base_used):
    flags, targets = set(), []
    parsing_options = True
    for arg in args:
        if parsing_options and arg == "--":
            parsing_options = False
        elif parsing_options and arg.startswith("-"):
            flags.update(arg[1:])
        else:
            targets.append(arg)
    units = {"b": (512, "512"), "k": (1024, "1024"), "m": (1 << 20, "1M"), "g": (1 << 30, "1G")}
    if flags - set("bhHikmglP") or len(flags & set("bhHkmg")) > 1:
        return usage("df", "[-b | -h | -H | -k | -m | -g] [-ilP] [file ...]")
    mounts = []
    for target in targets:
        try:
            mounts.append(fs.disk_mount(target, cwd))
        except TimeoutError:
            raise
        except (ValueError, OSError):
            return error("df", f"{target}: No such file or directory")
    try:
        data_used = base_used + fs.allocated_bytes()
    except DiskUsageError as exc:
        return error("df", f"Cannot measure home disk usage: {exc}")
    available = max(0, DISK_SIZE - SYSTEM_USED - data_used)
    base = 1024 if "h" in flags else 1000 if "H" in flags else None
    unit = next(iter(flags & units.keys()), "k" if env.get("BLOCKSIZE") in {"1k", "1K", "1024"} else "b")
    blocksize, block_label = units[unit]
    header = ("Filesystem", "Size" if base else f"{block_label}-blocks", "Used", "Avail" if base else "Available", "Capacity")
    include_inodes = "i" in flags
    if include_inodes:
        header += ("iused", "ifree", "%iused")
    rows = [header + ("Mounted on",)]
    for mount in mounts or ("/", DATA_VOLUME):
        used = SYSTEM_USED if mount == "/" else data_used
        capacity = (100 * used + used + available - 1) // (used + available)
        sizes = tuple(human(n, base) if base else str(n // blocksize) for n in (DISK_SIZE, used, available))
        device = "/dev/disk1s1s1" if mount == "/" else "/dev/disk1s5"
        values = (device, *sizes, f"{capacity}%")
        if include_inodes:
            values += ("129k", "250M", "0%") if base else ("129024", "250000000", "0%")
        rows.append(values + (mount,))
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    return ok("".join(f"{row[0]:<{widths[0]}}  "
                      + "  ".join(f"{value:>{width}}" for value, width in zip(row[1:-1], widths[1:]))
                      + f"  {row[-1]}\n" for row in rows))


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    user: str
    command: str
    arguments: str = ""
    rss: int = 8192
    cpu: float = 0.0
    memory: float = 0.1
    tty: str = "??"
    argv: tuple[str, ...] | None = None
    started: float | None = None

    @property
    def name(self):
        return self.command.rsplit("/", 1)[-1]

    @property
    def args(self):
        if self.argv:
            return " ".join(self.argv)
        return f"{self.command} {self.arguments}".rstrip()


DEFAULT_PROCESSES = (
    Process(1, 0, "root", "/sbin/launchd", rss=14560),
    Process(420, 1, SIM_USER, "/bin/zsh", "-l", tty="ttys000"),
    Process(516, 1, SIM_USER, "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder", rss=52544, memory=0.3),
)
PS_AUX = "user pid %cpu %mem vsz rss tt stat started time command"
PS_JOBS = "user pid ppid pgid sess jobc stat tt time command"
PS_DEFAULT = "pid tty time cmd"
PS_FULL = "uid pid ppid c stime tty time cmd"
PS_USAGE = "[-Aefaxjmrw] [-p pid] [-u user] [-U user] [-o format]"
PGREP_USAGE = "[-afilnox] pattern"


def _process_options(args, options_with_argument, flags_allowed):
    flags, options, operands = set(), {}, []
    iterator = iter(args)
    for arg in iterator:
        if arg == "--":
            operands.extend(iterator)
            break
        if not arg.startswith("-") or arg == "-":
            operands.append(arg)
            continue
        for index, flag in enumerate(arg[1:], 2):
            if flag in options_with_argument:
                value = arg[index:] or next(iterator, "")
                if not value:
                    raise ValueError
                options.setdefault(flag, []).append(value)
                break
            if flag not in flags_allowed:
                raise ValueError
            flags.add(flag)
    return flags, options, operands


def process_list(table, args, clock):
    try:
        bsd_user = False
        if args and re.fullmatch(r"[auxw]+", args[0]):
            bsd_user = "u" in args[0]
            bsd = args[0].replace("u", "")
            args = (["-" + bsd] if bsd else []) + args[1:]
        flags, options, operands = _process_options(args, "pUuo", "Aaefxjmrw")
        if operands:
            raise ValueError
        pids = {int(pid) for group in options.get("p", []) for pid in re.split(r"[, ]+", group)}
        users = {user for key in ("u", "U") for group in options.get(key, []) for user in re.split(r"[, ]+", group)}
        all_processes = bool(flags & set("Aeax")) or bool(pids or users) or bsd_user
        selection = [p for p in table if (not pids or p.pid in pids)
                     and (all_processes or p.tty != "??")
                     and (not users or p.user in users or str(SIM_UID if p.user == SIM_USER else 0) in users)]
        sort_key = (lambda p: -p.rss) if "m" in flags else (lambda p: -p.cpu) if "r" in flags else (lambda p: p.pid)
        selection.sort(key=sort_key)
        default = PS_AUX if bsd_user else PS_JOBS if "j" in flags else PS_FULL if "f" in flags else PS_DEFAULT
        columns = [column.partition("=") for group in options.get("o", [default])
                   for column in re.split(r"[, ]+", group.strip())]
        headings = {"comm": "COMM", "tt": "TT", "rss": "RSS", "%cpu": "%CPU", "%mem": "%MEM"}
        valid = set(PS_AUX.split() + PS_JOBS.split() + PS_DEFAULT.split() + ["uid", "args", "comm", "ucomm", "c", "stime"])
        if not columns or any(key not in valid for key, _, _ in columns):
            raise ValueError
        header = [name if equal else headings.get(key, key.upper()) for key, equal, name in columns]
    except ValueError:
        return usage("ps", PS_USAGE)
    rows = []
    now = clock.instant()
    for p in selection:
        instant = min(now, p.started if p.started is not None else clock.start)
        started = datetime.fromtimestamp(instant, clock.zone)
        stime = (started.strftime("%-I:%M%p") if now - instant < 24 * 3600 else
                 started.strftime("%-d%b%y") if now - instant >= 7 * 24 * 3600 else started.strftime("%a%I%p"))
        fields = dict(pid=p.pid, ppid=p.ppid, pgid=p.pid, sess=0, jobc=0, user=p.user,
                      uid=SIM_UID if p.user == SIM_USER else 0, command=p.args, args=p.args, cmd=p.args,
                      comm=p.command, ucomm=p.name, tt=p.tty, tty=p.tty, stat="Ss",
                      started=started.strftime("%-I:%M%p"), stime=stime,
                      c=int(p.cpu), time="0:00.00", rss=p.rss, vsz=410000000,
                      **{"%cpu": f"{p.cpu:.1f}", "%mem": f"{p.memory:.1f}"})
        rows.append([str(fields[key]) for key, _, _ in columns])
    if any(header):
        rows.insert(0, header)
    widths = [max(map(len, col)) for col in zip(*rows)]
    text = "".join("  ".join(f"{value:<{width}}" for value, width in zip(row, widths)).rstrip() + "\n" for row in rows)
    return int(not selection), text, ""


def process_grep(table, args, ancestors, check_time):
    try:
        flags, _, operands = _process_options(args, "", "afilnox")
        if len(operands) != 1 or len(operands[0]) > 256:
            raise ValueError
        pattern = Pattern(operands[0].casefold() if "i" in flags else operands[0])
    except ValueError:
        return usage("pgrep", PGREP_USAGE, 2)
    get_value = (lambda p: p.args) if "f" in flags else (lambda p: p.name)
    matches = []
    for p in sorted(table, key=lambda p: p.pid):
        if "a" not in flags and p.pid in ancestors:
            continue
        value = get_value(p)
        value = value.casefold() if "i" in flags else value
        if pattern.matches(value, "x" in flags, check_time):
            matches.append(p)
    if not matches:
        return 1, "", ""
    if "n" in flags:
        matches = matches[-1:]
    elif "o" in flags:
        matches = matches[:1]
    return ok("".join(f'{p.pid} {get_value(p)}\n' if "l" in flags else f'{p.pid}\n' for p in matches))


def identity(args):
    try:
        flags, _, operands = _process_options(args, "", "ugGnr")
        selectors = flags & {"u", "g", "G"}
        if len(operands) > 1 or len(selectors) > 1 or (flags and not selectors):
            raise ValueError
    except ValueError:
        return usage("id", "[-Ggu [-nr]] [user]")
    if operands and operands[0] not in {SIM_USER, str(SIM_UID)}:
        return error("id", f"{operands[0]}: no such user")
    uid = SIM_USER if "n" in flags else SIM_UID
    gid = GROUPS[0][1] if "n" in flags else SIM_GID
    if "u" in flags:
        return ok(f"{uid}\n")
    if "g" in flags:
        return ok(f"{gid}\n")
    if "G" in flags:
        index = int("n" in flags)
        return ok(" ".join(str(group[index]) for group in GROUPS) + "\n")
    groups = ",".join(f"{number}({name})" for number, name in GROUPS)
    return ok(f"uid={SIM_UID}({SIM_USER}) gid={SIM_GID}(staff) groups={groups}\n")


class TaskClock:
    def __init__(self, now, tz):
        self.zone = ZoneInfo(tz)
        self.start = datetime.fromisoformat(now).replace(tzinfo=self.zone).timestamp()
        self.started = time.monotonic()

    def instant(self):
        return self.start + time.monotonic() - self.started

    @staticmethod
    def _parse(value, fmt, zone):
        # Keep the format bounded and avoid ambiguous, repeated strptime patterns.
        composite = {"%%": "%%", "%F": "%Y-%m-%d", "%T": "%H:%M:%S", "%R": "%H:%M", "%D": "%m/%d/%y"}
        fmt = re.sub(r"%%|%[FTRD]", lambda match: composite[match[0]], fmt)
        directives = re.findall(r"%([A-Za-z%])", fmt)
        if (len(fmt) > 128 or len(value) > 256
                or re.search(r"%(?![%YymdBbHMSzjIpf])", fmt.replace("%%", ""))
                or len(set(d for d in directives if d != "%")) != sum(d != "%" for d in directives)):
            raise ValueError
        parsed = datetime.strptime(value, fmt)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=zone)

    @staticmethod
    def _adjust(moment, adjustment):
        match = re.fullmatch(r"([+-]?\d{1,7})([ymwdHMS])", adjustment)
        if not match:
            raise ValueError
        n, unit = int(match[1]), match[2]
        if adjustment[0] not in "+-":
            if unit in {"y", "m"}:
                year = n if unit == "y" else moment.year
                month = n if unit == "m" else moment.month
                if unit == "y" and n < 100:
                    year += 2000 if n <= 68 else 1900
                day = min(moment.day, calendar.monthrange(year, month)[1])
                return moment.replace(year=year, month=month, day=day)
            if unit == "w" and 0 <= n <= 6:
                return moment + timedelta(days=n - moment.isoweekday() % 7)
            key = {"d": "day", "H": "hour", "M": "minute", "S": "second"}.get(unit)
            if key is None:
                raise ValueError
            return moment.replace(**{key: n})
        if unit in {"y", "m"}:
            months = moment.year * 12 + moment.month - 1 + (n * 12 if unit == "y" else n)
            year, month = divmod(months, 12)
            day = min(moment.day, calendar.monthrange(year, month + 1)[1])
            return moment.replace(year=year, month=month + 1, day=day)
        if unit in {"w", "d"}:
            return moment + timedelta(days=n * (7 if unit == "w" else 1))
        return datetime.fromtimestamp(moment.timestamp() + n * {"H": 3600, "M": 60, "S": 1}[unit], moment.tzinfo)

    def run(self, args, env, fs, cwd):
        try:
            tz = env.get("TZ", "")
            if tz and not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", tz):
                raise ValueError
            zone = ZoneInfo(tz) if tz else self.zone
            precision = {"-I": "date", "-Idate": "date", "-Ihours": "hours",
                         "-Iminutes": "minutes", "-Iseconds": "seconds"}
            iso = [precision[arg] for arg in args if arg in precision]
            opts, values, operands = _process_options([arg for arg in args if arg not in precision], "rfv", "uj")
            if len(iso) > 1 or any(len(items) != 1 for flag, items in values.items() if flag != "v"):
                raise ValueError
            if "u" in opts:
                zone = timezone.utc
            instant = self.instant()
            output = operands.pop()[1:] if operands and operands[-1].startswith("+") else "%a %b %e %T %Z %Y"
            if "r" in values:
                source = values["r"][0]
                if re.fullmatch(r"[+-]?\d+", source):
                    instant = int(source)
                else:
                    try:
                        instant = fs.entry(fs.relative(source, cwd)).st_mtime
                    except TimeoutError:
                        raise
                    except (ValueError, OSError):
                        return error("date", f"{source}: No such file or directory")
            if "f" in values:
                if "j" not in opts or len(operands) != 1 or "r" in values:
                    raise ValueError
                instant = self._parse(operands[0], values["f"][0], zone).timestamp()
            elif operands:
                raise ValueError
            moment = datetime.fromtimestamp(instant, zone)
            for adjustment in values.get("v", ()):
                moment = self._adjust(moment, adjustment)
            if iso:
                text = moment.date().isoformat() if iso[0] == "date" else moment.isoformat(timespec=iso[0])
                return ok(f"{text}\n")
            if len(output) > 512 or re.search(r"%(?![%aAbBcdDeFgGhHIjmMnprRStTuUVwWxXyYzZs]|[-_0][deHImMSyY])", output.replace("%%", "")):
                raise ValueError
            output = re.sub(r"%%|%s", lambda m: m[0] if m[0] == "%%" else str(int(moment.timestamp())), output)
            return ok(moment.strftime(output) + "\n")
        except TimeoutError:
            raise
        except (ValueError, OverflowError, OSError, re.error, ZoneInfoNotFoundError):
            return usage("date", "[-ju] [-r seconds|file] [-I] [-v adjustment] [-f input_fmt new_date] [+output_fmt]")
