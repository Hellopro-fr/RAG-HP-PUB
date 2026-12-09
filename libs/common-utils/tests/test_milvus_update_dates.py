"""Dates kept across a Milvus update (produits_3, echanges).

`update_produits()` / `update_echange()` delete the old rows then re-insert the
new ones. They used to set `date_maj`, then hand the rows to `insert_*()`, which
overwrote `date_ajout` with "now" and `date_maj` with None (sanitized to "").
Result: no row ever had a `date_maj`, and an updated record lost its real
insertion date.

Contract pinned here:
- an update keeps the OLDEST `date_ajout` of the rows it replaces and sets
  `date_maj` (so the Typesense sync, which selects `date_ajout >= since or
  date_maj >= since`, still sees the update);
- no previous row, or the read fails -> `date_ajout` falls back to "now";
- a plain insert is unchanged: `date_ajout` = now whatever the payload says
  (the BO JSONL sends ""), `date_maj` = "".

pymilvus is faked by conftest when absent; tests stub _ensure_connected and
inject a Mock collection, so no real Milvus connection is used.
"""

from unittest.mock import Mock

import pytest

from common_utils.database.MilvusEchangeCrud import MilvusEchangeCrud
from common_utils.database.MilvusProduitCrud import MilvusProduitsCrud
from test_MilvusPjCrud import _StubConfig  # same Zilliz stub, kept in one place


_OLD_ROWS = [
    {"date_ajout": "2025-03-01T10:00:00.000001"},
    {"date_ajout": "2025-02-01T09:00:00.000001"},
    {"date_ajout": ""},
]


def _collection(name, query_result):
    collection = Mock()
    collection.name = name
    collection.insert.return_value = Mock(primary_keys=[11, 12])
    if isinstance(query_result, Exception):
        collection.query.side_effect = query_result
    else:
        collection.query.return_value = query_result
    return collection


def _produits_crud(query_result):
    crud = MilvusProduitsCrud(config=_StubConfig())
    crud._ensure_connected = lambda: None
    crud.collection = _collection("produits_3", query_result)
    # The old rows must be read BEFORE they are deleted.
    crud.delete_produits_by_id_produit_and_source = Mock(
        side_effect=lambda *a: (
            {"status": "success"}
            if crud.collection.query.called
            else pytest.fail("rows deleted before their date_ajout was read")
        )
    )
    return crud


def _produit_chunk(**overrides):
    # Shape of the BO JSONL (script_generation_data_produits_rag.php): dates sent empty.
    chunk = {
        "id_produit": "19830944",
        "source": "BO",
        "nom_produit": "Lot de 2 adaptateurs",
        "text": "texte",
        "embedding": [0.1] * 4,
        "date_ajout": "",
        "date_maj": "",
    }
    chunk.update(overrides)
    return chunk


def _inserted_rows(crud):
    (batch,), _ = crud.collection.insert.call_args
    return batch


def _correspondance_produit():
    corr = Mock()
    corr.delete_correspondance_by_id_produit_and_origin.return_value = {"status": "success"}
    return corr


def test_update_produits_keeps_oldest_date_ajout_and_sets_date_maj():
    crud = _produits_crud(_OLD_ROWS)

    result = crud.update_produits(
        [_produit_chunk(), _produit_chunk()], "19830944", _correspondance_produit(), "bo"
    )

    assert result["status"] == "success"
    (_, kwargs) = crud.collection.query.call_args
    assert kwargs["expr"] == 'id_produit == "19830944" && source == "BO"'
    assert kwargs["output_fields"] == ["date_ajout"]
    rows = _inserted_rows(crud)
    assert [r["date_ajout"] for r in rows] == ["2025-02-01T09:00:00.000001"] * 2
    assert rows[0]["date_maj"] and rows[0]["date_maj"] == rows[1]["date_maj"]
    assert rows[0]["date_maj"] > rows[0]["date_ajout"]


def test_update_produits_without_previous_row_dates_now():
    crud = _produits_crud([])

    crud.update_produits([_produit_chunk()], "19830944", _correspondance_produit(), "bo")

    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] > "2026"
    assert row["date_maj"]


def test_update_produits_read_failure_does_not_block_the_update():
    crud = _produits_crud(RuntimeError("query timeout"))

    result = crud.update_produits(
        [_produit_chunk()], "19830944", _correspondance_produit(), "bo"
    )

    assert result["status"] == "success"
    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] > "2026"
    assert row["date_maj"]


def test_insert_produits_still_stamps_now_and_empties_date_maj():
    crud = _produits_crud([])

    crud.insert_produits(
        [_produit_chunk(date_ajout="2020-01-01T00:00:00", date_maj="2020-01-02T00:00:00")]
    )

    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] > "2026"
    assert row["date_maj"] == ""


def _echange_crud(query_result):
    crud = MilvusEchangeCrud(config=_StubConfig())
    crud._ensure_connected = lambda: None
    crud.collection = _collection("echanges", query_result)
    crud.delete_echanges_by_ids = Mock(
        side_effect=lambda *a: (
            {"status": "success"}
            if crud.collection.query.called
            else pytest.fail("rows deleted before their date_ajout was read")
        )
    )
    return crud


def _correspondance_echange():
    corr = Mock()
    corr.get_correspondance_by_conversation_id.return_value = {
        "status": "success",
        "data": {"id_echange_milvus": "7, 8"},
    }
    corr.delete_correspondance_by_conversation_id.return_value = {"status": "success"}
    return corr


def _echange_chunk(**overrides):
    chunk = {"conversation_id": "c-1", "text": "bonjour", "embedding": [0.1] * 4}
    chunk.update(overrides)
    return chunk


def test_update_echange_keeps_oldest_date_ajout_and_sets_date_maj():
    crud = _echange_crud(_OLD_ROWS)

    result = crud.update_echange([_echange_chunk()], "c-1", _correspondance_echange())

    assert result["status"] == "success"
    (_, kwargs) = crud.collection.query.call_args
    assert kwargs["expr"] == "id in [7, 8]"
    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] == "2025-02-01T09:00:00.000001"
    assert row["date_maj"] > row["date_ajout"]


def test_update_echange_read_failure_does_not_block_the_update():
    crud = _echange_crud(RuntimeError("query timeout"))

    result = crud.update_echange([_echange_chunk()], "c-1", _correspondance_echange())

    assert result["status"] == "success"
    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] > "2026"
    assert row["date_maj"]


def test_insert_echange_still_stamps_now_and_empties_date_maj():
    crud = _echange_crud([])

    crud.insert_echange([_echange_chunk(date_ajout="2020-01-01T00:00:00")])

    row = _inserted_rows(crud)[0]
    assert row["date_ajout"] > "2026"
    assert row["date_maj"] == ""
