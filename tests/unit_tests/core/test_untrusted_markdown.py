from __future__ import annotations

import time

import pytest
from bs4 import BeautifulSoup

from core.untrusted_markdown import FileAddresses, UntrustedMarkdown


class _Files(FileAddresses):
    PATHS = ("SKILL.md", "references/a.md", "references/b.md", "my file.md", "assets/logo.png")

    def has(self, path: str) -> bool:
        return path in self.PATHS

    def page_url(self, path: str) -> str:
        return f"/page?file={path}"

    def image_url(self, path: str) -> str | None:
        return f"/raw/{path}" if path.endswith(".png") else None


def _render(text: str, *, path: str = "SKILL.md", fold: bool = False):
    return UntrustedMarkdown(text, path=path, addresses=_Files()).render(fold=fold)


def _soup(text: str, **options) -> BeautifulSoup:
    return BeautifulSoup(_render(text, **options).opening, "html.parser")


class TestHtml:
    @pytest.mark.parametrize(
        "text",
        [
            "<script>alert(1)</script>",
            "<img src=x onerror=alert(1)>",
            "text <b onclick=alert(1)>b</b> text",
            "<div>\n\n<iframe src='https://evil.example'></iframe>\n\n</div>",
            "<!-- <script>alert(1)</script> -->",
            "<svg><style><img src=x onerror=alert(1)></style></svg>",
            "- item <form action=//evil.example><input>",
            "| a |\n|---|\n| <img src=x onerror=alert(1)> |",
            '<https://evil.example/"onmouseover=alert(1)>',
        ],
    )
    def test_shows_as_text(self, text):
        soup = _soup(text)

        allowed = {"p", "ul", "li", "table", "thead", "tbody", "tr", "th", "td", "a", "span"}
        assert {element.name for element in soup.find_all()} <= allowed
        assert not [name for element in soup.find_all() for name in element.attrs if name.startswith("on")]
        if "evil.example/" not in text:
            assert any(word in soup.get_text() for word in ("<script>", "<img", "<b onclick", "<iframe", "<form"))

    def test_an_entity_is_its_character_and_never_markup(self):
        soup = _soup("&lt;script&gt; and &copy;")

        assert soup.get_text().strip() == "<script> and ©"
        assert soup.find("script") is None


class TestLinks:
    @pytest.mark.parametrize(
        "address",
        [
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "&#106;avascript:alert(1)",
            "javascript&colon;alert(1)",
            "java&#10;script:alert(1)",
            "java\\script:alert(1)",
            "java script:alert(1)",
            "javascript :alert(1)",
            "&#1;javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:x",
            "file:///etc/passwd",
            "mailto:a@b.example",
            "//evil.example",
            "/\\evil.example",
            "\\\\evil.example",
            "/dashboard/",
            "https:evil.example",
            "http://",
            "http://[bad",
            "?file=other",
            "../../etc/passwd",
            "missing.md",
            "#missing",
        ],
    )
    @pytest.mark.parametrize("form", ["[text]({})", "[text][r]\n\n[r]: {}", "[text](<{}>)"])
    def test_of_any_other_kind_are_text(self, address, form):
        soup = _soup(form.format(address))

        assert soup.find("a") is None
        assert "text" in soup.get_text()

    @pytest.mark.parametrize("text", ["[text](https://a.example/x?y=1&z=2)", "<https://a.example/x?y=1&z=2>"])
    def test_to_the_web_open_in_a_new_tab_without_the_opener(self, text):
        link = _soup(text).find("a")

        assert link["href"] == "https://a.example/x?y=1&z=2"
        assert (link["target"], set(link["rel"])) == ("_blank", {"noopener", "noreferrer"})

    @pytest.mark.parametrize(
        ("written", "path", "expected"),
        [
            ("references/a.md", "SKILL.md", "references/a.md"),
            ("./references/a.md", "SKILL.md", "references/a.md"),
            ("b.md", "references/a.md", "references/b.md"),
            ("../SKILL.md", "references/a.md", "SKILL.md"),
            ("references/b.md", "references/a.md", "references/b.md"),
        ],
        ids=["from-the-top", "dotted", "a-sibling", "up", "from-the-top-inside-a-folder"],
    )
    def test_to_a_file_of_the_set_name_it(self, written, path, expected):
        link = _soup(f"[text]({written}#Some%20Part)", path=path).find("a")

        assert link["data-file"] == expected
        assert link["href"] == f"/page?file={expected}#file--some-part"
        assert not link.has_attr("target")

    @pytest.mark.parametrize("written", ["<my file.md>", "my file.md", "my%20file.md"])
    def test_a_file_can_have_a_space_in_its_name(self, written):
        assert _soup(f"[text]({written})").find("a")["data-file"] == "my file.md"

    def test_to_a_heading_lead_to_its_prefixed_id(self):
        soup = _soup("[go](#two-words)\n\n# Two words\n\n# Two words")

        assert [heading["id"] for heading in soup.find_all("h1")] == ["file--two-words", "file--two-words-1"]
        assert soup.find("a")["href"] == "#file--two-words"

    def test_a_link_cannot_name_a_file_itself(self):
        soup = _soup('<a data-file="x" href="https://a.example">x</a>')

        assert soup.find("a") is None


class TestImages:
    def test_of_the_set_come_from_its_address(self):
        assert _soup("![Logo](../assets/logo.png)", path="references/a.md").find("img").attrs == {
            "src": "/raw/assets/logo.png",
            "alt": "Logo",
        }

    @pytest.mark.parametrize(
        "address",
        [
            "https://evil.example/x.png",
            "//evil.example/x.png",
            "data:image/png;base64,AAAA",
            "references/a.md",
            "missing.png",
            "/raw/assets/logo.png",
        ],
    )
    @pytest.mark.parametrize("form", ["![Alt text]({})", "![Alt text][r]\n\n[r]: {}"])
    def test_of_anywhere_else_are_their_text(self, address, form):
        soup = _soup(form.format(address))

        assert soup.find("img") is None
        assert "Alt text" in soup.get_text()


class TestParts:
    TEXT = "Opening\n\n# Title\n\n## One\n\na\nb\n\n### Deeper\n\n## Two\n\n```\n## Not one\n```\n"

    def test_there_is_one_per_second_level_heading_with_its_lines(self):
        rendered = _render(self.TEXT, fold=True)

        assert "Opening" in rendered.opening
        assert "Title" in rendered.opening
        assert [part[:3] for part in rendered.parts] == [("One", "file--one", 4), ("Two", "file--two", 3)]
        assert "Deeper" in rendered.parts[0].html
        assert "## Not one" in rendered.parts[1].html

    def test_a_reference_reaches_across_them(self):
        rendered = _render("## One\n\n[text][r]\n\n## Two\n\n[r]: https://a.example\n", fold=True)

        assert 'href="https://a.example"' in rendered.parts[0].html

    @pytest.mark.parametrize(
        "text",
        ["## Only one\n\ntext", "## One\n\ntext\n\nTwo\n---\n\n## Three\n", "> ## One\n\n## Two\n\n- ## Three\n"],
        ids=["one", "an-underlined-one", "a-quoted-one"],
    )
    def test_it_shows_whole_when_they_can_t_be_told(self, text):
        rendered = _render(text, fold=True)

        assert rendered.parts == ()
        assert "One" in rendered.opening or "Only one" in rendered.opening

    def test_the_file_cannot_write_the_mark_that_splits_it(self):
        rendered = _render("## One\n\n<part-0123></part-0123>\n\n## Two\n", fold=True)

        assert len(rendered.parts) == 2
        assert "&lt;part-0123&gt;" in rendered.parts[0].html

    def test_unfolded_it_is_whole(self):
        assert _render(self.TEXT).parts == ()


class TestLists:
    def test_follow_a_paragraph_and_nest_by_two_spaces(self):
        soup = _soup("Steps:\n- one\n  - deeper\n- two\n")

        assert len(soup.select("p + ul > li")) == 2
        assert soup.select_one("ul ul li").get_text(strip=True) == "deeper"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("- a\n  - b\n    - c\n  - d\n- e", [("a", [("b", ["c"]), "d"]), "e"]),
            ("  - a\n  - b\n  - c", ["a", "b", "c"]),
            ("1. a\n   1. b\n   2. c\n2. d", [("a", ["b", "c"]), "d"]),
            ("- a\n    - b\n        - c\n- d", [("a", [("b", ["c"])]), "d"]),
            ("- a\n\n  - b\n\n    - c\n\n- d", [("a", [("b", ["c"])]), "d"]),
        ],
        ids=["two-spaces", "all-indented", "numbers", "four-spaces", "blank-lines"],
    )
    def test_each_item_is_as_deep_as_its_indent_says(self, text, expected):
        def items(of):
            return [
                (item.find(string=str.strip).strip(), items(nested))
                if (nested := item.find(["ul", "ol"]))
                else item.get_text(strip=True)
                for item in of.find_all("li", recursive=False)
            ]

        [outer] = _soup(text).find_all(["ul", "ol"], recursive=False)

        assert items(outer) == expected

    def test_a_number_interrupts_a_paragraph_only_as_one(self):
        assert _soup("It was in\n2024. A good year").find("ol") is None
        assert len(_soup("Steps:\n1. a\n2. b").select("p + ol > li")) == 2

    def test_steps_keep_their_numbers_past_what_stands_between_them(self):
        lists = _soup("1. a\n\n```sh\nmake\n```\n\n2. b").find_all("ol")

        assert [steps.get("start") for steps in lists] == [None, "2"]

    def test_numbers_can_end_in_a_bracket(self):
        assert [item.get_text() for item in _soup("1) a\n2) b").select("ol > li")] == ["a", "b"]

    @pytest.mark.parametrize(
        "text",
        ["1. a\n   - x\n\n   then\n2. b", "1. a\n\n   then\n\n2. b", "- a\n\n  then\n- b"],
        ids=["after-a-nested-list", "spaced-out", "bullets"],
    )
    def test_a_later_paragraph_stays_in_its_item_and_the_next_item_follows(self, text):
        [items] = _soup(text).find_all(["ol", "ul"], recursive=False)

        first, second = items.find_all("li", recursive=False)
        assert [paragraph.get_text() for paragraph in first.find_all("p", recursive=False)] == ["a", "then"]
        assert second.get_text(strip=True) == "b"

    @pytest.mark.parametrize(
        "text",
        [
            "1. a\n   ```sh\n   # one\n\n   - <b>\n     two\n   ```\n2. b",
            "1. a\n\n   ~~~\n   # one\n\n   - <b>\n     two\n   ~~~\n\n2. b",
        ],
        ids=["tight", "spaced-out"],
    )
    def test_fenced_code_in_an_item_keeps_its_lines(self, text):
        [items] = _soup(text).find_all("ol", recursive=False)

        first, second = items.find_all("li", recursive=False)
        assert first.select_one("pre > code").get_text() == "# one\n\n- <b>\n  two\n"
        assert second.get_text(strip=True) == "b"

    def test_unclosed_code_in_an_item_ends_with_it(self):
        rendered = _render("- a\n  ```\n  code\n## One\n\ntext\n\n## Two\n", fold=True)

        assert [part.title for part in rendered.parts] == ["One", "Two"]


class TestFences:
    @pytest.mark.parametrize(
        ("opening", "closing"),
        [('```json title="a.json"', "```"), ("```sh", "````"), ("~~~ a`b", "~~~"), ("  ```sh", "  ```")],
        ids=["more-than-a-language", "closed-by-a-longer-one", "tildes", "indented"],
    )
    def test_code_is_code_and_what_follows_is_not(self, opening, closing):
        rendered = _render(f"## One\n{opening}\n## x\n\ny\n{closing}\nafter\n\n## Two\n", fold=True)

        assert [part[:3] for part in rendered.parts] == [("One", "file--one", 6), ("Two", "file--two", 0)]
        soup = BeautifulSoup(rendered.parts[0].html, "html.parser")
        assert soup.select_one("pre > code").get_text().split() == ["##", "x", "y"]
        assert soup.select_one("pre + p").get_text() == "after"

    def test_one_that_is_never_closed_swallows_nothing(self):
        rendered = _render("## One\n\n```\ncode\n```\n```\n\n## Two\n\ntext", fold=True)

        assert [part.title for part in rendered.parts] == ["One", "Two"]

    def test_deeper_fences_are_code_of_the_one_around_them(self):
        soup = _soup("```md\n1. a\n    ```sh\n    x\n    ```\n```\n\nafter")

        assert soup.select_one("pre > code").get_text() == "1. a\n    ```sh\n    x\n    ```\n"


class TestQuotes:
    @pytest.mark.parametrize("indent", ["", "  "], ids=["alone", "in-an-item"])
    def test_hold_nested_lists_and_code(self, indent):
        quote = ["> - a", ">   - b", ">", "> ```sh", "> x", ">", "> y", "> ```"]
        text = "\n".join(f"{indent}{line}" for line in quote)

        soup = _soup(f"- item\n\n{text}" if indent else text)

        assert soup.select_one("blockquote ul ul li").get_text(strip=True) == "b"
        assert soup.select_one("blockquote pre > code").get_text() == "x\n\ny\n"

    def test_end_where_a_list_begins(self):
        assert len(_soup("> q\n- a\n- b").select("blockquote + ul > li")) == 2


class TestTables:
    def test_end_where_a_list_begins(self):
        soup = _soup("| a | b |\n|---|---|\n| 1 | 2 |\n- x\n- y")

        assert [cell.get_text() for cell in soup.select("td")] == ["1", "2"]
        assert len(soup.select("table + ul > li")) == 2

    @pytest.mark.parametrize("indent", ["", "  "], ids=["paragraph", "item"])
    def test_follow_text_without_a_blank_line(self, indent):
        text = f"\n{indent}".join(["Places:", "| a | b |", "|---|:-:|", "| 1 | 2 |"])

        soup = _soup(f"- {text}" if indent else text)

        assert [cell.get_text() for cell in soup.select("td")] == ["1", "2"]


class TestCost:
    def test_a_longer_file_is_not_formatted(self):
        assert _render("a" * UntrustedMarkdown.MAX_LENGTH) is not None
        assert _render("a" * (UntrustedMarkdown.MAX_LENGTH + 1)) is None

    @pytest.mark.parametrize(
        "unit",
        [
            "[a](",
            "![a](",
            "[a](b) ",
            "![a](a.md) ",
            "[a](b'c) ",
            "[a] ",
            "![a][a] ",
            "[",
            "*a_",
            "`",
            "> ",
            "- ",
            "|",
            "|`",
            "\n|a",
            "&#",
            "**",
            "\n#",
            "<!--",
            "\\",
            "\n  ```x",
            "\n- ```",
            "\n```x",
            "\n> ```x",
            "\n> > > > - a",
        ],
    )
    def test_a_crafted_file_takes_seconds_at_most(self, unit):
        text = "[a]: b\n\n|a|b|\n|-|-|\n" + unit * ((UntrustedMarkdown.MAX_LENGTH - 30) // len(unit))

        started = time.process_time()
        _render(text, fold=True)

        assert time.process_time() - started < 15

    def test_a_list_ever_deeper_takes_seconds_at_most(self):
        text = "\n".join("  " * depth + "- a" for depth in range(240))
        assert len(text) < UntrustedMarkdown.MAX_LENGTH

        started = time.process_time()
        _render(text)

        assert time.process_time() - started < 15
