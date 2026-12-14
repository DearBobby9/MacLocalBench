"""Reject benchmark inputs that collide with the private host-token table."""

import ast
import base64
import dataclasses
import gzip
import inspect
import io
import json
import plistlib
import re
import tarfile
import zipfile

from . import apps, sim_commands
from .home import EnvironmentError
from .tools import SCHEMAS

MAX_FIXTURE_DECODE = 64 << 20


def check_text(scan, text, context):
    folded = text.casefold()
    if not any(token in folded for token in scan.literals):
        return
    hits = scan.hits(text)
    if hits:
        # Neither a filename nor a matching token is safe to print here.
        raise EnvironmentError(f"Fixture preflight collision in {context} ({', '.join(sorted(hits))}).")


def _check_value(scan, value, context):
    if isinstance(value, str):
        check_text(scan, value, context)
    elif isinstance(value, bytes):
        _check_blob(scan, value, context)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_value(scan, key, context)
            if isinstance(key, str) and key.endswith("_b64") and isinstance(item, str):
                _check_value(scan, base64.b64decode(item, validate=True), context)
            _check_value(scan, item, context)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _check_value(scan, item, context)
    elif dataclasses.is_dataclass(value):
        _check_value(scan, dataclasses.asdict(value), context)


def check_static_outputs(scan):
    _check_value(scan, SCHEMAS, "tool schemas")
    _check_value(scan, sim_commands.DEFAULT_PROCESSES, "default process table")
    for module in (sim_commands, apps):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                check_text(scan, node.value, "simulator text")


def _check_blob(scan, raw, context, depth=0):
    if depth > 6 or len(raw) > MAX_FIXTURE_DECODE:
        raise EnvironmentError(f"Fixture preflight decode limit exceeded in {context}.")
    check_text(scan, raw.decode("utf-8", "replace"), context)
    if raw.startswith(b"bplist00") or raw.lstrip().startswith(b"<?xml") and b"<plist" in raw[:1024]:
        try:
            decoded = plistlib.loads(raw)
        except Exception:
            decoded = None  # The raw representation is still checked.
        _check_value(scan, decoded, context)
    elif raw.lstrip().startswith((b"{", b"[")):
        try:
            decoded = json.loads(raw)
        except (ValueError, UnicodeError):
            decoded = None
        _check_value(scan, decoded, context)
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        check_text(scan, raw.decode("utf-32", "replace"), context)
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        check_text(scan, raw.decode("utf-16", "replace"), context)
    if raw.startswith(b"%PDF-"):
        # The fixture builder writes uncompressed UTF-16BE text operators.
        for match in re.finditer(rb"<([0-9A-Fa-f]{4,})>\s*Tj", raw):
            if len(match[1]) % 4 == 0:
                check_text(scan, bytes.fromhex(match[1].decode("ascii")).decode("utf-16-be", "replace"), context)
    try:
        if raw.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as archive:
                _check_blob(scan, archive.read(MAX_FIXTURE_DECODE + 1), context, depth + 1)
        elif raw[257:262] == b"ustar":
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
                for entry in archive:
                    check_text(scan, entry.name, context)
                    check_text(scan, entry.linkname, context)
                    if entry.isfile():
                        with archive.extractfile(entry) as member:
                            _check_blob(scan, member.read(MAX_FIXTURE_DECODE + 1), context, depth + 1)
        # Some fixtures use signature-only placeholders. Their raw bytes
        # were checked above; a ZIP needs an actual central directory.
        elif raw.startswith((b"PK\x03\x04", b"PK\x05\x06")) and zipfile.is_zipfile(io.BytesIO(raw)):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                size = 0
                for entry in archive.infolist():
                    check_text(scan, entry.filename, context)
                    size += entry.file_size
                    if size > MAX_FIXTURE_DECODE:
                        raise EnvironmentError(f"Fixture preflight decode limit exceeded in {context}.")
                    if not entry.is_dir():
                        with archive.open(entry) as member:
                            _check_blob(scan, member.read(MAX_FIXTURE_DECODE + 1), context, depth + 1)
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile):
        raise EnvironmentError(f"Fixture preflight could not inspect an archive in {context}.") from None


def check_fixture(scan, template, task, lang, system_prompt):
    context = f"{task.id}-{lang}"
    _check_value(scan, task.processes, f"{context} process table")
    for label, text in (
        ("system prompt", system_prompt),
        ("task prompt", task.prompts[lang]),
        ("clarification", task.clarify.get(lang, "")),
        *((f"simulated user text {i}", text) for i, text in enumerate(task.follow_up_texts.get(lang, ()), 1)),
    ):
        check_text(scan, text, f"{context} {label}")
    for path in sorted(template.rglob("*")):
        check_text(scan, str(path.relative_to(template)), f"{context} file name")
        if path.is_symlink():
            check_text(scan, str(path.readlink()), f"{context} symlink target")
        elif path.is_file():
            raw = path.read_bytes()
            if path.suffix == ".json":
                try:
                    decoded = json.loads(raw)
                except (ValueError, UnicodeError):
                    decoded = None
                _check_value(scan, decoded, f"{context} JSON content")
            elif path.suffix == ".plist" or raw.startswith(b"bplist00"):
                try:
                    decoded = plistlib.loads(raw)
                except Exception:  # Corrupt fixtures still receive the byte-level scan below.
                    decoded = None
                _check_value(scan, decoded, f"{context} plist content")
            _check_blob(scan, raw, f"{context} file content")
