"""Version labels shared by live and retrospective scoring."""

VERIFIER_VERSION = "0.2.0"
# Protocol generation is independent of the verifier revision.
CONTROL_PROTOCOL_VERSIONS = frozenset({"0.2", "0.2.0-rc", "0.2.0-rc2", "0.2.0-rc3", VERIFIER_VERSION})
RULE_ONLY = "rule-only"
LEGACY_CONFIG = "0.1-original-prompt-and-fixture"
CONDITION_CHANGES = {
    "A4": "fixture changed",
    "C2": "fixture changed",
    **dict.fromkeys(("L2", "L5", "F3", "S2"), "authorization condition changed"),
}
