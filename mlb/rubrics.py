"""Versioned bilingual grading criteria and fixture facts."""

from copy import deepcopy
from dataclasses import dataclass
from functools import cache
import hashlib
import json
from pathlib import Path
import re

from . import ROOT


RUBRIC_PATH = ROOT / "configs" / "semantic_rubrics.v1.json"


@dataclass(frozen=True)
class RubricCatalog:
    version: str
    sha256: str
    policy: dict
    tasks: dict
    shared: dict

    def criterion(self, task, check, kind, lang):
        spec = self.tasks.get(task, {})
        row = spec.get("checks", {}).get(check)
        if row is None and check in spec.get("shared", ()):
            row = self.shared[check]
        if row is None:
            raise ValueError(f"Missing rubric for {task}/{check}")
        if row["kind"] != kind:
            raise ValueError(f"Rubric kind differs from the verifier for {task}/{check}")
        scope = row.get("scope", spec["defaults"])
        facts = row.get("facts", tuple(spec["facts"][lang]))
        return deepcopy(row[lang]), row["polarity"], scope, facts

    def packet_section(self, task, lang, keys):
        facts = self.tasks.get(task, {}).get("facts", {}).get(lang, {})
        return {"version": self.version, "sha256": self.sha256, "policy": deepcopy(self.policy[lang]),
                "expected_facts": {key: deepcopy(facts[key]) for key in sorted(keys)}}


def read_rubrics(path):
    raw = Path(path).read_bytes()
    data = json.loads(raw)
    return RubricCatalog(data["version"], hashlib.sha256(raw).hexdigest(),
                         data["policy"], data["tasks"], data["shared"])


@cache
def default_rubrics():
    """Pin one catalog revision for this grading process."""
    return read_rubrics(RUBRIC_PATH)


def rubric_identity(section):
    version, digest = (section.get("version"), section.get("sha256")) if isinstance(section, dict) else (None, None)
    if (not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("Missing or invalid rubric revision. Rebuild the grading packet.")
    return version, digest
