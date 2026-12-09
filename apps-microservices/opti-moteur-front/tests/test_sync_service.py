"""Tests de la sync incrementale Milvus -> Typesense, sans Milvus ni Typesense reels.

Verifie les 3 corrections du 2026-11-30 :
  - seuls les produits BO sont lus (source == "BO"), y compris pour les orphelins ;
  - les nouveautes / MAJ sont reperees par date_ajout OU date_maj (date_maj posee
    seulement depuis le correctif common-utils A775) ;
  - au-dela de max_orphan_delete, la purge ne supprime rien et le signale.
"""
import asyncio

import pytest

from app.core.credentials import settings
from app.router.sync import SyncResponse
from app.services import ingestion_service, sync_service


class FakeIterator:
    def __init__(self, rows, batch=2):
        self._batches = [rows[i:i + batch] for i in range(0, len(rows), batch)]

    def next(self):
        return self._batches.pop(0) if self._batches else []

    def close(self):
        pass


class FakeCollection:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.exprs = []

    def query_iterator(self, expr=None, output_fields=None, batch_size=None):
        self.exprs.append(expr)
        return FakeIterator(self.rows)


@pytest.fixture
def fake_col(monkeypatch):
    col = FakeCollection(rows=[
        {"id_produit": "3130", "chunk_number": 1},
        {"id_produit": "19840158", "chunk_number": 1},
        {"id_produit": "19840158", "chunk_number": 2},
    ])
    monkeypatch.setattr(sync_service.milvus, "get_collection", lambda name: col)
    return col


class TestMilvusExpressions:
    def test_recent_bo_et_date_ajout(self, fake_col):
        rows = sync_service._milvus_get_recent("2026-11-29T20:00:00")
        assert len(rows) == 3
        assert fake_col.exprs == [
            '(source == "BO") and '
            '(date_ajout >= "2026-11-29T20:00:00" or date_maj >= "2026-11-29T20:00:00")'
        ]

    def test_ids_orphelins_bo_seulement(self, fake_col):
        ids = sync_service._milvus_get_ids()
        assert ids == {"3130_1", "19840158_1", "19840158_2"}
        assert fake_col.exprs == ['source == "BO"']

    def test_filtre_source_vide_retour_ancien_comportement(self, fake_col, monkeypatch):
        monkeypatch.setattr(settings, "MILVUS_SOURCE_FILTER", "")
        sync_service._milvus_get_ids()
        sync_service._milvus_get_recent("2026-11-29T20:00:00")
        assert fake_col.exprs[0] is None
        assert fake_col.exprs[1].startswith("date_ajout >= ")


@pytest.fixture
def fake_sync(monkeypatch):
    """Remplace tous les acces reseau de sync_incremental ; renvoie l'etat capture."""
    state = {"since": None, "deleted_batches": [], "ts_ids": set(), "milvus_ids": set()}

    def fake_recent(since_iso, limit=0):
        state["since"] = since_iso
        return [{"id_produit": "19840158", "chunk_number": 1, "embedding": [0.0] * 4}]

    class FakeResp:
        def __init__(self, n):
            self._n = n

        def raise_for_status(self):
            pass

        def json(self):
            return {"num_deleted": self._n}

    def fake_delete(url, headers=None, params=None, timeout=None):
        batch = params["filter_by"][len("id:= ["):-1].split(",")
        state["deleted_batches"].append(batch)
        return FakeResp(len(batch))

    monkeypatch.setattr(sync_service, "_milvus_get_recent", fake_recent)
    monkeypatch.setattr(sync_service, "_ts_doc_count", lambda coll: 100)
    monkeypatch.setattr(sync_service, "_ts_flush_upsert", lambda coll, batch: (len(batch), 0))
    monkeypatch.setattr(sync_service, "_ts_export_ids", lambda coll: state["ts_ids"])
    monkeypatch.setattr(sync_service, "_milvus_get_ids", lambda: state["milvus_ids"])
    monkeypatch.setattr(sync_service.requests, "delete", fake_delete)
    return state


class TestSyncIncremental:
    def test_marge_appliquee_a_since(self, fake_sync, monkeypatch):
        monkeypatch.setattr(settings, "SYNC_SINCE_MARGIN_HOURS", 12)
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00", delete_orphans=False)
        assert fake_sync["since"] == "2026-11-29T08:00:00"
        assert r["since_iso"] == "2026-11-29T20:00:00"
        assert r["since_effective_iso"] == "2026-11-29T08:00:00"
        assert r["milvus_recent_rows"] == 1 and r["ts_upserted"] == 1

    def test_orphelins_sous_le_plafond_supprimes(self, fake_sync):
        fake_sync["ts_ids"] = {"1_1", "2_1", "3_1", "4_1"}
        fake_sync["milvus_ids"] = {"1_1"}
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00", max_orphan_delete=10)
        deleted = sorted(i for b in fake_sync["deleted_batches"] for i in b)
        assert deleted == ["2_1", "3_1", "4_1"]
        assert (r["ts_orphans_found"], r["ts_orphans_deleted"], r["ts_orphans_skipped"]) == (3, 3, 0)

    def test_orphelins_au_dela_du_plafond_rien_supprime(self, fake_sync):
        # Cas du premier passage sur produits_prod : ~1 M docs de fiches scrapees.
        fake_sync["ts_ids"] = {"1_1", "2_1", "3_1", "4_1"}
        fake_sync["milvus_ids"] = {"1_1"}
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00", max_orphan_delete=2)
        assert fake_sync["deleted_batches"] == []
        assert (r["ts_orphans_found"], r["ts_orphans_deleted"], r["ts_orphans_skipped"]) == (3, 0, 3)

    def test_plafond_zero_compte_sans_supprimer(self, fake_sync):
        # Etape « comptage » du nettoyage de produits_prod (REINDEX_BO_ONLY.md).
        fake_sync["ts_ids"] = {"1_1", "2_1", "3_1"}
        fake_sync["milvus_ids"] = {"1_1"}
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00", max_orphan_delete=0)
        assert fake_sync["deleted_batches"] == []
        assert (r["ts_orphans_found"], r["ts_orphans_deleted"], r["ts_orphans_skipped"]) == (2, 0, 2)

    def test_plafond_par_defaut_depuis_les_settings(self, fake_sync, monkeypatch):
        monkeypatch.setattr(settings, "SYNC_MAX_ORPHAN_DELETE", 1)
        fake_sync["ts_ids"] = {"1_1", "2_1", "3_1"}  # milvus_ids vide : 3 orphelins > plafond 1
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00")
        assert r["ts_orphans_skipped"] == 3 and fake_sync["deleted_batches"] == []

    def test_reponse_api_valide(self, fake_sync):
        r = sync_service.sync_incremental(since_iso="2026-11-29T20:00:00", delete_orphans=False)
        resp = SyncResponse(**r)
        assert resp.ts_orphans_skipped == 0 and resp.since_effective_iso == "2026-11-29T08:00:00"


class TestIngestion:
    def test_row_to_doc_garde_la_premiere_image(self):
        doc = ingestion_service._row_to_doc({
            "id_produit": "19840158", "chunk_number": 1, "embedding": [0.0],
            "url_images": "/images/v2/produit-2/8/5/1/a.jpg, /images/v3/produit-2/8/5/1/a.jpg",
        })
        assert doc["id"] == "19840158_1"
        assert doc["url_images"] == "/images/v2/produit-2/8/5/1/a.jpg"

    def test_ingest_by_category_bo_seulement(self, monkeypatch):
        captured = {}

        async def fake_query(collection_name, expr, output_fields, limit=16384):
            captured["expr"] = expr
            return []

        monkeypatch.setattr(ingestion_service.milvus, "query", fake_query)
        monkeypatch.setattr(ingestion_service.typesense_client, "create_collection_if_missing", lambda n: {})
        monkeypatch.setattr(ingestion_service.typesense_client, "collection_stats", lambda n: {"num_documents": 0})

        asyncio.run(ingestion_service.ingest_by_category(
            'Compresseur "haute pression"', ts_collection="produits_test",
            extra_filter='etat == "Client"',
        ))
        assert captured["expr"] == (
            '(categorie == "Compresseur haute pression") and (source == "BO") and (etat == "Client")'
        )
