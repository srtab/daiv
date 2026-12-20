"""Fail when a shipped language's catalogs are stale, conflicting or broken.

`make check-translations` runs this from daiv/ with makemessages's environment. In a temporary copy of
daiv/, so the working tree's catalogs never change, it refreshes both domains of every language in
settings.LANGUAGES but LANGUAGE_CODE, checks every entry, compiles the catalogs, and prints one line
per problem.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.utils.translation import to_locale

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKEMESSAGES_ARGS = {
    "django": ["--ignore=*/node_modules/*", "--no-location", "--no-wrap"],
    "djangojs": [
        "-d",
        "djangojs",
        "--ignore=*/node_modules/*",
        "--ignore=*/vendor/*",
        "--ignore=*.min.js",
        "--no-location",
        "--no-wrap",
    ],
}
SCRIPT_PLACEHOLDER = re.compile(r"%\(\w+\)s|%s")
MSGSTR_FORM = re.compile(r"msgstr\[(\d+)\]")
ESCAPE = re.compile(r"\\(.)")
ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


@dataclass
class Entry:
    msgctxt: str | None = None
    msgid: str | None = None
    msgid_plural: str | None = None
    msgstr: dict[int, str] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set)

    def gettext_key(self, domain: str) -> tuple[str | None, str | None, bool]:
        """What gettext looks the entry up by: a plural's msgid_plural is no part of it in either domain.

        `JavaScriptCatalog` also lets a plural replace a singular of the same msgid, so in djangojs the two collide.
        """
        return (self.msgctxt, self.msgid, self.msgid_plural is not None and domain == "django")

    @property
    def translations(self) -> tuple[str, ...]:
        return tuple(self.msgstr[form] for form in sorted(self.msgstr))

    @property
    def untranslated(self) -> bool:
        return not all(self.translations or ("",))

    @property
    def fuzzy(self) -> bool:
        return "fuzzy" in self.flags

    def describe(self) -> str:
        text = quote(self.msgid or "")
        return f"{text} (context {quote(self.msgctxt)})" if self.msgctxt is not None else text

    def breaks_script_placeholders(self) -> bool:
        """Whether a translation's placeholders differ from its msgid's.

        A plural's first form may drop some of msgid_plural's, as "One run" drops the count; every other form holds
        them all.
        """
        if self.msgid_plural is None:
            return placeholders(self.msgid or "") != placeholders(self.msgstr.get(0, ""))
        expected = placeholders(self.msgid_plural)
        first, *others = self.translations
        return bool(placeholders(first) - expected) or any(placeholders(form) != expected for form in others)


@dataclass
class Catalog:
    """One app's `.po` file for one language and domain, without its header and obsolete entries."""

    language: str
    domain: str
    app: str
    entries: list[Entry]

    @classmethod
    def parse(cls, text: str, *, language: str, domain: str, app: str) -> Catalog:
        entries: list[Entry] = []
        entry = Entry()
        target: tuple[str, int] = ("", 0)

        def flush() -> Entry:
            if entry.msgid is not None and (entry.msgid or entry.msgctxt is not None):
                entries.append(entry)
            return Entry()

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                entry = flush()
            elif line.startswith("#~"):
                continue
            elif line.startswith("#"):
                if entry.msgstr:
                    entry = flush()
                if line.startswith("#,"):
                    entry.flags.update(flag.strip() for flag in line[2:].split(","))
            elif line.startswith('"'):
                append(entry, target, unquote(line))
            else:
                keyword, _, value = line.partition(" ")
                if keyword in ("msgctxt", "msgid") and entry.msgstr:
                    entry = flush()
                form = MSGSTR_FORM.fullmatch(keyword)
                target = ("msgstr", int(form[1])) if form else (keyword, 0)
                if keyword in ("msgctxt", "msgid", "msgid_plural", "msgstr") or form:
                    set_field(entry, target, unquote(value))
        flush()
        return cls(language=language, domain=domain, app=app, entries=entries)


class CatalogSet:
    """Every app's catalog of one language and domain, which gettext merges into one."""

    def __init__(self, language: str, domain: str, catalogs: list[Catalog]) -> None:
        self.language = language
        self.domain = domain
        self.catalogs = catalogs

    def problems(self) -> list[str]:
        problems = []
        translations: dict[tuple, dict[tuple[str, ...], list[str]]] = defaultdict(lambda: defaultdict(list))
        for catalog in self.catalogs:
            label = f"{self.language}/{self.domain} {catalog.app}"
            for entry in catalog.entries:
                if entry.untranslated:
                    problems.append(f"{label}: untranslated: {entry.describe()}")
                    continue
                if entry.fuzzy:
                    problems.append(f"{label}: fuzzy: {entry.describe()}")
                if self.domain == "djangojs" and entry.breaks_script_placeholders():
                    shown = " | ".join(quote(form) for form in entry.translations)
                    problems.append(f"{label}: placeholders differ: {entry.describe()} -> {shown}")
                if not entry.fuzzy:
                    translations[entry.gettext_key(self.domain)][entry.translations].append(catalog.app)
        for key, by_translation in translations.items():
            if len(by_translation) > 1:
                described = Entry(msgctxt=key[0], msgid=key[1]).describe()
                shown = "; ".join(
                    f"{' | '.join(quote(form) for form in forms)} in {', '.join(apps)}"
                    for forms, apps in by_translation.items()
                )
                problems.append(f"{self.language}/{self.domain}: conflict: {described} is {shown}")
        return problems


class TranslationCheck:
    """Refreshes the catalogs in a copy of daiv/, then checks and compiles them."""

    def __init__(self, copy: Path, languages: list[str]) -> None:
        self.copy = copy
        self.languages = languages
        python_path = [str(copy), *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))]
        self.env = {**os.environ, "PYTHONPATH": os.pathsep.join(python_path)}
        self.locale_args = [arg for code in languages for arg in ("-l", to_locale(code))]

    @staticmethod
    def extraction_warnings(output: str) -> list[str]:
        return [line.strip() for line in output.splitlines() if "warning:" in line]

    def run(self) -> list[str]:
        problems = self.refresh()
        for code in self.languages:
            for domain in MAKEMESSAGES_ARGS:
                problems.extend(CatalogSet(code, domain, self.catalogs(code, domain)).problems())
        return problems + self.compile()

    def refresh(self) -> list[str]:
        problems = []
        for domain, args in MAKEMESSAGES_ARGS.items():
            result = self.django("makemessages", *args, *self.locale_args)
            problems.extend(f"{domain} extraction: {line}" for line in self.extraction_warnings(result.stdout))
            problems.extend(f"{domain} extraction: {line}" for line in self.extraction_warnings(result.stderr))
            if result.returncode:
                problems.append(f"{domain} extraction failed: {self.readable(result.stderr)}")
        return problems

    def catalogs(self, code: str, domain: str) -> list[Catalog]:
        return [
            Catalog.parse(path.read_text(encoding="utf-8"), language=code, domain=domain, app=path.parents[3].name)
            for path in sorted(self.copy.glob(f"*/locale/{to_locale(code)}/LC_MESSAGES/{domain}.po"))
        ]

    def compile(self) -> list[str]:
        result = self.django("compilemessages", "--ignore=.*", *self.locale_args)
        if not result.returncode:
            return []
        return [f"compilemessages: {line}" for line in self.readable(result.stderr).splitlines() if line.strip()]

    def django(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "django", *args],
            cwd=self.copy,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def readable(self, output: str) -> str:
        return output.replace(f"{self.copy}{os.sep}", "").strip()


def quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return ESCAPE.sub(lambda match: ESCAPES.get(match[1], match[1]), value)


def set_field(entry: Entry, target: tuple[str, int], value: str) -> None:
    name, form = target
    if name == "msgstr":
        entry.msgstr[form] = value
    else:
        setattr(entry, name, value)


def append(entry: Entry, target: tuple[str, int], value: str) -> None:
    name, form = target
    if name == "msgstr":
        entry.msgstr[form] = entry.msgstr.get(form, "") + value
    elif name in ("msgctxt", "msgid", "msgid_plural"):
        setattr(entry, name, (getattr(entry, name) or "") + value)


def placeholders(text: str) -> Counter[str]:
    return Counter(SCRIPT_PLACEHOLDER.findall(text))


def copy_daiv(destination: Path) -> Path:
    """Copy daiv/'s tracked and untracked, not ignored, files; return the copy's daiv/."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "daiv"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode()
    for name in filter(None, listed.split("\0")):
        source = REPO_ROOT / name
        if source.is_file():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return destination / "daiv"


def main() -> int:
    languages = [code for code, _name in settings.LANGUAGES if code != settings.LANGUAGE_CODE]
    if not languages:
        print("check-translations: no language besides the source language to check.")
        return 0
    with tempfile.TemporaryDirectory(prefix="daiv-check-translations-") as temporary:
        check = TranslationCheck(copy_daiv(Path(temporary)), languages)
        problems = check.run()
        catalogs = sum(len(check.catalogs(code, domain)) for code in languages for domain in MAKEMESSAGES_ARGS)
    for problem in problems:
        print(problem)
    if problems:
        print(f'check-translations: {len(problems)} lines above; CONTRIBUTING.md "Translations" says what to do.')
        return 1
    print(f"check-translations: {', '.join(languages)} current in {catalogs} catalogs, django and djangojs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
