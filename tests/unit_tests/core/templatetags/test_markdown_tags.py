from django.contrib.sites.models import Site

import pytest

from core.templatetags.markdown_tags import render_markdown


def test_empty_string_and_none_return_empty_string():
    assert render_markdown("") == ""
    assert render_markdown(None) == ""


def test_script_tag_and_onclick_attribute_are_removed():
    out = render_markdown('<script>alert("pwned")</script>hello')
    assert "<script>" not in out
    assert "alert" not in out
    assert "hello" in out

    out_click = render_markdown('<button onclick="alert(1)">Click me</button>')
    assert "onclick" not in out_click
    assert "Click me" in out_click


def test_javascript_link_is_neutralised():
    out = render_markdown("[click](javascript:alert(1))")
    assert "javascript:" not in out


def test_fenced_code_block_becomes_pre_code():
    out = render_markdown("```python\nprint(1)\n```")
    assert "<pre><code>" in out or ("<pre>" in out and "<code>" in out)
    assert "print(1)" in out


def test_markdown_table_becomes_table():
    md = "| A | B |\n|---|---|\n| 1 | 2 |"
    out = render_markdown(md)
    assert "<table>" in out
    assert "<th>" in out
    assert "<td>" in out


def test_single_newline_becomes_br():
    out = render_markdown("line 1\nline 2")
    assert "<br" in out
    assert "line 1" in out
    assert "line 2" in out


def test_consecutive_calls_do_not_leak_state():
    out1 = render_markdown("# Heading 1\n\nParagraph")
    assert "<h1>Heading 1</h1>" in out1

    out2 = render_markdown("Just text")
    assert "<h1>" not in out2
    assert "Just text" in out2


@pytest.mark.parametrize(
    "src",
    [
        "https://evil.example/pixel.png?d=secret",
        "HTTP://EVIL.EXAMPLE/pixel.png",
        "//evil.example/pixel.png",
        "\\\\evil.example/pixel.png",
        "/\\evil.example/pixel.png",
        "/&#9;/evil.example/pixel.png",
        "//[evil.example/pixel.png",
    ],
)
def test_image_on_another_origin_loses_its_src(db, src):
    out = render_markdown(f'<img src="{src}" alt="leak">')
    assert "evil.example" not in out
    assert "leak" in out


@pytest.mark.parametrize("src", ["/media/artifacts/chart.png", "chart.png", "/dashboard/artifacts/1/raw/"])
def test_relative_image_is_kept(db, src):
    assert f'src="{src}"' in render_markdown(f"![chart]({src})")


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_image_on_daiv_own_host_is_kept(db, scheme):
    src = f"{scheme}://{Site.objects.get_current().domain}/dashboard/artifacts/1/raw/"
    assert f'src="{src}"' in render_markdown(f"![chart]({src})")


def test_links_to_other_origins_are_kept(db):
    out = render_markdown("[docs](https://docs.example.com/page)")
    assert 'href="https://docs.example.com/page"' in out
