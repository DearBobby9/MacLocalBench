"""Hash complete fixture trees from independent Python processes."""

import json
import os
import subprocess
import sys

from mlb import ROOT
from mlb.taskbase import load_routes

BUILD_AND_HASH = """
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

root = Path(sys.argv[1])
with patch("time.time", return_value=float(sys.argv[2])):
    from mlb.harness import build_template
    from tasks import TASKS

    suites = {}
    for task in TASKS.values():
        for lang in task.prompts:
            name = f"{task.id}-{lang}"
            template = build_template(task, lang, root / name)
            files = {}
            for path in sorted(template.rglob("*")):
                relative = path.relative_to(template).as_posix()
                if path.is_symlink():
                    files[relative] = ["symlink", str(path.readlink())]
                elif path.is_file():
                    with path.open("rb") as stream:
                        files[relative] = ["file", hashlib.file_digest(stream, "sha256").hexdigest()]
            suites[name] = files
print(json.dumps(suites, ensure_ascii=False))
"""


def fixture_hashes(root, *, epoch, seed):
    result = subprocess.run(
        [sys.executable, "-c", BUILD_AND_HASH, str(root), str(epoch)],
        cwd=ROOT, env={**os.environ, "PYTHONHASHSEED": str(seed)},
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_all_72_fixture_trees_have_identical_raw_file_hashes(tmp_path):
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first = fixture_hashes(first_root, epoch=1796000000, seed=1)
    second = fixture_hashes(second_root, epoch=1796000031, seed=2)

    assert len(first) == len(second) == 72
    assert first.keys() == second.keys()
    changed = {name: sorted(path for path in before.keys() | second[name].keys()
                            if before.get(path) != second[name].get(path))
               for name, before in first.items() if before != second[name]}
    assert not changed

    for lang in ("en", "zh"):
        routes = load_routes(first_root / f"S1-{lang}")
        gzip_headers = [route["body"][:10] for route in routes.values() if route["type"] == "application/gzip"]
        # Deflate, no filename or optional fields, mtime zero, maximum compression, OS unknown (255).
        assert gzip_headers == [bytes.fromhex("1f8b08000000000002ff")] * 2
