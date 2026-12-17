"""Tests for TrafilaturaCleaning: RecursionError guard around markdownify, pages without <main>."""

import sys

from boilerpy3 import extractors
from bs4 import BeautifulSoup

from common_utils.cleaner import TrafilaturaCleaning as tc
from common_utils.cleaner.TrafilaturaCleaning import TrafilaturaHp, _line_key, _md_safe


def _boom(*args, **kwargs):
    raise RecursionError("maximum recursion depth exceeded")


def test_md_safe_converts_html():
    assert "Titre" in _md_safe("<h1>Titre</h1>", heading_style="ATX")


def test_md_safe_returns_empty_on_recursion_error(monkeypatch):
    monkeypatch.setattr(tc, "md", _boom)
    assert _md_safe("<b>x</b>", heading_style="ATX") == ""


def test_extract_article_skips_recursion_failures(monkeypatch):
    monkeypatch.setattr(tc, "md", _boom)
    hp = TrafilaturaHp({"url": "https://ex.com", "content": "", "fetch": False})
    soup = BeautifulSoup('<article class="product">x</article>', "html.parser")
    assert hp.extract_article(soup) is None


def test_deeply_nested_main_page_does_not_raise():
    """A Liferay-style page whose DOM depth exceeds the recursion limit must
    degrade to empty content (cascade fallback) instead of raising."""
    depth = 800
    nested = "<strong>" * depth + "x" + "</strong>" * depth
    html = f"<html><body><main>{nested}</main></body></html>"

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)
    try:
        hp = TrafilaturaHp({"url": "https://ex.com/deep", "content": html, "fetch": False})
        res = hp.extract()
    finally:
        sys.setrecursionlimit(limit)

    assert res.content == ""


# --- Pages without <main>: whole text, minus the lines repeated across the site (A831) ---

MENU = (
    '<div class="menu"><ul><li><a href="/accueil">Accueil</a></li>'
    '<li><a href="/contact">Nos  Contacts</a></li></ul></div>'
)
FOOTER = '<div class="pied"><p>Mentions légales</p></div>'
SITE_LINES = {"* [accueil]", "* [nos contacts]", "mentions légales"}

TEXT = " ".join(["La tonne à lisier est montée sur un châssis robuste, conçu pour les grandes exploitations."] * 4)
MACHINE = (
    f"<div><h1>Tonne 9000</h1><p>{TEXT}</p></div>"
    '<div class="option"><a href="/o1"><span>Essieu suiveur</span></a></div>'
    '<div class="option"><a href="/o2"><span>Roll-Over</span></a></div>'
)
MACHINE_TEXT = f"# Tonne 9000 {TEXT} [Essieu suiveur](/o1) [Roll-Over](/o2)"

ARTICLE = (
    '<article class="product"><h2><a href="/silo">Silo 500 L</a></h2>'
    "<p>Cuve en acier galvanisé.</p><button>Ajouter au panier</button></article>"
)


def _page(body: str) -> str:
    return f"<html><body>{MENU}{body}{FOOTER}</body></html>"


def _hp(html: str, **kwargs) -> TrafilaturaHp:
    return TrafilaturaHp({"url": "https://ex.com/p", "content": html, "fetch": False}, **kwargs)


def _site_lines(keys):
    return keys & SITE_LINES


def test_line_key_ignores_case_spaces_and_link_targets():
    assert _line_key("* [Nos  Contacts](/fr/contact)") == _line_key("  * [nos contacts](/de/kontakt)")
    assert _line_key("* [Nos contacts](/contact)") != _line_key("* [Nos produits](/contact)")
    assert _line_key(" \t") == ""


def test_page_without_main_keeps_all_its_text():
    """Trafilatura drops the title and the options of this page. Nothing to compare with: the menu stays."""
    content = _hp(_page(MACHINE)).extract().content

    assert content == f"* [Accueil](/accueil) * [Nos Contacts](/contact) {MACHINE_TEXT} Mentions légales"


def test_lines_repeated_across_the_site_are_removed():
    content = _hp(_page(MACHINE), find_repeated_lines=_site_lines).extract().content

    assert content == MACHINE_TEXT


def test_lines_are_removed_from_the_product_article_too():
    """_postprocess_content() puts the product article back in front of the text: it must be filtered as well."""
    compared = set()

    def find_repeated_lines(keys):
        compared.update(keys)
        return keys & (SITE_LINES | {"ajouter au panier"})

    content = _hp(_page(ARTICLE), find_repeated_lines=find_repeated_lines).extract().content

    assert "Ajouter au panier" not in content
    assert "Accueil" not in content and "Mentions légales" not in content
    assert content.count("Cuve en acier galvanisé.") == 1
    # The article is converted apart from Boilerpy3: its title keeps its link, so both forms are compared.
    assert "## [silo 500 l]" in compared


def test_page_made_only_of_repeated_lines_is_kept_whole():
    """Two identical pages (kolys.fr): removing every line would leave nothing to index."""
    html = _page("<h1>Tonne 9000</h1>" + ARTICLE)
    whole = _hp(html).extract().content

    assert "Accueil" in whole and "Ajouter au panier" in whole
    assert _hp(html, find_repeated_lines=lambda keys: keys).extract().content == whole


def test_page_with_main_is_unchanged():
    """Expected text taken from the code before A831. No comparison is made."""
    def find_repeated_lines(keys):
        raise AssertionError("a page with <main> must not be compared")

    html = _page(f"<main>{MACHINE}</main>")

    assert _hp(html, find_repeated_lines=find_repeated_lines).extract().content == MACHINE_TEXT


def test_trafilatura_takes_over_when_boilerpy3_fails(monkeypatch):
    monkeypatch.setattr(extractors.KeepEverythingExtractor, "get_marked_html", _boom)

    content = _hp(_page(MACHINE), find_repeated_lines=_site_lines).extract().content

    assert content == f"{TEXT} Mentions légales"


def test_line_keys_of_a_page():
    assert _hp(_page("<h1>Tonne 9000</h1>")).line_keys() == SITE_LINES | {"# tonne 9000"}
    assert _hp("").line_keys() == set()


def test_line_keys_are_empty_when_boilerpy3_fails(monkeypatch):
    monkeypatch.setattr(extractors.KeepEverythingExtractor, "get_marked_html", _boom)

    assert _hp(_page(MACHINE)).line_keys() == set()


def test_boilerpy3_fallback_is_unchanged():
    """Expected text taken from the code before A831: the fallback never removes the site lines."""
    html = _page(ARTICLE)

    assert _hp(html, find_repeated_lines=_site_lines).extract_boilerpy3(html) == (
        "## [Silo 500 L](/silo)  Cuve en acier galvanisé. Ajouter au panier "
        "* [Accueil](/accueil) * [Nos Contacts](/contact) ## Silo 500 L Mentions légales"
    )
