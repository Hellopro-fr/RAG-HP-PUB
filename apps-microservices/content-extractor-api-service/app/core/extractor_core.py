"""Pure, synchronous extraction cores shared by the sync routers and the async
batch worker. No I/O, no async — callers offload these via asyncio.to_thread so
the event loop stays free. Behaviour is byte-for-byte identical to the former
inline router bodies (see app/routers/clean.py, app/routers/extract.py pre-refactor),
except clean_core's TEXT output, which since A833 also keeps the long blocks that
DefaultExtractor drops after a link-heavy block (see _default_text)."""
import logging

from boilerpy3 import extractors as BoilerpyExtractor
from common_utils.extractor.HeaderFooterExtractor import HeaderFooterExtractor

from app.schemas.clean import OutputFormat

logger = logging.getLogger(__name__)

# A833: DensityRulesClassifier drops a block that follows a link-heavy block unless the
# NEXT block is dense, whatever its own length (paragraphs between tab titles get lost).
# In that branch only, keep a block of more than 40 words, as NumWordsRulesClassifier does.
_TEXT_MAX_LINK_DENSITY = 0.333333
_PREV_LINKS_MIN_DENSITY = 0.555556
_LONG_BLOCK_MIN_WORDS = 40


def _default_text(html: str) -> str:
    doc = BoilerpyExtractor.DefaultExtractor().get_doc(html)
    blocks = doc.text_blocks
    for i, block in enumerate(blocks):
        prev_link_density = blocks[i - 1].link_density if i > 0 else 0.0
        if (not block.is_content
                and block.link_density <= _TEXT_MAX_LINK_DENSITY
                and prev_link_density > _PREV_LINKS_MIN_DENSITY
                and block.num_words > _LONG_BLOCK_MIN_WORDS):
            block.set_is_content(True)
    return doc.content


def clean_core(html: str, fmt: OutputFormat) -> str:
    """Remove boilerplate. Marked HTML for fmt=HTML, plain text for fmt=TEXT."""
    if fmt == OutputFormat.HTML:
        return BoilerpyExtractor.KeepEverythingExtractor().get_marked_html(html)
    return _default_text(html)


def header_footer_core(main_html: str, reference_htmls: list[str], debug: bool) -> dict:
    """Multi-strategy header/footer extraction. Returns the response BODY dict
    (ExtractResponse fields; plus the debug fields when debug=True)."""
    extractor = HeaderFooterExtractor(main_html)

    if debug:
        result = extractor.extract_all_debug(reference_htmls)
        header_method = result.get("header_method_used", "none")
        footer_method = result.get("footer_method_used", "none")
        return {
            "header": result.get("header_selected", ""),
            "footer": result.get("footer_selected", ""),
            "header_method": header_method,
            "footer_method": footer_method,
            "strategies": {
                "original": {
                    "header": result.get("header_old", ""),
                    "footer": result.get("footer_old", ""),
                },
                "class_intersection": {
                    "header": result.get("header_class", ""),
                    "footer": result.get("footer_class", ""),
                },
                "structural_intersection": {
                    "header": result.get("header_structural", ""),
                    "footer": result.get("footer_structural", ""),
                },
            },
            "intersections_class": result.get("intersections_class", []),
            "intersections_structural": result.get("intersections_structural", []),
            "cleaned_htmls": {
                k: v for k, v in result.items() if k.startswith("cleaned_html_")
            },
            "gap_analysis": result.get("gap_analysis", []),
        }

    result = extractor.extract_with_fallback(reference_htmls)
    return {
        "header": result.get("header", ""),
        "footer": result.get("footer", ""),
        "header_method": result.get("header_method", "none"),
        "footer_method": result.get("footer_method", "none"),
    }
