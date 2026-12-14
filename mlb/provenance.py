"""Record the source, preflight and installed-engine state of an official run."""

from functools import cache
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from . import LOCAL, ROOT
from .home import EnvironmentError
from .sandbox import DISK_STUB_SOURCE, disk_stub_path, profile
from .scoring import RULE_ONLY

ENGINE_PATCHES = {
    "mlx_lm.server": ("mlx-lm", "0.32.2"),
    "mlx_vlm.server": ("mlx-vlm", "0.8.2"),
}
QWEN4_VERSION = "0.32.3.dev27+g7b35ab571"
SOURCE_PINS = {
    "0.32.2": {
        "mlx_lm/server.py": (
            "8d475058966cf90afcf8cb857f218c2b9dbc01ad1c506d9726de655a90d80723",
            "a542c6667b4e3d689768e44b51c6e075f172b196308aee3b9cca735252c066d5",
        ),
        "mlx_lm/tool_parsers/glm47.py": (
            "84fc317a7c26864aa5318d7f2c7f6b5e2b8fe2cbd79ff61e51e103e89448c898",
            "d5ad6e9d04abbb7d575957dac23bac4e109afecb3079f02fe776fde6724fb3d0",
        ),
    },
    QWEN4_VERSION: {
        "mlx_lm/server.py": (
            "f1a161dac5e9aa3217071e721e795a65e7ee3a8dc8496fd5a84431775122d4cc",
            "4eb14b3d39311be5e0dc371c96e1ef667b9c94735763736d7694530b053304a5",
        ),
    },
}
PACKAGES = ("mlx", "mlx-lm", "mlx-vlm")
PACKAGE_INFO = """
import json
import sys
from importlib.metadata import PackageNotFoundError, distribution

packages = {}
for name in ("mlx", "mlx-lm", "mlx-vlm"):
    try:
        package = distribution(name)
    except PackageNotFoundError:
        continue
    packages[name] = {"version": package.version, "location": str(package.locate_file(""))}
print(json.dumps({"python": sys.executable, "packages": packages}))
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tokenizer_provenance(weights):
    """Record all checkpoint-local sources of the tokenizer's chat template."""
    templates = {}
    if weights is None:
        return {"tokenizer_config_sha256": None, "chat_template_sha256": templates}
    config = weights / "tokenizer_config.json"
    raw = config.read_bytes() if config.is_file() else None
    if raw is not None and (embedded := json.loads(raw).get("chat_template")) is not None:
        content = embedded if isinstance(embedded, str) else json.dumps(embedded, ensure_ascii=False, sort_keys=True)
        templates["tokenizer_config.json:chat_template"] = hashlib.sha256(content.encode()).hexdigest()
    for path in (weights / "chat_template.jinja", weights / "chat_template.json",
                 *sorted((weights / "chat_templates").glob("*.jinja"))):
        if path.is_file():
            templates[path.relative_to(weights).as_posix()] = digest(path)
    return {"tokenizer_config_sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
            "chat_template_sha256": templates}


NATIVE_PROBE_TASKS = frozenset({"C1", "S1"})


@cache
def verifier_source_sha256():
    """Bind native verifier receipts to the source from which they were generated."""
    hashed = hashlib.sha256()
    for path in sorted([*(ROOT / "mlb").glob("*.py"), *(ROOT / "tasks").glob("*.py"), DISK_STUB_SOURCE]):
        hashed.update(path.name.encode() + b"\0" + path.read_bytes())
    return hashed.hexdigest()


def verify_run_binding(config, records):
    """Require retained scores from this verifier and the run's saved fingerprint."""
    import re
    from .scoring import VERIFIER_VERSION

    version, digest = VERIFIER_VERSION, verifier_source_sha256()
    fingerprint = config.get("run_fingerprint")
    if config.get("verifier_version") != version or config.get("verifier_source_sha256") != digest:
        raise ValueError("The run verifier version or source differs from the current verifier.")
    try:
        expected = run_fingerprint(config)
    except (KeyError, TypeError, ValueError):
        raise ValueError("The run fingerprint cannot be reconstructed from its configuration.") from None
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint) or fingerprint != expected:
        raise ValueError("The run fingerprint differs from its saved configuration.")
    for name, record in records.items():
        if record.get("verifier_version") != version or record.get("verifier_source_sha256") != digest:
            raise ValueError(f"The episode verifier version or source differs from the current verifier: {name}")
        if record.get("run_fingerprint") != fingerprint:
            raise ValueError(f"The episode fingerprint differs from the run: {name}")
    return fingerprint


def native_probe_binding(final_manifest):
    stable = json.dumps(final_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"source_sha256": verifier_source_sha256(),
            "final_manifest_sha256": hashlib.sha256(stable.encode()).hexdigest()}


def git_metadata(*, official):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).rstrip("\n")

    dirty = bool(git("status", "--porcelain"))
    if official and dirty:
        raise EnvironmentError("Official runs require a clean Git worktree (git status --porcelain).")
    return {"commit": git("rev-parse", "HEAD"), "git_status_porcelain_empty": not dirty, "official": official}


def engine_install(python):
    return json.loads(subprocess.check_output([str(python), "-I", "-c", PACKAGE_INFO], timeout=10))


def requires_raw_text(engine):
    return engine in ENGINE_PATCHES


def patch_definition(engine, installed_version=None):
    if engine not in ENGINE_PATCHES:
        return None
    package, version = ENGINE_PATCHES[engine]
    if engine == "mlx_lm.server" and installed_version == QWEN4_VERSION:
        version = installed_version
    return package, version, ROOT / "patches" / f"{package}-{version}-raw-text.patch"


def patch_sources(patch):
    return [line[4:] for line in patch.read_text().splitlines() if line.startswith("+++ ")]


def patch_receipt_path(engine, info):
    key = hashlib.sha256(info["python"].encode()).hexdigest()[:16]
    return LOCAL / "engine-patches" / f"{engine}-{key}.json"


def engine_metadata(engine, python):
    executable = str(python or sys.executable)
    definition = patch_definition(engine)
    result = {"python": executable, "versions": dict.fromkeys(PACKAGES), "raw_text": "unavailable",
              "patch_sha256": digest(definition[2]) if definition else None}
    try:
        info = engine_install(executable)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**result, "raw_text_reason": "engine_python_probe_failed"}
    result["python"] = info["python"]
    result["versions"] = {name: info["packages"].get(name, {}).get("version") for name in PACKAGES}
    if engine == "mlx_lm.server" and (installed := info["packages"].get("mlx-lm")):
        try:
            result["framing_sha256"] = digest(Path(installed["location"]) / "mlx_lm/generate.py")
        except OSError:
            pass
    if definition is None:
        return {**result, "raw_text_reason": "unsupported_engine"}
    package = definition[0]
    installed = info["packages"].get(package, {})
    _, version, patch = patch_definition(engine, installed.get("version"))
    result["patch_sha256"] = digest(patch)
    if installed.get("version") != version:
        return {**result, "raw_text_reason": "engine_package_absent_or_version_unsupported"}
    try:
        receipt = json.loads(patch_receipt_path(engine, info).read_text())
        files = {name: digest(Path(installed["location"]) / name) for name in patch_sources(patch)}
        verified = (receipt["patch_sha256"] == result["patch_sha256"] and receipt["files"] == files
                    and all(files.get(name) == after for name, (_, after) in SOURCE_PINS.get(version, {}).items()))
    except (OSError, ValueError, KeyError, AttributeError):
        verified = False
    if not verified:
        try:
            result["source_files_sha256"] = {name: digest(Path(installed["location"]) / name)
                                             for name in patch_sources(patch)}
        except OSError:
            pass
        return {**result, "raw_text_reason": "no_verified_patch_receipt"}
    return {**result, "raw_text": "patched_on_disk", "source_files_sha256": files}


def preflight_metadata(session):
    return {
        "status": "passed" if session.preflight is not None else "synthetic",
        "macos_build": session.preflight["build"] if session.preflight else None,
        "preflight_warnings": session.preflight["warnings"] if session.preflight else [],
        "fixture_cross_scan": {
            "status": "passed" if session.static_outputs_checked else "unavailable",
            "fixtures_checked": len(session.checked_fixtures),
        },
        "token_table_sha256": session.output_filter.token_id if session.output_filter is not None else None,
    }


def sandbox_metadata(box):
    stub_files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in sorted(box.stub_dir.iterdir())}
    return {
        "profile_sha256": digest(box.profile_path),
        "stub_sha256": hashlib.sha256(json.dumps(stub_files, sort_keys=True).encode()).hexdigest(),
        "zdot_rc_sha256": {path.name: (hashlib.sha256(str(path.readlink()).encode()).hexdigest()
                                      if path.is_symlink() else digest(path))
                           for path in sorted(box.zdot.glob(".z*"))},
    }


def profile_policy_digest(home_mode):
    # Serialize the exact policy with stable placeholders for its episode-bound
    # paths and port. Actual expanded profiles keep separate per-episode hashes.
    home = Path("/Users/alex") if home_mode == "real" else Path("/private/tmp/mlb-ws/episode/home")
    zdot = Path("/private/tmp/mlb-zdot/episode")
    paths = {"verifier_dir": Path("/private/tmp/mlb-ws/episode/verifier-inputs"),
             "control_socket": Path("/private/tmp/mlb-ctl/episode/s")}
    policies = (profile(home, zdot, 0, **paths),
                profile(home, zdot, 0, stub_dir=disk_stub_path(), disk_inventory=True, **paths))
    return hashlib.sha256("\0".join(policies).encode()).hexdigest()


def run_fingerprint(config):
    fields = ("home_mode", "source", "harness_source_sha256", "model", "engine",
              "thinking", "sampling", "max_tokens", "profile_policy_sha256", "protocol")
    payload = {key: config[key] for key in fields}
    payload["grading_mode"] = config.get("grading_mode", RULE_ONLY)
    payload["verifier_version"] = config.get("verifier_version")
    payload["verifier_source_sha256"] = config.get("verifier_source_sha256")
    payload["token_table_sha256"] = config["preflight"]["token_table_sha256"]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
