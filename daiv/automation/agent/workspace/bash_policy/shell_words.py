"""
What bash passes a program for a word, as far as the word alone decides it.

Parable keeps each word as written. Before bash runs a command it expands braces (``git {push,}``
is ``git push``) and removes quotes and backslashes (``'git' "push"`` and ``\\git p\\ush`` are
``git push``), decoding ``$'…'`` on the way. Neither step depends on anything but the word, so the
command policy matches their result. Expansions that depend on the run, such as ``$VAR``, ``$(…)``
and globs, stay as written.
"""

from __future__ import annotations

import re

from parable import Word, _find_cmdsub_end, _skip_backtick

_MAX_EXPANSION = 1 << 20
_SEQUENCE = re.compile(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?")
_DOUBLE_QUOTE_ESCAPES = frozenset('$`"\\\n')
_PLAIN_WORD = re.compile(r"[^\\'\"{$`]+")
_DOUBLE_QUOTED_TEXT = re.compile(r'[^"\\$`]+')

#: Text of a word, and whether quoting or an expansion keeps it from brace expansion.
#: Text it does not keep is one character, so the brace scan sees every ``{``, ``,`` and ``}``.
type _Piece = tuple[str, bool]


class WordExpansionError(Exception):
    """A command's words expand into more words than the policy reads."""


class ExpansionBudget:
    """
    The text the words of one command may still expand into, each word counting one character more.

    Brace expansion spends it on every list of pieces it builds, so its work stays within the budget.
    """

    def __init__(self, size: int = _MAX_EXPANSION) -> None:
        self.left = size

    def spend(self, size: int, source: str) -> None:
        """
        Spend *size* characters, and one for their word, of what *source* expands into.

        Raises:
            WordExpansionError: When that is more than is left.
        """
        self.ensure(size + 1, source)
        self.left -= size + 1

    def ensure(self, size: int, source: str) -> None:
        """
        Check that *size* characters of what *source* expands into are left to spend.

        Raises:
            WordExpansionError: When they are not.
        """
        if size > self.left:
            raise WordExpansionError(f"{source!r} expands into too many words")


class ShellWord:
    """One word as Parable gives it, read into the words bash passes for it."""

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def expand(self, budget: ExpansionBudget | None = None) -> tuple[str, ...]:
        """
        The words bash passes for this one: braces expanded, then quotes and backslashes removed.

        A result that is empty and had no quotes is dropped, as bash drops it.

        Args:
            budget: What the words of its command may still expand into; a full one when not given.

        Raises:
            WordExpansionError: When the words expand into more than *budget* holds.
        """
        if budget is None:
            budget = ExpansionBudget()
        if _PLAIN_WORD.fullmatch(self.raw):
            budget.spend(len(self.raw), self.raw)
            return (self.raw,)
        return tuple("".join(text for text, _ in pieces) for pieces in self._expand_braces(self._read(), budget))

    def unquoted(self) -> str:
        """The word with quotes and backslashes removed and its braces kept, as a here-string passes it."""
        return "".join(text for text, _ in self._read())

    def _read(self) -> list[_Piece]:
        raw = self.raw
        pieces: list[_Piece] = []
        idx = 0
        while idx < len(raw):
            char = raw[idx]
            if char == "\\":
                if raw[idx + 1 : idx + 2] != "\n":
                    pieces.append((raw[idx + 1 : idx + 2] or "\\", True))
                idx += 2
            elif char == "'":
                end = raw.find("'", idx + 1)
                end = len(raw) if end < 0 else end
                pieces.append((raw[idx + 1 : end], True))
                idx = end + 1
            elif raw.startswith("$$", idx) and not raw.startswith("$${", idx):
                pieces += (("$", False), ("$", False))
                idx += 2
            elif raw.startswith("$'", idx):
                end = self._closing_ansi_c_quote(idx + 2)
                decoded = Word("")._ansi_c_to_bytes(raw[idx + 2 : end]).decode("utf-8", errors="replace")
                pieces.append((decoded, True))
                idx = end + 1
            elif char == '"' or raw.startswith('$"', idx):
                idx = self._read_double_quoted(idx + 2 if char == "$" else idx + 1, pieces)
            elif self._starts_expansion(idx):
                end = self._expansion_end(idx)
                pieces.append((raw[idx:end], True))
                idx = end
            else:
                pieces.append((char, False))
                idx += 1
        return pieces

    def _read_double_quoted(self, idx: int, pieces: list[_Piece]) -> int:
        raw = self.raw
        text: list[str] = []
        while idx < len(raw) and raw[idx] != '"':
            if run := _DOUBLE_QUOTED_TEXT.match(raw, idx):
                text.append(run.group())
                idx = run.end()
            elif raw[idx] == "\\" and raw[idx + 1 : idx + 2] in _DOUBLE_QUOTE_ESCAPES:
                text.append("" if raw[idx + 1] == "\n" else raw[idx + 1])
                idx += 2
            elif self._starts_expansion(idx):
                end = self._expansion_end(idx)
                text.append(raw[idx:end])
                idx = end
            else:
                text.append(raw[idx])
                idx += 1
        pieces.append(("".join(text), True))
        return idx + 1

    def _closing_ansi_c_quote(self, idx: int) -> int:
        """The index of the ``'`` closing a ``$'…'`` opened before *idx*, which ``\\'`` does not."""
        raw = self.raw
        while idx < len(raw) and raw[idx] != "'":
            idx += 2 if raw[idx] == "\\" else 1
        return idx

    def _starts_expansion(self, idx: int) -> bool:
        return self.raw.startswith(("$(", "${", "`"), idx)

    def _expansion_end(self, idx: int) -> int:
        """The index just past the ``$(…)``, ``${…}`` or backquoted expansion starting at *idx*."""
        raw = self.raw
        if raw[idx] == "`":
            return _skip_backtick(raw, idx)
        if raw[idx + 1] == "(":
            return min(_find_cmdsub_end(raw, idx + 2), len(raw))
        depth = 0
        end = idx + 1
        while end < len(raw):
            char = raw[end]
            if char == "\\":
                end += 2
                continue
            if char in "'\"":
                end = raw.find(char, end + 1)
                if end < 0:
                    return len(raw)
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return end + 1
            end += 1
        return len(raw)

    def _expand_braces(self, chars: list[_Piece], budget: ExpansionBudget) -> list[list[_Piece]]:
        budget.spend(len(chars), self.raw)
        for start, (end, commas) in sorted(self._brace_groups(chars).items()):
            if commas:
                bounds = [start, *commas, end]
                alternatives = [chars[bounds[i] + 1 : bounds[i + 1]] for i in range(len(bounds) - 1)]
            else:
                alternatives = self._sequence(chars[start + 1 : end], budget)
                if alternatives is None:
                    continue
            words: list[list[_Piece]] = []
            for alternative in alternatives:
                words.extend(self._expand_braces(chars[:start] + alternative + chars[end + 1 :], budget))
            return words
        return [chars] if chars else []

    @staticmethod
    def _brace_groups(chars: list[_Piece]) -> dict[int, tuple[int, list[int]]]:
        """
        Each ``{`` that may start an expansion, by index, with the index of the ``}`` closing it and of
        its top-level commas. A group with no comma is left out when it holds another, as no sequence does.
        """
        groups: dict[int, tuple[int, list[int]]] = {}
        open_groups: list[tuple[int, list[int]]] = []
        holding: set[int] = set()
        for idx, (char, protected) in enumerate(chars):
            if protected:
                continue
            if char == "{":
                if open_groups:
                    holding.add(open_groups[-1][0])
                open_groups.append((idx, []))
            elif char == "}" and open_groups:
                start, commas = open_groups.pop()
                if commas or start not in holding:
                    groups[start] = (idx, commas)
            elif char == "," and open_groups:
                open_groups[-1][1].append(idx)
        return groups

    def _sequence(self, chars: list[_Piece], budget: ExpansionBudget) -> list[list[_Piece]] | None:
        """The terms of a ``{x..y[..step]}`` sequence, or ``None`` when *chars* is not one."""
        if any(protected for _, protected in chars):
            return None
        match = _SEQUENCE.fullmatch("".join(char for char, _ in chars))
        if match is None:
            return None
        first, last, step, first_letter, last_letter, letter_step = match.groups()
        if first_letter:
            low, high, step = ord(first_letter), ord(last_letter), letter_step
        else:
            low, high = int(first), int(last)
        increment = abs(int(step or 1)) or 1
        # Each term is at least one character, and its word counts one more.
        budget.ensure(2 * (abs(high - low) // increment + 1), self.raw)
        values = range(low, high + 1, increment) if low <= high else range(low, high - 1, -increment)
        if first_letter:
            return [[(chr(value), False)] for value in values]
        width = max(len(first), len(last)) if re.match(r"-?0\d", first) or re.match(r"-?0\d", last) else 0
        return [[(char, False) for char in f"{value:0{width}d}"] for value in values]
