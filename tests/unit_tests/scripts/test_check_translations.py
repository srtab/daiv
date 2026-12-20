from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_translations import Catalog, CatalogSet, TranslationCheck

HEADER = """\
# SOME DESCRIPTIVE TITLE.
#, fuzzy
msgid ""
msgstr ""
"Project-Id-Version: PACKAGE VERSION\\n"
"Language: pt\\n"
"""


def catalog(body: str, *, app: str = "sessions", domain: str = "django") -> Catalog:
    return Catalog.parse(HEADER + "\n" + body, language="pt", domain=domain, app=app)


def problems(*catalogs: Catalog) -> list[str]:
    return CatalogSet("pt", catalogs[0].domain, list(catalogs)).problems()


def test_parse_reads_entries_and_skips_the_header_and_obsolete_entries():
    parsed = catalog(
        """\
msgid "Retry"
msgstr "Tentar de novo"

msgctxt "toggle"
msgid "On"
msgstr ""
"Lig"
"ado"

msgid "One run"
msgid_plural "%(count)s runs"
msgstr[0] "Uma execução"
msgstr[1] "%(count)s execuções"

#, fuzzy
#~ msgid "Gone"
#~ msgstr "Foi"
"""
    )

    assert [(entry.msgctxt, entry.msgid, entry.msgid_plural, entry.translations) for entry in parsed.entries] == [
        (None, "Retry", None, ("Tentar de novo",)),
        ("toggle", "On", None, ("Ligado",)),
        (None, "One run", "%(count)s runs", ("Uma execução", "%(count)s execuções")),
    ]


def test_untranslated_and_fuzzy_entries_are_named_and_the_header_is_not():
    parsed = catalog(
        """\
msgid "Retry"
msgstr ""

#, fuzzy, python-format
msgid "Ran %(count)s jobs"
msgstr "Correu %(count)s tarefas"

msgid "One run"
msgid_plural "%(count)s runs"
msgstr[0] "Uma execução"
msgstr[1] ""

msgid "Done"
msgstr "Feito"
""",
        app="chat",
    )

    assert problems(parsed) == [
        'pt/django chat: untranslated: "Retry"',
        'pt/django chat: fuzzy: "Ran %(count)s jobs"',
        'pt/django chat: untranslated: "One run"',
    ]


def test_conflict_names_the_string_and_both_catalogs():
    schedules = catalog('msgid "On"\nmsgstr "Em"\n', app="schedules")
    sessions = catalog('msgid "On"\nmsgstr "Ativas"\n', app="sessions")
    notifications = catalog('msgid "On"\nmsgstr "Em"\n', app="notifications")

    assert problems(schedules, sessions, notifications) == [
        'pt/django: conflict: "On" is "Em" in schedules, notifications; "Ativas" in sessions'
    ]


PLURAL_MERGE_REQUEST = 'msgid "Merge request"\nmsgid_plural "Merge requests"\nmsgstr[0] "Pedido"\nmsgstr[1] "Pedidos"\n'


def conflicts(domain: str, first: str, second: str) -> list[str]:
    found = problems(catalog(first, app="sessions", domain=domain), catalog(second, app="notifications", domain=domain))
    return [problem for problem in found if "conflict" in problem]


@pytest.mark.parametrize(
    "other",
    [
        PLURAL_MERGE_REQUEST,
        'msgctxt "toggle"\nmsgid "Merge request"\nmsgstr "Outro"\n',
        '#, fuzzy\nmsgid "Merge request"\nmsgstr "Outro"\n',
    ],
)
def test_another_key_or_a_fuzzy_entry_is_not_a_conflict(other):
    assert conflicts("django", 'msgid "Merge request"\nmsgstr "Merge request"\n', other) == []


def test_djangojs_singular_and_plural_of_one_msgid_conflict():
    assert conflicts("djangojs", 'msgid "Merge request"\nmsgstr "Merge request"\n', PLURAL_MERGE_REQUEST) == [
        'pt/djangojs: conflict: "Merge request" is "Merge request" in sessions; "Pedido" | "Pedidos" in notifications'
    ]


def test_django_plurals_of_one_msgid_conflict_whatever_their_msgid_plural():
    other = 'msgid "Merge request"\nmsgid_plural "%(count)s merge requests"\nmsgstr[0] "Pedido"\nmsgstr[1] "Vários"\n'

    assert conflicts("django", PLURAL_MERGE_REQUEST, other) == [
        'pt/django: conflict: "Merge request" is "Pedido" | "Pedidos" in sessions; "Pedido" | "Vários" in notifications'
    ]


def test_djangojs_translation_that_breaks_a_placeholder_is_named():
    parsed = catalog(
        """\
msgid "Hello %(name)s"
msgstr "Olá"

msgid "One run"
msgid_plural "%(count)s runs"
msgstr[0] "Uma execução"
msgstr[1] "%(cuont)s execuções"

msgid "%(done)s of %(total)s"
msgstr "%(total)s: %(done)s"

msgid "One file"
msgid_plural "%(count)s files"
msgstr[0] "Um ficheiro"
msgstr[1] "%(count)s ficheiros"

msgid "One run in %(repo)s"
msgid_plural "%(count)s runs in %(repo)s"
msgstr[0] "Uma execução em %(repo)s"
msgstr[1] "%(count)s execuções"
""",
        app="chat",
        domain="djangojs",
    )

    assert problems(parsed) == [
        'pt/djangojs chat: placeholders differ: "Hello %(name)s" -> "Olá"',
        'pt/djangojs chat: placeholders differ: "One run" -> "Uma execução" | "%(cuont)s execuções"',
        'pt/djangojs chat: placeholders differ: "One run in %(repo)s" -> "Uma execução em %(repo)s" | '
        '"%(count)s execuções"',
    ]


def test_django_placeholders_are_left_to_compilemessages():
    assert problems(catalog('msgid "Hello %(name)s"\nmsgstr "Olá"\n')) == []


def test_extraction_warnings_are_every_warning_line():
    output = (
        "processing locale pt\n"
        "./sandbox_envs/static/sandbox_envs/js/repo-ids-editor.js:20: warning: RegExp literal terminated too early\n"
        "./chat/static/chat/js/chat-stream.js:12: warning: unterminated string literal\n"
    )

    assert TranslationCheck.extraction_warnings(output) == [
        "./sandbox_envs/static/sandbox_envs/js/repo-ids-editor.js:20: warning: RegExp literal terminated too early",
        "./chat/static/chat/js/chat-stream.js:12: warning: unterminated string literal",
    ]


def test_makemessages_gets_the_locale_name_of_a_language_code():
    assert TranslationCheck(Path("daiv"), ["pt", "pt-br"]).locale_args == ["-l", "pt", "-l", "pt_BR"]
