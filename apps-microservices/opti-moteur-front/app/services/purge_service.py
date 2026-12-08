"""
Purge des fiches scrapees (source SITEWEB) de la collection Typesense servie.

Une fiche scrapee et un produit BO peuvent porter le meme id_produit, et l'id
document Typesense `{id_produit}_{chunk}` ne porte pas la source. Chaque
document Typesense est donc classe d'apres les ids documents de Milvus :

  - scrapes seuls : id present en SITEWEB et absent du BO
                    -> etape "supprimer" ;
  - collisions    : id present en SITEWEB ET dans le BO ; le document contient
                    la version ecrite en dernier, souvent la fiche scrapee
                    -> etape "reecrire" (upsert de la version BO) ;
  - autres orphelins : ni BO ni SITEWEB (produits BO supprimes...) : laisses a
                    la synchro quotidienne et a son plafond.

Dans l'autre sens, les documents BO de Milvus absents de Typesense (retard que
la synchro quotidienne, limitee aux derniers jours, ne rattrape jamais)
                    -> etape "rattraper" (upsert de la version BO, comme
                    "reecrire") ; perimetre "tous" : tous les produits BO, pour
                    remettre aussi a jour ceux modifies sans etre resynchronises.

Chaque appel recalcule tout et traite au plus `lot` elements : aucun etat
entre deux appels, quel que soit le pod qui repond. Le script Ecritel
enchaine les appels. Tout est idempotent : un appel coupe se relance.

Garde-fous de l'etape "supprimer" :
  - `plafond` obligatoire (nombre annonce par "compter", plus une marge) ;
  - lecture Milvus BO complete : sinon un produit BO non lu serait pris pour
    une fiche scrapee et retire de la recherche.
"""
import json
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from app.core.credentials import settings
from app.core.milvus_connector import milvus
from app.services import sync_service
from app.services.ingestion_service import MILVUS_OUTPUT_FIELDS, _row_to_doc
from app.utils.milvus_filters import and_expr

logger = logging.getLogger(__name__)

ETAPES = ("compter", "supprimer", "reecrire", "rattraper")
PERIMETRES = ("absents", "tous")
# Taille maximale de l'echantillon d'ids absents renvoye (controle dans le BO).
ECHANTILLON_MAX = 1000

# Part minimale des lignes BO comptees par Milvus (count(*)) qui doivent avoir
# ete lues avant toute suppression.
COMPLETUDE_MIN = 0.995
# Ids produits par requete Milvus (reecrire, rattraper) et documents par import Typesense.
MILVUS_IDS_PAR_REQUETE = 100
TS_DOCS_PAR_IMPORT = 500

# Un id document n'est supprime que s'il a cette forme (il entre tel quel
# dans le filter_by Typesense).
_ID_DOC_SUR = re.compile(r"^[A-Za-z0-9-]+_[0-9]+$")


class PurgeRefusee(Exception):
    """Garde-fou declenche : rien n'a ete modifie."""


def _id_produit(doc_id: str) -> str:
    return doc_id.rsplit("_", 1)[0]


def _cle_id(id_produit: str) -> Tuple[int, int, str]:
    """Ordre numerique des id_produit (curseur de reecrire et rattraper)."""
    s = str(id_produit)
    return (0, int(s), "") if s.isdigit() else (1, 0, s)


def _milvus_compte(expr: str) -> Optional[int]:
    """count(*) Milvus pour ce filtre ; None si indisponible."""
    try:
        col = milvus.get_collection(settings.MILVUS_COLLECTION)
        res = col.query(expr=expr, output_fields=["count(*)"])
        return int(res[0]["count(*)"])
    except Exception as e:
        logger.warning(f"count(*) Milvus indisponible ({expr}) : {e}")
        return None


def _analyser(coll: str) -> Dict[str, Any]:
    """Classe les documents Typesense (voir docstring du module)."""
    filtre_bo = and_expr(settings.MILVUS_SOURCE_FILTER)
    filtre_scrapes = and_expr(settings.MILVUS_SCRAPED_FILTER)

    ts_ids = sync_service._ts_export_ids(coll)
    bo_ids, bo_lignes = sync_service._milvus_doc_ids(filtre_bo)
    bo_compte = _milvus_compte(filtre_bo)

    scrapes_seuls = set()
    collisions = set()
    scrapes_lignes = 0
    for doc_id in sync_service._milvus_iter_doc_ids(filtre_scrapes):
        scrapes_lignes += 1
        if doc_id not in ts_ids:
            continue
        if doc_id in bo_ids:
            collisions.add(doc_id)
        else:
            scrapes_seuls.add(doc_id)

    hors_bo = sum(1 for d in ts_ids if d not in bo_ids)
    bo_absents = {d for d in bo_ids if d not in ts_ids}

    return {
        "ts_docs": len(ts_ids),
        "milvus_bo_docs": len(bo_ids),
        "milvus_bo_lignes": bo_lignes,
        "milvus_bo_compte": bo_compte,
        "milvus_bo_complet": bo_compte is not None and bo_lignes >= bo_compte * COMPLETUDE_MIN,
        "milvus_scrapes_lignes": scrapes_lignes,
        "scrapes_seuls": scrapes_seuls,
        "collisions": collisions,
        "ts_autres_orphelins": hors_bo - len(scrapes_seuls),
        "bo_absents_ts": len(bo_absents),
        "bo_ids": bo_ids,
        "bo_absents": bo_absents,
    }


def _reecrire_depuis_bo(coll: str, ids_produits: List[str]) -> Tuple[int, int, int]:
    """Upsert dans Typesense de la version BO de ces produits.

    Returns: (documents ecrits, erreurs, lignes Milvus lues)
    """
    col = milvus.get_collection(settings.MILVUS_COLLECTION)
    ok = err = lues = 0
    buffer: List[str] = []
    for i in range(0, len(ids_produits), MILVUS_IDS_PAR_REQUETE):
        lot = ids_produits[i:i + MILVUS_IDS_PAR_REQUETE]
        quoted = ",".join('"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"' for p in lot)
        expr = and_expr(f"id_produit in [{quoted}]", settings.MILVUS_SOURCE_FILTER)
        # Une erreur Milvus remonte : l'appel echoue, le script relance au meme curseur.
        rows = col.query(expr=expr, output_fields=MILVUS_OUTPUT_FIELDS, limit=16384)
        lues += len(rows)
        for row in rows:
            try:
                buffer.append(json.dumps(_row_to_doc(row), ensure_ascii=False))
            except Exception as e:
                logger.warning(f"row_to_doc error: {e}")
                err += 1
                continue
            if len(buffer) >= TS_DOCS_PAR_IMPORT:
                o, e = sync_service._ts_flush_upsert(coll, buffer)
                ok += o
                err += e
                buffer = []
    if buffer:
        o, e = sync_service._ts_flush_upsert(coll, buffer)
        ok += o
        err += e
    return ok, err, lues


def purge_scrapes(
    etape: str = "compter",
    ts_collection: Optional[str] = None,
    lot: int = 100000,
    plafond: Optional[int] = None,
    apres_id: Optional[str] = None,
    perimetre: str = "absents",
    echantillon: int = 0,
) -> Dict[str, Any]:
    """
    Args:
      etape : "compter" (rien n'est modifie), "supprimer", "reecrire" ou "rattraper".
      lot : supprimer = documents au plus ; reecrire, rattraper = produits au plus.
      plafond : supprimer seulement, obligatoire. Refus si plus de documents
                sont a supprimer (lecture differente du comptage).
      apres_id : reecrire et rattraper ; ne traite que les id_produit
                 numeriquement superieurs (curseur renvoye par l'appel precedent).
      perimetre : rattraper seulement. "absents" : produits BO dont au moins un
                  document manque dans Typesense ; "tous" : tous les produits BO.
      echantillon : nombre d'id_produit absents de Typesense, tires au hasard,
                    renvoyes dans `exemples_bo_absents` (controle dans le BO).
    """
    if etape not in ETAPES:
        raise PurgeRefusee(f"etape inconnue : {etape} (attendu : {', '.join(ETAPES)})")
    if perimetre not in PERIMETRES:
        raise PurgeRefusee(f"perimetre inconnu : {perimetre} (attendu : {', '.join(PERIMETRES)})")
    if not 0 <= echantillon <= ECHANTILLON_MAX:
        raise PurgeRefusee(f"echantillon : entre 0 et {ECHANTILLON_MAX}")
    if not (settings.MILVUS_SOURCE_FILTER or "").strip() or not (settings.MILVUS_SCRAPED_FILTER or "").strip():
        raise PurgeRefusee("MILVUS_SOURCE_FILTER et MILVUS_SCRAPED_FILTER doivent etre renseignes")
    if etape == "supprimer" and plafond is None:
        raise PurgeRefusee("plafond obligatoire pour supprimer : lancer d'abord l'etape compter")

    coll = ts_collection or settings.TYPESENSE_COLLECTION
    start = time.time()
    docs_before = sync_service._ts_doc_count(coll)
    a = _analyser(coll)
    scrapes_seuls = a.pop("scrapes_seuls")
    collisions = a.pop("collisions")
    bo_ids = a.pop("bo_ids")
    bo_absents = a.pop("bo_absents")
    a_supprimer = len(scrapes_seuls)

    produits_collision = sorted({_id_produit(d) for d in collisions}, key=_cle_id)
    produits_absents = sorted({_id_produit(d) for d in bo_absents}, key=_cle_id)
    if etape == "rattraper":
        if perimetre == "tous":
            produits_cible = sorted({_id_produit(d) for d in bo_ids}, key=_cle_id)
        else:
            produits_cible = produits_absents
    else:
        produits_cible = produits_collision
    del bo_ids, bo_absents
    if apres_id:
        curseur = _cle_id(apres_id)
        produits_a_reecrire = [p for p in produits_cible if _cle_id(p) > curseur]
    else:
        produits_a_reecrire = produits_cible
    exemples = sorted(random.sample(produits_absents, min(echantillon, len(produits_absents))), key=_cle_id)

    logger.info(f"purge_scrapes {etape} | coll={coll} ts={a['ts_docs']} "
                f"scrapes_seuls={a_supprimer} collisions={len(collisions)} "
                f"bo_absents={a['bo_absents_ts']} "
                f"bo_lignes={a['milvus_bo_lignes']}/{a['milvus_bo_compte']}")

    supprimes = 0
    ids_ignores = 0
    reecrits_docs = reecriture_erreurs = reecriture_lignes = 0
    reecrits_produits = 0
    prochain_apres_id = apres_id

    if etape == "supprimer":
        if not a["milvus_bo_complet"]:
            raise PurgeRefusee(
                f"lecture Milvus BO incomplete ou non verifiable : {a['milvus_bo_lignes']} lignes lues, "
                f"count(*) = {a['milvus_bo_compte']}. Rien n'est supprime ; relancer plus tard."
            )
        if a_supprimer > plafond:
            raise PurgeRefusee(
                f"{a_supprimer} documents a supprimer, au-dela du plafond {plafond}. "
                f"Rien n'est supprime : refaire le comptage."
            )
        sures = sorted(d for d in scrapes_seuls if _ID_DOC_SUR.match(d))
        ids_ignores = a_supprimer - len(sures)
        supprimes = sync_service._ts_delete_ids(coll, sures[:lot])

    elif etape in ("reecrire", "rattraper"):
        cible = produits_a_reecrire[:lot]
        if cible:
            reecrits_docs, reecriture_erreurs, reecriture_lignes = _reecrire_depuis_bo(coll, cible)
            reecrits_produits = len(cible)
            prochain_apres_id = cible[-1]

    return {
        "etape": etape,
        "ts_collection": coll,
        "ts_docs_before": docs_before,
        "ts_docs_after": sync_service._ts_doc_count(coll),
        **a,
        "ts_scrapes_seuls": a_supprimer,
        "ts_collisions_docs": len(collisions),
        "ts_collisions_produits": len(produits_collision),
        "bo_absents_produits": len(produits_absents),
        "exemples_bo_absents": exemples,
        "perimetre": perimetre if etape == "rattraper" else None,
        "supprimes": supprimes,
        "ids_ignores": ids_ignores,
        "restants_a_supprimer": a_supprimer - ids_ignores - supprimes,
        "reecrits_produits": reecrits_produits,
        "reecrits_docs": reecrits_docs,
        "reecriture_erreurs": reecriture_erreurs,
        "reecriture_lignes_milvus": reecriture_lignes,
        "prochain_apres_id": prochain_apres_id,
        "restants_a_reecrire": len(produits_a_reecrire) - reecrits_produits,
        "duree_s": round(time.time() - start, 2),
    }
