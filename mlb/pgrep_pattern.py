"""Small, bounded subset of the BSD pgrep expression language."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Atom:
    kind: str
    value: str = ""
    ranges: tuple = ()
    negated: bool = False
    repeat: str = ""

    def accepts(self, char):
        if self.kind == ".":
            return True
        if self.kind == "class":
            return any(low <= char <= high for low, high in self.ranges) != self.negated
        return self.kind == "literal" and char == self.value


class Pattern:
    def __init__(self, pattern):
        if not pattern or len(pattern) > 256:
            raise ValueError("unsupported pattern")
        choices, atoms = [], []
        index = 0
        while index < len(pattern):
            char = pattern[index]
            index += 1
            if char == "|":
                if not atoms:
                    raise ValueError("empty alternative")
                choices.append(atoms)
                atoms = []
                continue
            if char in "*?+](){}":
                raise ValueError("unexpected pattern operator")
            if char == "\\":
                if index == len(pattern):
                    raise ValueError("missing escaped character")
                atom = Atom("literal", value=pattern[index])
                index += 1
            elif char == "[":
                atom, index = self._character_class(pattern, index)
            else:
                atom = Atom(char) if char in ".^$" else Atom("literal", value=char)
            quantifier = pattern[index:index + 1]
            if quantifier and quantifier in "*+?":
                if atom.kind in "^$":
                    raise ValueError("cannot repeat an anchor")
                atom = Atom(atom.kind, atom.value, atom.ranges, atom.negated, quantifier)
                index += 1
            atoms.append(atom)
        if not atoms:
            raise ValueError("empty alternative")
        self.choices = (*choices, atoms)

    @staticmethod
    def _character_class(pattern, index):
        negated = pattern[index:index + 1] == "^"
        index += negated
        values = []
        while index < len(pattern) and pattern[index] != "]":
            char = pattern[index]
            index += 1
            if char == "\\" and index < len(pattern):
                values.append((pattern[index], True))
                index += 1
            elif char in "[\\":
                raise ValueError("unsupported character class")
            else:
                values.append((char, False))
        if index == len(pattern) or not values:
            raise ValueError("unterminated or empty character class")
        step, ranges = 0, []
        while step < len(values):
            low = high = values[step][0]
            if step + 2 < len(values) and values[step + 1] == ("-", False):
                high = values[step + 2][0]
                if high < low:
                    raise ValueError("reversed character range")
                step += 2
            ranges.append((low, high))
            step += 1
        return Atom("class", ranges=tuple(ranges), negated=negated), index + 1

    @staticmethod
    def _match(atoms, value, exact, check_time):
        active = set()
        end = len(value)
        for offset in range(end + 1):
            if offset % 64 == 0:
                check_time()
            if not exact or offset == 0:
                active.add(0)
            following = set()
            for index, atom in enumerate(atoms):
                if index not in active:
                    continue
                if atom.repeat in {"*", "?"} or atom.kind == "^" and offset == 0 or atom.kind == "$" and offset == end:
                    active.add(index + 1)
                if offset < end and atom.accepts(value[offset]):
                    if atom.repeat in {"*", "+"}:
                        following.add(index)
                    if atom.repeat != "*":
                        following.add(index + 1)
            if len(atoms) in active and (not exact or offset == end):
                return True
            if exact and not following:
                return False
            active = following
        return False

    def matches(self, value, exact, check_time):
        return any(self._match(atoms, value, exact, check_time) for atoms in self.choices)
