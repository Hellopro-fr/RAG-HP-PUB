"""Tests de la purge des fiches scrapees (/sync/purge-scrapes), sans Milvus ni Typesense reels.

Jeu de donnees (ids documents `{id_produit}_{chunk}`) :
  - BO dans Milvus      : 3130_1, 65109_1, 19840158_1, 19840158_2, 7_1
  - SITEWEB dans Milvus : 3130_1, 3130_2 (3130 en collision, 2e morceau scrape seul),
                          501466_1, 501466_2 (scrape seul), 900_1 (absent de Typesense)
  - Typesense           : 3130_1, 3130_2, 65109_1, 501466_1, 501466_2, 42_1 (produit BO supprime)
  -> produits BO absents de Typesense : 7 et 19840158 (etape rattraper)
"""
import json

import pytest
from fastapi import HTTPException

from app.core.credentials import settings
from app.router import sync as sync_router
from app.services import purge_service, sync_service

BO = ["3130_1", "65109_1", "19840158_1", "19840158_2", "7_1"]
SITEWEB = ["3130_1", "3130_2", "501466_1", "501466_2", "900_1"]
TS = {"3130_1", "3130_2", "65109_1", "501466_1", "501466_2", "42_1"}


class FakeCol:
    def __init__(self, state):
        self.state = state

    def query(self, expr=None, output_fields=None, limit=None):
        if output_fields == ["count(*)"]:
            if self.state["compte"] is None:
                raise RuntimeError("count indisponible")
            return [{"count(*)": self.state["compte"]}]
        self.state["requetes"].append(expr)
        rows = []
        for doc_id in BO:
            pid, ch = doc_id.rsplit("_", 1)
            if f'"{pid}"' in expr:
                rows.append({"id_produit": pid, "chunk_number": int(ch), "embedding": [0.0] * 4})
        return rows


@pytest.fixture
def fake(monkeypatch):
    state = {"compte": len(BO), "bo": list(BO), "supprimes": [], "upserts": [], "requetes": [],
             "exprs_iter": []}

    def fake_iter(expr):
        state["exprs_iter"].append(expr)
        if expr == 'source == "BO"':
            return iter(state["bo"])
        if expr == 'source == "SITEWEB"':
            return iter(SITEWEB)
        raise AssertionError(f"filtre inattendu : {expr}")

    def fake_delete(coll, ids):
        state["supprimes"].extend(ids)
        return len(ids)

    def fake_upsert(coll, batch):
        state["upserts"].extend(batch)
        return len(batch), 0

    monkeypatch.setattr(sync_service, "_ts_export_ids", lambda coll: set(TS))
    monkeypatch.setattr(sync_service, "_milvus_iter_doc_ids", fake_iter)
    monkeypatch.setattr(sync_service, "_ts_doc_count", lambda coll: len(TS))
    monkeypatch.setattr(sync_service, "_ts_delete_ids", fake_delete)
    monkeypatch.setattr(sync_service, "_ts_flush_upsert", fake_upsert)
    monkeypatch.setattr(purge_service.milvus, "get_collection", lambda name: FakeCol(state))
    return state


class TestCompter:
    def test_classement(self, fake):
        r = purge_service.purge_scrapes("compter")
        assert r["ts_scrapes_seuls"] == 3            # 3130_2, 501466_1, 501466_2
        assert r["ts_collisions_docs"] == 1          # 3130_1
        assert r["ts_collisions_produits"] == 1
        assert r["ts_autres_orphelins"] == 1         # 42_1
        assert r["bo_absents_ts"] == 3               # 19840158_1, 19840158_2, 7_1
        assert r["bo_absents_produits"] == 2         # 7, 19840158
        assert r["exemples_bo_absents"] == [] and r["perimetre"] is None
        assert r["milvus_bo_complet"] is True
        assert r["milvus_scrapes_lignes"] == 5
        assert (r["supprimes"], r["reecrits_docs"]) == (0, 0)
        assert fake["supprimes"] == [] and fake["upserts"] == []

    def test_lit_bo_et_siteweb(self, fake):
        purge_service.purge_scrapes("compter")
        assert fake["exprs_iter"] == ['source == "BO"', 'source == "SITEWEB"']


class TestSupprimer:
    def test_supprime_les_scrapes_seuls(self, fake):
        r = purge_service.purge_scrapes("supprimer", plafond=3)
        assert sorted(fake["supprimes"]) == ["3130_2", "501466_1", "501466_2"]
        assert "3130_1" not in fake["supprimes"]     # collision : on ne retire pas le produit BO
        assert "42_1" not in fake["supprimes"]       # orphelin non scrape : laisse a la synchro
        assert (r["supprimes"], r["restants_a_supprimer"]) == (3, 0)

    def test_par_lots(self, fake):
        r = purge_service.purge_scrapes("supprimer", plafond=3, lot=2)
        assert fake["supprimes"] == ["3130_2", "501466_1"]
        assert r["restants_a_supprimer"] == 1

    def test_plafond_obligatoire(self, fake):
        with pytest.raises(purge_service.PurgeRefusee, match="plafond obligatoire"):
            purge_service.purge_scrapes("supprimer")
        assert fake["supprimes"] == []

    def test_plafond_depasse(self, fake):
        with pytest.raises(purge_service.PurgeRefusee, match="au-dela du plafond"):
            purge_service.purge_scrapes("supprimer", plafond=2)
        assert fake["supprimes"] == []

    def test_lecture_bo_incomplete(self, fake):
        # Un produit BO non lu serait pris pour une fiche scrapee (ici 3130_1).
        fake["bo"] = [d for d in BO if d != "3130_1"]
        with pytest.raises(purge_service.PurgeRefusee, match="incomplete"):
            purge_service.purge_scrapes("supprimer", plafond=100)
        assert fake["supprimes"] == []

    def test_count_indisponible(self, fake):
        fake["compte"] = None
        with pytest.raises(purge_service.PurgeRefusee, match="non verifiable"):
            purge_service.purge_scrapes("supprimer", plafond=100)
        assert fake["supprimes"] == []

    def test_filtres_vides_refuses(self, fake, monkeypatch):
        monkeypatch.setattr(settings, "MILVUS_SOURCE_FILTER", "")
        with pytest.raises(purge_service.PurgeRefusee, match="renseignes"):
            purge_service.purge_scrapes("compter")

    def test_id_douteux_jamais_envoye(self, fake, monkeypatch):
        monkeypatch.setattr(sync_service, "_ts_export_ids", lambda coll: set(TS) | {"1,2_1"})
        monkeypatch.setattr(sync_service, "_milvus_iter_doc_ids",
                            lambda expr: iter(BO if expr == 'source == "BO"' else SITEWEB + ["1,2_1"]))
        r = purge_service.purge_scrapes("supprimer", plafond=10)
        assert "1,2_1" not in fake["supprimes"]
        assert (r["ids_ignores"], r["restants_a_supprimer"]) == (1, 0)


class TestReecrire:
    def test_reecrit_la_version_bo(self, fake):
        r = purge_service.purge_scrapes("reecrire")
        assert len(fake["requetes"]) == 1
        assert '"3130"' in fake["requetes"][0] and 'source == "BO"' in fake["requetes"][0]
        assert [d for d in fake["upserts"] if '"id": "3130_1"' in d]
        assert (r["reecrits_produits"], r["reecrits_docs"], r["restants_a_reecrire"]) == (1, 1, 0)
        assert r["prochain_apres_id"] == "3130"
        assert fake["supprimes"] == []

    def test_curseur(self, fake):
        r = purge_service.purge_scrapes("reecrire", apres_id="3130")
        assert fake["requetes"] == [] and r["reecrits_produits"] == 0
        assert r["prochain_apres_id"] == "3130"

    def test_ordre_numerique(self):
        assert sorted(["900", "10000", "3130"], key=purge_service._cle_id) == ["900", "3130", "10000"]


class TestRattraper:
    def test_ecrit_les_produits_absents(self, fake):
        r = purge_service.purge_scrapes("rattraper")
        assert len(fake["requetes"]) == 1
        req = fake["requetes"][0]
        assert '"7"' in req and '"19840158"' in req and 'source == "BO"' in req
        assert '"3130"' not in req and '"65109"' not in req    # deja dans Typesense
        ecrits = sorted(json.loads(d)["id"] for d in fake["upserts"])
        assert ecrits == ["19840158_1", "19840158_2", "7_1"]
        assert (r["reecrits_produits"], r["reecrits_docs"], r["restants_a_reecrire"]) == (2, 3, 0)
        assert r["prochain_apres_id"] == "19840158" and r["perimetre"] == "absents"
        assert fake["supprimes"] == []

    def test_par_lots_avec_curseur(self, fake):
        r = purge_service.purge_scrapes("rattraper", lot=1)
        assert (r["reecrits_produits"], r["prochain_apres_id"], r["restants_a_reecrire"]) == (1, "7", 1)
        r = purge_service.purge_scrapes("rattraper", lot=1, apres_id="7")
        assert (r["reecrits_produits"], r["prochain_apres_id"], r["restants_a_reecrire"]) == (1, "19840158", 0)
        assert '"7"' not in fake["requetes"][1]

    def test_perimetre_tous(self, fake):
        r = purge_service.purge_scrapes("rattraper", perimetre="tous")
        ecrits = sorted(json.loads(d)["id"] for d in fake["upserts"])
        assert ecrits == sorted(BO)
        assert (r["reecrits_produits"], r["reecrits_docs"]) == (4, 5)
        assert r["prochain_apres_id"] == "19840158"           # ordre numerique : 7, 3130, 65109, 19840158

    def test_reecrire_ignore_les_absents(self, fake):
        purge_service.purge_scrapes("reecrire")
        assert '"7"' not in fake["requetes"][0]

    def test_echantillon(self, fake):
        r = purge_service.purge_scrapes("compter", echantillon=10)
        assert r["exemples_bo_absents"] == ["7", "19840158"]
        r = purge_service.purge_scrapes("compter", echantillon=1)
        assert len(r["exemples_bo_absents"]) == 1 and r["exemples_bo_absents"][0] in ("7", "19840158")
        assert fake["upserts"] == []

    def test_parametres_refuses(self, fake):
        with pytest.raises(purge_service.PurgeRefusee, match="perimetre inconnu"):
            purge_service.purge_scrapes("rattraper", perimetre="partiel")
        with pytest.raises(purge_service.PurgeRefusee, match="echantillon"):
            purge_service.purge_scrapes("compter", echantillon=purge_service.ECHANTILLON_MAX + 1)
        assert fake["upserts"] == []


class TestRoute:
    def test_jeton(self, fake):
        with pytest.raises(HTTPException) as e:
            sync_router.purge_scrapes_endpoint(sync_router.PurgeScrapesRequest(), x_sync_token="faux")
        assert e.value.status_code == 403

    def test_garde_fou_en_409(self, fake):
        req = sync_router.PurgeScrapesRequest(etape="supprimer")
        with pytest.raises(HTTPException) as e:
            sync_router.purge_scrapes_endpoint(req, x_sync_token=sync_router.SYNC_TOKEN)
        assert e.value.status_code == 409
        assert fake["supprimes"] == []

    def test_rattraper_par_la_route(self, fake):
        req = sync_router.PurgeScrapesRequest(etape="rattraper", lot=5, echantillon=2)
        r = sync_router.purge_scrapes_endpoint(req, x_sync_token=sync_router.SYNC_TOKEN)
        assert (r.etape, r.perimetre, r.reecrits_produits) == ("rattraper", "absents", 2)
        assert r.exemples_bo_absents == ["7", "19840158"]

    def test_reponse_complete(self, fake):
        r = sync_router.purge_scrapes_endpoint(sync_router.PurgeScrapesRequest(),
                                               x_sync_token=sync_router.SYNC_TOKEN)
        assert r.etape == "compter" and r.ts_scrapes_seuls == 3

    def test_routes_longues_hors_boucle(self):
        # En `async def`, le travail bloquant gelait le pod pendant toute la synchro.
        import inspect
        assert not inspect.iscoroutinefunction(sync_router.sync_incremental_endpoint)
        assert not inspect.iscoroutinefunction(sync_router.purge_scrapes_endpoint)
