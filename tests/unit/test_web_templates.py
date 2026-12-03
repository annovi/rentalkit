"""House rules of the web interface that no page test would notice: the templates carry
no script and no style of their own (the Content-Security-Policy would drop both), the
stylesheet fetches nothing from another host, and every class the pages have always
used is still known to the stylesheet."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import rentalkit.web

WEB = Path(rentalkit.web.__file__).resolve().parent
TEMPLATES = sorted((WEB / "templates").glob("*.html"))
STATIC = sorted(path for path in (WEB / "static").rglob("*") if path.is_file())

# The classes of the interface as it was before it got its look: templates of other
# branches use them, so none may lose its style.
VOCABULARY = [
    "top", "brand", "who", "on", "panel", "grid", "tiles", "tile", "n", "l", "scroll", "num",
    "wrap", "total", "dim", "badge", "confirmed", "cancelled", "request", "unread", "yes", "no",
    "muted", "flash", "ok", "warn", "error", "inline", "row", "plain", "danger", "msg", "guest",
    "host", "system", "automatic", "unconfirmed", "meta", "body", "attached", "missed",
    "preview", "thumbs", "login", "past", "note", "fields", "spaced", "grow", "suggest",
]


def test_there_are_templates_and_a_stylesheet() -> None:
    assert len(TEMPLATES) >= 19 and (WEB / "static" / "style.css") in STATIC


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda path: path.name)
def test_a_template_has_no_script_and_no_style_of_its_own(template: Path) -> None:
    text = template.read_text(encoding="utf-8")
    assert not re.search(r"<\s*script\b", text, re.I), "a <script> element"
    assert not re.search(r"<\s*style\b", text, re.I), "a <style> element"
    assert not re.search(r"""[\s"']style\s*=""", text, re.I), "a style attribute"
    assert not re.search(r"""[\s"']on[a-z]+\s*=""", text, re.I), "an on...= attribute"
    assert "javascript:" not in text.lower()
    # A stylesheet, a picture or a frame comes from this server only.
    for address in re.findall(r"""(?:src|href|action)\s*=\s*["']([^"']*)""", text):
        assert not re.match(r"(?:[a-z][a-z0-9+.-]*:)?//", address, re.I), address


def test_the_checks_above_would_notice_what_they_look_for() -> None:
    bad = ['<p style="color: red">', "<p class='x'style='a'>", '<a onclick="x()">',
           '<body onload = "x()">', "<SCRIPT src=x>", "<style>p{}</style>"]
    patterns = [r"<\s*script\b", r"<\s*style\b", r"""[\s"']style\s*=""", r"""[\s"']on[a-z]+\s*="""]
    for text in bad:
        assert any(re.search(pattern, text, re.I) for pattern in patterns), text
    fine = '<a class="on" href="/x?month=2026-12">one</a> <input name="confirm" value="">'
    assert not any(re.search(pattern, fine, re.I) for pattern in patterns)


@pytest.mark.parametrize("path", STATIC, ids=lambda path: path.name)
def test_a_static_file_fetches_nothing_from_another_host(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    # The name of the SVG format is an address by its looks only: nothing is fetched.
    text = text.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert not re.search(r"(?:https?:)?//[a-z0-9]", text, re.I), "an address of another host"
    assert "@import" not in text and "<script" not in text.lower()
    for address in re.findall(r"url\(\s*[\"']?([^\"')]+)", text):
        assert not address.startswith(("/", "data:")) or address.startswith("/static/"), address
        target = address.split("#")[0].removeprefix("/static/")
        assert (path.parent / target).is_file(), f"{address} is not among the static files"


@pytest.mark.parametrize("name", VOCABULARY)
def test_every_class_of_the_old_vocabulary_is_styled(name: str) -> None:
    css = (WEB / "static" / "style.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert re.search(rf"\.{re.escape(name)}(?![\w-])", css), f".{name} has no rule"


def test_light_and_dark_are_both_there() -> None:
    css = (WEB / "static" / "style.css").read_text(encoding="utf-8")
    assert "prefers-color-scheme: dark" in css and "color-scheme: light dark" in css
