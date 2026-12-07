from boilerpy3 import extractors as Bpy

from app.core import extractor_core
from app.schemas.clean import OutputFormat

MAIN = "<html><body><header>Nav Home About</header><main>Real article body here.</main><footer>Copyright 2026 Contact</footer></body></html>"
REF1 = "<html><body><header>Nav Home About</header><main>Another page entirely.</main><footer>Copyright 2026 Contact</footer></body></html>"
REF2 = "<html><body><header>Nav Home About</header><main>Third distinct page.</main><footer>Copyright 2026 Contact</footer></body></html>"

# A833: 4 paragraphs of 58 words, each between two tab titles in links. DefaultExtractor
# drops them (DensityRulesClassifier: link-heavy block before, sparse block after).
TAB_PARAGRAPH = (
    "La remorque est équipée d'un essieu tandem à suspension hydraulique qui garantit une stabilité "
    "remarquable sur route comme dans les champs, même à pleine charge, avec un freinage pneumatique "
    "à double circuit conforme aux normes européennes en vigueur pour les engins agricoles tractés "
    "à grande vitesse sur les routes de campagne, ainsi qu'un éclairage complet homologué de série."
)
TABS = (
    "<html><body>"
    + "".join(f'<div><a href="/onglet-{i}">Onglet {i}</a></div><div><p>{TAB_PARAGRAPH}</p></div>'
              for i in range(1, 5))
    + '<div><a href="/contact">Contact</a></div></body></html>'
)


def test_clean_core_text_matches_boilerpy():
    expected = Bpy.DefaultExtractor().get_content(MAIN)
    assert extractor_core.clean_core(MAIN, OutputFormat.TEXT) == expected


def test_clean_core_text_keeps_long_paragraphs_after_tab_links():
    assert TAB_PARAGRAPH not in Bpy.DefaultExtractor().get_content(TABS)
    assert extractor_core.clean_core(TABS, OutputFormat.TEXT).count(TAB_PARAGRAPH) == 4


def test_clean_core_html_matches_boilerpy():
    expected = Bpy.KeepEverythingExtractor().get_marked_html(MAIN)
    assert extractor_core.clean_core(MAIN, OutputFormat.HTML) == expected


def test_header_footer_core_basic_keys():
    body = extractor_core.header_footer_core(MAIN, [REF1, REF2], debug=False)
    assert set(body) == {"header", "footer", "header_method", "footer_method"}


def test_header_footer_core_debug_keys():
    body = extractor_core.header_footer_core(MAIN, [REF1, REF2], debug=True)
    for k in ("strategies", "intersections_class", "intersections_structural",
              "cleaned_htmls", "gap_analysis", "header_method", "footer_method"):
        assert k in body
