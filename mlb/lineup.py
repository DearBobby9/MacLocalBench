"""Model lineup and pinned checkpoint tokenizer inputs for the release."""

import json
import re
from pathlib import Path

from . import ROOT

RELEASE_CONFIG = ROOT / "configs" / "models-v0.2.json"
TOKENIZER_FIELDS = {"tokenizer_config_sha256", "chat_template_sha256"}


def load_lineup(path):
    path = Path(path)
    config = json.loads(path.read_text())
    models = []
    for name in config.get("include", ()):
        if Path(name).name != name:
            raise ValueError("List lineup includes as sibling configuration filenames")
        companion = json.loads((path.parent / name).read_text())
        if companion.get("include"):
            raise ValueError("Nested lineup includes are not supported")
        models.extend(companion["models"])
    models.extend(config["models"])
    ids = {row["id"] for row in models}
    if len(ids) != len(models):
        raise ValueError("A lineup must declare each model only once")
    pins = config.get("tokenizer_pins")
    if pins is None and path.resolve() != RELEASE_CONFIG.resolve():
        return models
    if not isinstance(pins, dict) or set(pins) != ids:
        raise ValueError("Pin tokenizer inputs for every model in the release lineup")
    for row in models:
        pin = pins[row["id"]]
        templates = pin.get("chat_template_sha256") if isinstance(pin, dict) else None
        if (not isinstance(templates, dict) or not templates or pin.keys() != TOKENIZER_FIELDS
                or not all(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)
                           for digest in (pin["tokenizer_config_sha256"], *templates.values()))):
            raise ValueError(f"Invalid tokenizer input pins for {row['id']}")
        row.update(pin)
    return models


def local_name(row):
    return row.get("local") or row["repo"].rsplit("/", 1)[-1]


def verify_tokenizer_pins(model, actual):
    if TOKENIZER_FIELDS.isdisjoint(model):
        return
    for field in sorted(TOKENIZER_FIELDS):
        if field not in model or model[field] != actual[field]:
            raise ValueError(f"Tokenizer provenance mismatch for {model['id']}: {field}")



def verify_release_checkpoint(weights, repo, tokenizer, actual_weights):
    matches = [row for row in load_lineup(RELEASE_CONFIG)
               if weights is not None and weights.name == local_name(row) and (not repo or repo == row["repo"])]
    if len(matches) != 1:
        raise ValueError("The model path and repository must match one entry in the release lineup.")
    row = matches[0]
    expected = row.get("weights_sha256")
    if not expected or expected != actual_weights:
        raise ValueError(f"Weights SHA-256 mismatch for {row['id']}.")
    verify_tokenizer_pins(row, tokenizer)
