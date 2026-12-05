import struct

import pytest
from blog import rendering
from blog.rendering import ImageSize, render_body, static_path

BASE = "https://daivagent.com/blog/egress/"


def test_code_is_highlighted_on_the_page_and_plain_in_the_feed():
    page, feed = render_body("```python\nx = 1\n```", slug="egress", base_url=BASE)
    assert 'class="codehilite"' in page
    assert '<pre><code class="language-python">x = 1' in feed
    assert "codehilite" not in feed


def test_relative_image_resolves_to_the_posts_static_folder():
    page, feed = render_body("![Flow](img/flow.png)", slug="egress", base_url=BASE)
    assert 'src="/static/blog/egress/img/flow.png"' in page
    assert 'src="https://daivagent.com/static/blog/egress/img/flow.png"' in feed


def test_root_relative_link_is_absolute_in_the_feed_only():
    page, feed = render_body("[OpenHands](/compare/openhands/)", slug="egress", base_url=BASE)
    assert 'href="/compare/openhands/"' in page
    assert 'href="https://daivagent.com/compare/openhands/"' in feed


def test_external_and_fragment_urls_are_untouched():
    md = "![x](https://example.com/a.png) [y](https://example.com/) [z](#why)"
    for html in render_body(md, slug="egress", base_url=BASE):
        assert 'src="https://example.com/a.png"' in html
        assert 'href="https://example.com/"' in html
        assert 'href="#why"' in html


def test_raw_html_passes_through():
    md = '<figure><video src="https://example.com/v.mp4"></video></figure>'
    for html in render_body(md, slug="egress", base_url=BASE):
        assert md in html


def test_headings_get_anchor_ids():
    page, _ = render_body("## Why it matters", slug="egress", base_url=BASE)
    assert 'id="why-it-matters"' in page


def test_relative_links_resolve_against_the_post_in_the_feed():
    _, feed = render_body("[csv](results.csv) [next](../agent-memory/)", slug="egress", base_url=BASE)
    assert 'href="https://daivagent.com/blog/egress/results.csv"' in feed
    assert 'href="https://daivagent.com/blog/agent-memory/"' in feed


def test_figure_with_markdown_inside_gets_an_absolute_image_in_the_feed():
    md = '<figure markdown="1">\n![Flow](img/flow.png)\n<figcaption>Flow</figcaption>\n</figure>'
    page, feed = render_body(md, slug="egress", base_url=BASE)
    assert 'src="/static/blog/egress/img/flow.png"' in page
    assert 'src="https://daivagent.com/static/blog/egress/img/flow.png"' in feed


def test_static_path_normalises_dot_segments():
    assert static_path("egress", "./img/../img/flow.png") == "blog/egress/img/flow.png"


def test_dot_segments_resolve_in_a_strict_manifest(manifest_storage):
    page, _ = render_body("![Flow](./img/flow.png)", slug="egress", base_url=BASE)
    assert 'src="/static/blog/egress/img/flow.abc123.png"' in page


def test_image_outside_the_post_folder_is_rejected():
    with pytest.raises(ValueError, match="outside"):
        render_body("![x](../other/flow.png)", slug="egress", base_url=BASE)


def _riff_webp(chunk: bytes, payload: bytes) -> bytes:
    size = struct.pack("<I", len(payload))
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + chunk + size + payload


def _jpeg(width: int, height: int, *, app_segments: int = 1) -> bytes:
    app = b"\xff\xe1\xff\xff" + bytes(0xFFFD)
    sof = b"\xff\xc2\x00\x0b\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + app * app_segments + sof


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", 640, 400) + b"\x08\x02\x00\x00\x00"),
        ("a.gif", b"GIF89a" + struct.pack("<HH", 640, 400) + b"\x00\x00\x00"),
        ("a.jpg", _jpeg(640, 400)),
        ("a.jpg", _jpeg(640, 400, app_segments=3)),
        ("a.webp", _riff_webp(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 640, 400))),
        ("a.webp", _riff_webp(b"VP8L", b"\x2f" + (639 | 399 << 14).to_bytes(4, "little") + bytes(8))),
        ("a.webp", _riff_webp(b"VP8X", bytes(4) + (639).to_bytes(3, "little") + (399).to_bytes(3, "little"))),
        ("a.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="640px" height="400"></svg>'),
        ("a.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" viewBox="0 0 640 400"></svg>'),
        ("a.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" viewBox="0 0 640 400"></svg>'),
    ],
)
def test_image_size_reads_the_intrinsic_size(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    assert ImageSize.of(tmp_path / name) == (640, 400)


@pytest.mark.parametrize(("name", "data"), [("a.png", b"not an image"), ("a.svg", b"<svg"), ("gone.png", None)])
def test_image_size_is_none_for_an_unreadable_file(tmp_path, name, data):
    if data is not None:
        (tmp_path / name).write_bytes(data)
    assert ImageSize.of(tmp_path / name) is None


def test_images_get_their_file_size_and_all_but_the_first_load_lazily(tmp_path, monkeypatch):
    monkeypatch.setattr(rendering, "STATIC_DIR", tmp_path)
    (tmp_path / "blog/egress/img").mkdir(parents=True)
    (tmp_path / "blog/egress/img/flow.svg").write_bytes(b'<svg width="1200" height="440"></svg>')
    md = "![First](img/flow.svg)\n\n![Second](img/flow.svg)\n\n![Remote](https://example.com/a.png)"
    for html in render_body(md, slug="egress", base_url=BASE):
        first, second, remote = html.split("<img")[1:]
        for img in (first, second):
            assert 'width="1200"' in img and 'height="440"' in img
        assert "loading" not in first and 'loading="lazy"' in second
        assert "width" not in remote and 'loading="lazy"' in remote


def test_an_author_set_size_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(rendering, "STATIC_DIR", tmp_path)
    (tmp_path / "blog/egress").mkdir(parents=True)
    (tmp_path / "blog/egress/flow.svg").write_bytes(b'<svg width="1200" height="440"></svg>')
    page, _ = render_body("![Flow](flow.svg){height=200}", slug="egress", base_url=BASE)
    assert 'height="200"' in page and "width" not in page
