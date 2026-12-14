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

_MAX_WORDS = 1 << 16
_SEQUENCE = re.compile(r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?")
_DOUBLE_QUOTE_ESCAPES = frozenset('$`"\\\n')
_PLAIN_WORD = re.compile(r"[^\\'\"{$`]+")
_DOUBLE_QUOTED_TEXT = re.compile(r'[^"\\$`]+')

#: Text of a word, and whether quoting or an expansion keeps it from brace expansion.
#: Text it does not keep is one character, so the brace scan sees every ``{``, ``,`` and ``}``.
type _Piece = tuple[str, bool]


class WordExpansionError(Exception):
    """A word expands into more words than the policy reads."""


class ShellWord:
    """One word as Parable gives it, read into the words bash passes for it."""

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def expand(self) -> tuple[str, ...]:
        """
        The words bash passes for this one: braces expanded, then quotes and backslashes removed.

        A result that is empty and had no quotes is dropped, as bash drops it.

        Raises:
            WordExpansionError: When braces expand into more than 65536 words.
        """
        if _PLAIN_WORD.fullmatch(self.raw):
            return (self.raw,)
        return tuple("".join(text for text, _ in pieces) for pieces in self._expand_braces(self._read()))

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

    def _expand_braces(self, chars: list[_Piece]) -> list[list[_Piece]]:
        for start, (char, protected) in enumerate(chars):
            if char != "{" or protected:
                continue
            end, commas = self._brace_group(chars, start)
            if end is None:
                continue
            if commas:
                bounds = [start, *commas, end]
                alternatives = [chars[bounds[i] + 1 : bounds[i + 1]] for i in range(len(bounds) - 1)]
            else:
                alternatives = self._sequence(chars[start + 1 : end])
                if alternatives is None:
                    continue
            words: list[list[_Piece]] = []
            for alternative in alternatives:
                words.extend(self._expand_braces(chars[:start] + alternative + chars[end + 1 :]))
                if len(words) > _MAX_WORDS:
                    raise WordExpansionError(f"{self.raw!r} expands into too many words")
            return words
        return [chars] if chars else []

    @staticmethod
    def _brace_group(chars: list[_Piece], start: int) -> tuple[int | None, list[int]]:
        """The index of the ``}`` closing the ``{`` at *start*, and of its top-level commas."""
        depth = 0
        commas: list[int] = []
        for idx in range(start, len(chars)):
            char, protected = chars[idx]
            if protected:
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return idx, commas
            elif char == "," and depth == 1:
                commas.append(idx)
        return None, commas

    def _sequence(self, chars: list[_Piece]) -> list[list[_Piece]] | None:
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
        if abs(high - low) // increment >= _MAX_WORDS:
            raise WordExpansionError(f"{self.raw!r} expands into too many words")
        values = range(low, high + 1, increment) if low <= high else range(low, high - 1, -increment)
        if first_letter:
            return [[(chr(value), False)] for value in values]
        width = max(len(first), len(last)) if re.match(r"-?0\d", first) or re.match(r"-?0\d", last) else 0
        return [[(char, False) for char in f"{value:0{width}d}"] for value in values]
