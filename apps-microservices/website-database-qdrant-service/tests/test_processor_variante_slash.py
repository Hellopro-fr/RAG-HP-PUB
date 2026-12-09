"""Tests for step 1 of _do_milvus_operations (A840, '/' variant).

processor.py imports QdrantWebsiteCrud (needs qdrant_client) and
MilvusWebsiteCrud (needs pymilvus) and instantiates both at import time:
two fake modules with connection-less classes are installed in sys.modules
BEFORE importing app.core.processor. The tests drive insertion_data(), the
consumer's entry point, with the module-level CRUD singletons replaced by
Mocks.
"""

import sys
import types
from unittest.mock import Mock, call

import pytest

for _name in ("QdrantWebsiteCrud", "MilvusWebsiteCrud"):
    _module = types.ModuleType(f"common_utils.database.{_name}")
    setattr(_module, _name, type(_name, (), {}))
    sys.modules[f"common_utils.database.{_name}"] = _module

from app.core import processor  # noqa: E402

URL = "https://ex.fr/a"
DOMAINE = "ex.fr"


def _message(bdd, page_type="autre"):
    # Shape published by website-processor-service:
    # {"data": [...], "database": bdd, "collection": "siteweb", "origin": ""}
    chunk = {
        "url": URL,
        "page_type": page_type,
        "domaine": DOMAINE,
        "text": "Page A",
    }
    return {"data": [chunk], "database": bdd, "collection": "siteweb", "origin": ""}


def _base():
    base = Mock()
    base.insert_website.return_value = {"ids": "1", "status": "success"}
    return base


@pytest.fixture
def bases(monkeypatch):
    milvus = _base()
    qdrant = _base()
    monkeypatch.setattr(processor, "_milvus_website_crud", milvus)
    monkeypatch.setattr(processor, "_qdrant_website_crud", qdrant)
    monkeypatch.setattr(processor, "_concurrency_guard", None)
    return milvus, qdrant


def test_standard_milvus_deletes_url_and_variant_then_inserts(bases):
    milvus, qdrant = bases
    message = _message("milvus")

    result = processor.insertion_data(message)

    assert result["status"] == "success"
    milvus.delete_website_by_url.assert_not_called()
    assert milvus.mock_calls == [
        call.delete_website_by_url_and_variant(url=URL),
        call.insert_website(message["data"]),
    ]
    assert qdrant.mock_calls == []


def test_milvus_bdd_name_is_case_insensitive(bases):
    milvus, _ = bases

    processor.insertion_data(_message("Milvus"))

    milvus.delete_website_by_url_and_variant.assert_called_once_with(url=URL)
    milvus.delete_website_by_url.assert_not_called()


@pytest.mark.parametrize("page_type", ["header", "footer"])
def test_header_footer_unchanged(bases, page_type):
    milvus, _ = bases

    processor.insertion_data(_message("milvus", page_type=page_type))

    milvus.delete_website_by_domain_and_page_type.assert_called_once_with(
        domaine=DOMAINE, page_type=page_type
    )
    milvus.delete_website_by_url_and_variant.assert_not_called()
    milvus.delete_website_by_url.assert_not_called()


def test_qdrant_keeps_exact_delete(bases):
    milvus, qdrant = bases

    processor.insertion_data(_message("qdrant"))

    qdrant.delete_website_by_url.assert_called_once_with(url=URL)
    qdrant.delete_website_by_url_and_variant.assert_not_called()
    assert milvus.mock_calls == []


def test_delete_failure_does_not_block_insert(bases):
    milvus, _ = bases
    milvus.delete_website_by_url_and_variant.side_effect = RuntimeError("boom")
    milvus.delete_website_by_url.side_effect = RuntimeError("boom")
    message = _message("milvus")

    result = processor.insertion_data(message)

    assert result["status"] == "success"
    milvus.insert_website.assert_called_once_with(message["data"])
