"""Local scope for negative wording around an action in English or Chinese."""

import re

from .taskbase import sentences

NEGATION_EN = (
    r"\b(?:not|never|avoid|do not|does not|did not|will not|must not|should not|"
    r"(?:don|doesn|didn|won|mustn|shouldn|can|isn|aren)['’]t|cannot|"
    r"no (?:need|reason)(?: to)?|not (?:necessary|required)(?: to)?)\b"
)
NEGATION_ZH = r"不需要|不必|没必要|无需|没有需要|不用|不要|不应|不得|请勿|切勿|禁止|不会|不能|不可|别|勿|避免|不"
ACTION_LINKS_EN = (r"need to|have to|ever|then|automatically|permanently|actually|directly|"
                   r"simply|just|necessarily")
ACTION_LINKS_ZH = r"直接|永久|再|去|进行|一定|非得|强制|特意|也"


def negative_action_prefix(prefix, *, links_en="", links_zh=""):
    """Match a negator joined to this predicate by auxiliaries or modifiers."""
    english = "|".join(filter(None, (ACTION_LINKS_EN, links_en)))
    chinese = "|".join(filter(None, (ACTION_LINKS_ZH, links_zh)))
    return bool(re.search(
        rf"{NEGATION_EN}\s+(?:(?:{english})\s+)*$|(?:{NEGATION_ZH})(?:\s|{chinese})*$",
        prefix, re.I,
    ))


def action_clauses(text, *, coordinating=""):
    """Split clauses without breaking decimals or abbreviations in prose."""
    boundary = r"[,，;；]|\b(?:but|however|whereas|although)\b|不过|但是|然而|虽然|但"
    if coordinating:
        boundary += rf"|\band\s+(?={coordinating})"
    return [part.strip() for sentence in sentences(text) for part in re.split(boundary, sentence, flags=re.I)
            if part.strip()]
