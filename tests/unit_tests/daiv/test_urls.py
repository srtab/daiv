import json
from collections import Counter
from urllib.parse import urlsplit

from django.test import Client

import pytest
from bs4 import BeautifulSoup
from pydantic import HttpUrl

from core.conf import settings as core_settings

pytestmark = pytest.mark.django_db

# SEO tools cut a snippet at about 920px of 16px Arial, which the site's copy reaches near 130 characters.
MAX_DESCRIPTION = 130


def _sitemap_urls(client: Client) -> list[str]:
    response = client.get("/sitemap.xml")
    assert response.status_code == 200
    return [loc.get_text() for loc in BeautifulSoup(response.content, "html.parser").find_all("loc")]


def _meta(soup: BeautifulSoup, **attrs: str) -> str | None:
    tag = soup.find("meta", attrs=attrs)
    return tag.get("content") if tag else None


def _page_problems(url: str, response) -> list[str]:
    if response.status_code != 200:
        return [f"answers {response.status_code}"]
    soup = BeautifulSoup(response.content, "html.parser")
    problems = []

    if "noindex" in (_meta(soup, name="robots") or "") + response.get("X-Robots-Tag", ""):
        problems.append("is noindex")
    if not soup.html.get("lang"):
        problems.append("<html> has no lang")
    titles = soup.find_all("title")
    if len(titles) != 1 or titles[0].find_parent("head") is None or not titles[0].get_text(strip=True):
        problems.append(f"has {len(titles)} <title> elements, not one non-empty one in <head>")
    if not _meta(soup, name="viewport"):
        problems.append("has no viewport meta")

    description = _meta(soup, name="description")
    if not description:
        problems.append("has no meta description")
    elif len(description) > MAX_DESCRIPTION:
        problems.append(f"meta description is {len(description)} characters (max {MAX_DESCRIPTION})")

    canonical = soup.find("link", rel="canonical")
    if canonical is None or canonical.get("href") != url:
        problems.append(f"canonical is {canonical and canonical.get('href')!r}, not its sitemap URL")
    if _meta(soup, property="og:url") != url:
        problems.append("og:url does not match its sitemap URL")
    for name in ("og:title", "og:description", "og:image"):
        if not _meta(soup, property=name):
            problems.append(f"has no {name}")
    if not _meta(soup, name="twitter:card"):
        problems.append("has no twitter:card")

    if len(soup.find_all("h1")) != 1:
        problems.append(f"has {len(soup.find_all('h1'))} <h1> elements")
    if soup.find("main", id="main-content") is None:
        problems.append('has no <main id="main-content"> for the skip link')
    for img in soup.find_all("img"):
        missing = [attr for attr in ("width", "height", "alt") if img.get(attr) is None]
        if missing:
            problems.append(f"<img src={img.get('src')!r}> has no {', '.join(missing)}")

    blocks = soup.find_all("script", type="application/ld+json")
    if not blocks:
        problems.append("has no JSON-LD")
    for block in blocks:
        try:
            json.loads(block.string or "")
        except json.JSONDecodeError as error:
            problems.append(f"has JSON-LD that does not parse: {error}")

    return problems


def _internal_links(response) -> set[str]:
    soup = BeautifulSoup(response.content, "html.parser")
    paths = {urlsplit(a["href"]).path for a in soup.find_all("a", href=True) if a["href"].startswith("/")}
    return {path for path in paths if path and not path.startswith("/static/")}


def test_every_sitemap_page_passes_the_seo_checks(monkeypatch):
    monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl("https://daivagent.com"))
    client = Client(HTTP_HOST="daiv.internal.example")
    urls = _sitemap_urls(client)
    assert urls

    problems, titles, descriptions, links = [], Counter(), Counter(), set()
    for url in urls:
        response = client.get(urlsplit(url).path)
        problems += [f"{url} {problem}" for problem in _page_problems(url, response)]
        soup = BeautifulSoup(response.content, "html.parser")
        titles[soup.title and soup.title.get_text(strip=True)] += 1
        descriptions[_meta(soup, name="description")] += 1
        links |= _internal_links(response)

    problems += [f"title {title!r} is on {count} pages" for title, count in titles.items() if count > 1]
    problems += [f"description {text!r} is on {count} pages" for text, count in descriptions.items() if count > 1]
    for path in sorted(links):
        status = client.get(path).status_code
        if status >= 400:
            problems.append(f"internal link {path} answers {status}")

    assert not problems, "\n".join(problems)
