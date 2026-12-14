"""Check the benchmark host and maintain the local-only environment baseline."""

import hashlib
import ipaddress
import json
import os
import plistlib
import platform
import pwd
import re
import socket
import subprocess
import unicodedata
import warnings
from pathlib import Path

from . import LOCAL
from .home import EnvironmentError, verify_home, write_private_json

STOCK_FILES = ("/etc/zprofile", "/etc/zshrc", "/etc/paths")
REDACTED = {"redacted", "unknown", "n/a", "(null)", "none", "-", "localhost", "localhost.localdomain"}
COMMON_NAMES = {
    "admin", "alex", "apple", "computer", "darwin", "default", "developer", "guest",
    "localhost", "macbook", "macmini", "manager", "operator", "owner", "root", "staff",
    "test", "tester", "user", "username", "mac", "dev", "laptop", "desktop",
    "mac mini", "macbook", "macbook pro", "macbook air", "mac pro", "mac studio", "imac", "imac pro",
}


def _read_command(*argv, required=False):
    proc = subprocess.run(argv, text=True, errors="replace", capture_output=True, timeout=10)
    if required and (proc.returncode or not proc.stdout.strip()):
        raise EnvironmentError(f"Preflight could not read host metadata with {argv[0]}.")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _stock_snapshot():
    if Path("/etc/zshenv").exists():
        raise EnvironmentError("Unexpected /etc/zshenv is loaded before the benchmark ZDOTDIR.")
    return {
        "build": _read_command("/usr/bin/sw_vers", "-buildVersion", required=True),
        "etc_sha256": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in STOCK_FILES},
    }


def _check_account():
    if platform.system() != "Darwin" or os.getuid() != 501:
        raise EnvironmentError("The real benchmark home requires macOS and runner UID 501.")
    account = pwd.getpwuid(os.getuid())
    validate_username(account.pw_name)
    return account


def validate_username(name):
    if not isinstance(name, str) or len(name.strip()) <= 3 or name.strip().casefold() in COMMON_NAMES:
        raise EnvironmentError("Runner username is too short or common for reliable token scanning.")


def _update_warnings():
    states = {}
    for path in ("/Library/Preferences/com.apple.SoftwareUpdate.plist",
                 "/Library/Managed Preferences/com.apple.SoftwareUpdate.plist"):
        try:
            with open(path, "rb") as file:
                states.update(plistlib.load(file))
        except FileNotFoundError:
            continue
        except (OSError, plistlib.InvalidFileException):
            return ["Unable to read macOS automatic-update preferences."]
    keys = ("AutomaticCheckEnabled", "AutomaticDownload", "AutomaticallyInstallMacOSUpdates",
            "ConfigDataInstall", "CriticalUpdateInstall")
    enabled = [key for key in keys if states.get(key) is True or states.get(key) == 1]
    if enabled:
        return ["macOS automatic updates are enabled: " + ", ".join(enabled)]
    if any(key not in states for key in keys):
        return ["Some macOS automatic-update settings are unset; automatic updates may use system defaults."]
    return []


def check_host(*, record_baseline=False, collect=False, local=LOCAL):
    account = _check_account()
    verify_home(local=local)
    current = _stock_snapshot()
    baseline = local / "etc-baseline.json"
    if record_baseline:
        if baseline.exists() and json.loads(baseline.read_text()) != current:
            raise EnvironmentError("Stock macOS files changed. Verify them independently before replacing .local/etc-baseline.json.")
        write_private_json(baseline, current)
    elif not baseline.exists():
        raise EnvironmentError("Missing trusted /etc baseline. Verify stock files, then run mlb envcheck --record-baseline.")
    if json.loads(baseline.read_text()) != current:
        raise EnvironmentError("macOS build or stock /etc hash changed since the recorded baseline.")
    current["warnings"] = _update_warnings()
    for warning in current["warnings"]:
        warnings.warn(warning, stacklevel=2)
    if collect:
        write_private_json(local / "host-tokens.json", {
            "host": current, "tokens": collect_tokens(account),
        })
    return current


def check_terminal(sandbox):
    code, out, _ = sandbox.new_terminal(
        '[[ -r "$ZDOTDIR/.zshenv" ]] && print -r -- "$PATH"',
    )
    if code != 0 or out.splitlines()[-1:] != [sandbox.env["PATH"]]:
        raise EnvironmentError("Fresh login shell could not read ZDOTDIR or its PATH did not match the benchmark login PATH.")


GENERIC_APPLE_MODELS = {
    "macmini", "macminim1", "macminim2", "macminim4", "macminim4pro", "macbook",
    "macbookair", "macbookairm1", "macbookairm2", "macbookairm3", "macbookairm4",
    "macbookpro", "macbookprom1", "macbookprom2", "macbookprom3", "macbookprom4",
    "macpro", "macstudio", "imac", "imacpro",
}
BUILTIN_HOST_SUFFIXES = {"local", "lan", "home", "internal", "ts.net"}


def _generic_hostname(name):
    base = name.casefold().strip().rstrip(".").partition(".")[0]
    compact = re.sub(r"[\s-]", "", base).removeprefix("apple")
    return compact in GENERIC_APPLE_MODELS


def _hostname_suffixes(fqdn, tailscale_names):
    domains = set(BUILTIN_HOST_SUFFIXES)
    if "." in fqdn:
        domains.add(fqdn.partition(".")[2].rstrip("."))
    dns = _read_command("/usr/sbin/scutil", "--dns")
    domains.update(re.findall(r"(?m)^\s*search domain\[\d+\]\s*:\s*(\S+)", dns))
    for name in tailscale_names:
        if name.rstrip(".").endswith(".ts.net"):
            domains.add(".".join(name.rstrip(".").split(".")[-3:]))
    return sorted(domain.lower().rstrip(".") for domain in domains
                  if re.fullmatch(r"[a-zA-Z0-9.-]+", domain) and not domain.startswith("."))


def _hostname_forms(names):
    forms = set()
    for name in names:
        if not name or name.rstrip(".").strip().casefold() in REDACTED or _generic_hostname(name):
            continue
        name = unicodedata.normalize("NFC", name).rstrip(".")
        variants = {name, name.replace("’", "'"), name.replace("'", "’")}
        forms.update(variants)
        for variant in variants:
            if variant.lower().endswith(".local"):
                forms.add(variant[:-6])
            elif "." not in variant:
                forms.add(f"{variant}.local")
    return forms | {name.lower() for name in forms}


def _ip_forms(tokens):
    forms = set()
    for raw in tokens:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
        if addr.is_loopback or addr.is_unspecified:
            continue
        forms.update((addr.compressed, addr.exploded))
        if addr.version == 4:
            mapped = ipaddress.IPv6Address(f"::ffff:{addr}")
            forms.update((f"::ffff:{addr}", mapped.compressed, mapped.exploded))
        elif addr.ipv4_mapped is not None:
            forms.add(f"::ffff:{addr.ipv4_mapped}")
    return forms


def _ip_tokens(output):
    tokens = set()
    for raw in re.findall(r"(?m)^\s*inet6?\s+(\S+)", output):
        bare = raw.split("%")[0]
        addr = ipaddress.ip_address(bare)
        if not addr.is_loopback and not addr.is_unspecified:
            tokens.update((raw, bare, addr.compressed, addr.exploded))
    return _ip_forms(tokens)


def _tailscale():
    choices = (Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
               Path("/opt/homebrew/bin/tailscale"), Path("/usr/local/bin/tailscale"))
    for path in choices:
        if not path.is_file():
            continue
        output = _read_command(str(path), "status", "--json")
        if output:
            status = json.loads(output)
            state = status.get("Self") or {}
            tailnet = status.get("CurrentTailnet") or {}
            names = {state.get("DNSName", ""), status.get("MagicDNSSuffix", ""), tailnet.get("MagicDNSSuffix", "")}
            dns = state.get("DNSName", "")
            if "." in dns:
                names.update((dns.partition(".")[0], dns.partition(".")[2].rstrip(".")))
            return names, set(state.get("TailscaleIPs") or ())
    return set(), set()


def _disk_tokens():
    values = set()
    byte_counts = set()
    for line in _read_command("/bin/df", "-k", "/", "/System/Volumes/Data", required=True).splitlines()[1:]:
        _, capacity, used, *_ = line.split()
        for count in (int(capacity), int(used)):
            byte_counts.add(count * 1024)
            values.update(str(value) for value in (count, count * 2, count * 1024))
    for line in _read_command("/bin/df", "-h", "/", "/System/Volumes/Data", required=True).splitlines()[1:]:
        _, capacity, used, *_ = line.split()
        values.update(value for value in (capacity, used) if re.fullmatch(r"\d+\.\d{1,2}[KMGTPE]i", value))
    for volume in ("/", "/System/Volumes/Data"):
        info = os.statvfs(volume)
        byte_counts.update((info.f_frsize * info.f_blocks,
                            info.f_frsize * (info.f_blocks - info.f_bfree)))
    values.update(map(str, byte_counts))
    # diskutil uses decimal units and may show either one or two decimal places.
    for value in byte_counts:
        for scale, unit in ((10**9, "GB"), (10**12, "TB")):
            if value >= scale:
                for digits in (1, 2):
                    number = f"{value / scale:.{digits}f}"
                    values.update((f"{number} {unit}", f"{number}{unit}"))
    return {value for value in values if len(value) >= 3}


def active_interface():
    routes = _read_command("/sbin/route", "-n", "get", "default")
    preferred = re.findall(r"(?m)^\s*interface:\s+(\w+)", routes)
    status = _read_command("/usr/sbin/scutil", "--nwi", required=True)
    line = re.search(r"(?m)^Network interfaces:\s*(.*)$", status)
    for interface in dict.fromkeys(preferred + (line[1].split() if line else [])):
        if re.fullmatch(r"en[0-9]+", interface) and _read_command("/usr/sbin/ipconfig", "getifaddr", interface):
            return interface
    raise EnvironmentError("Preflight could not identify an active hardware interface with an IPv4 address.")


def _hardware_macs():
    output = _read_command("/usr/sbin/networksetup", "-listallhardwareports", required=True)
    addresses = re.findall(r"(?im)^Ethernet Address:\s*((?:[0-9a-f]{2}:){5}[0-9a-f]{2})", output)
    real = {address.lower() for address in addresses} - {"02:00:00:00:00:00", "00:00:00:00:00:00"}
    if not real:
        raise EnvironmentError("Preflight found no real hardware MAC addresses in networksetup output.")
    short = {":".join(f"{int(part, 16):x}" for part in address.split(":")) for address in real}
    return sorted(real | short)


def collect_tokens(account):
    tailscale_names, tailscale_ips = _tailscale()
    fqdn = socket.getfqdn()
    names = {socket.gethostname(), fqdn, platform.node(), *tailscale_names}
    names.update(_read_command("/usr/sbin/scutil", "--get", kind)
                 for kind in ("HostName", "LocalHostName", "ComputerName"))
    serial = re.search(r'"IOPlatformSerialNumber"\s*=\s*"([^"]+)"',
                       _read_command("/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice", required=True))
    if not serial or serial[1].casefold() in {"redacted", "unknown", "not available", "0", "none"} or set(serial[1]) <= {"0", "*", "X"}:
        raise EnvironmentError("Preflight could not record a real host serial number.")
    folders = _read_command("/usr/bin/getconf", "DARWIN_USER_TEMP_DIR", required=True)
    folder_ids = re.findall(r"/var/folders/[^/]+/([^/]+)", folders)
    if not folder_ids:
        raise EnvironmentError("Preflight could not record the Darwin temporary-directory identifier.")
    full_name = account.pw_gecos.split(",")[0].strip()
    if not full_name:
        raise EnvironmentError("Preflight could not record the account's full name.")
    interfaces = _read_command("/sbin/ifconfig", "-a", required=True)
    table = {
        "username": [account.pw_name, account.pw_name.lower()],
        "full_name": [] if _generic_hostname(full_name) else [full_name],
        "hostname": sorted(_hostname_forms(names)),
        "hostname_suffix": _hostname_suffixes(fqdn, tailscale_names),
        "serial": [serial[1]],
        "ip": sorted(_ip_tokens(interfaces) | _ip_forms(tailscale_ips)),
        "mac": _hardware_macs(),
        "home": [account.pw_dir],
        "darwin_temp": folder_ids,
        "disk": sorted(_disk_tokens()),
        "workspace": ["mlb-ws", "mlb-ctl"],
    }
    for key, values in table.items():
        real = [token for token in values if token and token.strip().casefold() not in REDACTED]
        if not real and key not in {"hostname", "full_name"}:
            raise EnvironmentError(f"Preflight token class {key!r} is empty or redacted.")
        table[key] = real
    return table


class Scan:
    def __init__(self, table):
        self.patterns = {}
        self.literals = set()
        if table.get("username"):
            table = {**table, "tilde_home": table["username"]}
        suffixes = set(table.get("hostname_suffix", ())) | BUILTIN_HOST_SUFFIXES
        host_suffix = "|".join(re.escape(x) for x in sorted(suffixes, key=lambda x: (-len(x), x)))
        for kind, tokens in table.items():
            if not tokens or kind == "hostname_suffix":
                continue
            patterns = []
            if kind == "ip":
                tokens = _ip_forms(tokens)
            if kind == "hostname":
                tokens = _hostname_forms(tokens)
            elif kind == "full_name":
                tokens = [token for token in tokens if not _generic_hostname(token)]
            forms = {unicodedata.normalize(form, token) for token in tokens for form in ("NFC", "NFD") if token}
            if not forms:
                continue
            self.literals.update(form.casefold() for form in forms)
            for token in sorted(forms, key=lambda value: (-len(value), value)):
                atom = re.escape(token)
                if kind == "tilde_home":
                    left, right = r"(?<!\w)~", "(?=/)"
                elif token.startswith("/"):
                    left, right = "", r"(?![\w.-])"
                elif kind == "hostname":
                    left, right = r"(?<!\w)", r"(?!\w)"
                    if "." not in token:
                        atom += rf"(?:\.(?:{host_suffix})(?![\w-]))?"
                elif kind not in {"ip", "mac"}:
                    left, right = r"(?<!\w)", r"(?!\w)"
                elif ":" in token:
                    left, right = r"(?<![\w:])", r"(?![\w:]|%[\w.-])"
                    if kind == "ip":
                        atom += r"(?:%[\w~-]+(?:\.[\w~-]+)*)?"
                else:
                    left, right = r"(?<![\w.])", r"(?!\w|\.\d)"
                patterns.append(f"{left}{atom}{right}")
            self.patterns[kind] = re.compile("|".join(patterns), re.IGNORECASE)

    def hits(self, text):
        return {kind for kind, pattern in self.patterns.items() if pattern.search(text)}

    def matches(self, text):
        """Yield disjoint hits, preferring the longest token at each position."""
        priority = {"home": 0, "tilde_home": 0, "full_name": 1, "username": 2, "hostname": 3}
        candidates = [(kind, match) for kind, pattern in self.patterns.items() for match in pattern.finditer(text)]
        candidates.sort(key=lambda hit: (hit[1].start(), -(hit[1].end() - hit[1].start()),
                                         priority.get(hit[0], 4), hit[0]))
        end = 0
        for kind, match in candidates:
            if match.start() >= end:
                yield kind, match
                end = match.end()
