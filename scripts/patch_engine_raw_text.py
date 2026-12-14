#!/usr/bin/env python3
"""Apply the pinned non-streaming x_raw_text patch to a worktree-local engine install."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mlb import LOCAL  # noqa: E402
from mlb.home import write_private_json  # noqa: E402
from mlb.provenance import (ENGINE_PATCHES, SOURCE_PINS, digest, engine_install, engine_metadata,  # noqa: E402
                            patch_definition, patch_receipt_path, patch_sources)


def apply_patch(engine, python, *, local=LOCAL):
    package, version, patch = patch_definition(engine)
    try:
        info = engine_install(python)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"raw_text": "unavailable", "reason": "engine_python_probe_failed", "patch_sha256": digest(patch)}
    installed = info["packages"].get(package, {})
    _, version, patch = patch_definition(engine, installed.get("version"))
    if installed.get("version") != version:
        return {"raw_text": "unavailable", "reason": "engine_package_absent_or_version_unsupported",
                "patch_sha256": digest(patch)}
    location = Path(installed["location"]).resolve()
    root = local.resolve()
    names = patch_sources(patch)
    paths = [location / name for name in names]
    if local.is_symlink() or not location.is_relative_to(root) or any(path.resolve() != path for path in paths):
        return {"raw_text": "unavailable", "reason": "package_sources_outside_local_install", "patch_sha256": digest(patch)}

    def run_patch(section, *flags):
        return subprocess.run(["/usr/bin/patch", "--batch", *flags, "-F", "0", "-p0"],
                              cwd=location, input=section, text=True, capture_output=True, check=False)

    try:
        before = {path: path.read_bytes() for path in paths}
    except OSError:
        return {"raw_text": "unavailable", "reason": "engine_source_not_readable", "patch_sha256": digest(patch)}
    source_hashes = {name: digest(path) for name, path in zip(names, paths)}
    pins = SOURCE_PINS.get(version, {})
    if any(source_hashes.get(name) not in (original, patched) for name, (original, patched) in pins.items()):
        return {"raw_text": "unavailable", "reason": "engine_source_hash_mismatch", "patch_sha256": digest(patch)}
    # An older install may have only the original raw-text hunks.
    # Check every hunk before changing any of the files.
    pending = []
    for section in re.split(r"(?m)(?=^--- )", patch.read_text())[1:]:
        header, *hunks = re.split(r"(?m)(?=^@@ )", section)
        for hunk in hunks:
            change = header + hunk
            if run_patch(change, "--dry-run", "--forward").returncode == 0:
                pending.append(change)
            elif run_patch(change, "--dry-run", "--reverse", "--force").returncode != 0:
                return {"raw_text": "unavailable", "reason": "engine_source_did_not_match", "patch_sha256": digest(patch)}
    try:
        for section in pending:
            if run_patch(section, "--forward").returncode != 0:
                raise RuntimeError("patch did not apply")
        for path in paths:
            compile(path.read_bytes(), path.name, "exec")
        if any(digest(location / name) != patched for name, (_, patched) in pins.items()):
            raise RuntimeError("patched source hash differs")
    except (RuntimeError, SyntaxError, OSError):
        for path, contents in before.items():
            path.write_bytes(contents)
        return {"raw_text": "unavailable", "reason": "patch_failed", "patch_sha256": digest(patch)}

    receipt = {"patch_sha256": digest(patch), "files": {name: digest(path) for name, path in zip(names, paths)}}
    write_private_json(patch_receipt_path(engine, info), receipt)
    return engine_metadata(engine, python)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=ENGINE_PATCHES)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    args = parser.parse_args()
    result = apply_patch(args.engine, args.python)
    print(json.dumps({key: value for key, value in result.items() if key != "python"}, indent=2))
    return int(result["raw_text"] == "unavailable")


if __name__ == "__main__":
    sys.exit(main())
