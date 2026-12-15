"""
Expressions Milvus et normalisations pour l'alimentation Milvus -> Typesense.

Pourquoi (constat du 2026-11-30, registre Marketplace A692 / A725) :

- `produits_3` melange dans `id_produit` deux espaces d'ids qui se recouvrent :
  les produits du BO (`source == "BO"`) et les fiches scrapees
  (`source == "SITEWEB"`). L'id document Typesense `{id_produit}_{chunk}` ne
  porte pas la source : sans filtre, une fiche scrapee ecrase le produit BO de
  meme id, morceau par morceau. Typesense ne doit donc indexer que le BO.
- `date_maj` etait vide sur toutes les lignes de `produits_3` : common-utils
  (`MilvusProduitCrud.insert_produits`) le remettait a None a chaque ecriture, y
  compris lors d'une mise a jour (suppression puis reinsertion), et reposait
  `date_ajout`. Depuis le correctif common-utils (A775), une mise a jour garde
  la `date_ajout` d'origine et pose `date_maj` : `date_ajout` date les
  nouveautes, `date_maj` les mises a jour. Les lignes ecrites avant gardent
  un `date_maj` vide.

Fonctions pures (pas d'acces Milvus ni Typesense) : testees dans
`tests/test_milvus_filters.py`.
"""
from datetime import datetime, timedelta
from typing import Optional


def and_expr(*parts: Optional[str]) -> Optional[str]:
    """Combine des expressions Milvus par `and`, en ignorant les vides.

    Chaque partie est parenthesee : une partie contenant un `or` garde son sens.
    Retourne None si aucune partie n'est renseignee (= pas de filtre).
    """
    kept = [p.strip() for p in parts if p and p.strip()]
    if not kept:
        return None
    if len(kept) == 1:
        return kept[0]
    return " and ".join(f"({p})" for p in kept)


def recent_expr(since_iso: str) -> str:
    """Lignes ajoutees ou mises a jour depuis `since_iso`.

    `date_ajout` repere les nouveautes, `date_maj` les mises a jour (voir
    docstring du module) : les deux termes sont necessaires. Sur une ligne
    ecrite avant le correctif common-utils, `date_maj` est vide :
    `"" >= since` est faux et ne change rien.
    Les dates sont des chaines ISO ("2026-11-30T03:00:17.252142") : la
    comparaison lexicographique de Milvus suit l'ordre chronologique.
    """
    s = since_iso.replace('"', "")
    return f'date_ajout >= "{s}" or date_maj >= "{s}"'


def shift_since(since_iso: str, margin_hours: float) -> str:
    """Recule `since_iso` de `margin_hours` heures.

    `date_ajout` est ecrit a l'heure du service qui alimente Milvus, `since`
    arrive du cron PHP Ecritel : leurs fuseaux peuvent differer. Reculer le
    point de depart ne coute qu'un recouvrement (l'upsert Typesense est
    idempotent). Une date illisible est rendue telle quelle.
    """
    if not margin_hours or margin_hours <= 0:
        return since_iso
    try:
        dt = datetime.fromisoformat(since_iso)
    except (TypeError, ValueError):
        return since_iso
    return (dt - timedelta(hours=margin_hours)).strftime("%Y-%m-%dT%H:%M:%S")


def first_image(url_images: Optional[str]) -> str:
    """Premier chemin d'image d'un `url_images` Milvus.

    Milvus stocke soit un chemin (`/images/produit-2/...jpg`), soit une liste
    separee par des virgules (`/images/v2/...jpg, /images/v3/...jpg`). Le
    front (`recup_info_prod_typesense`, puis `search_ajax.php`) colle la
    valeur brute derriere le nom d'hote : une liste y donnerait une URL
    cassee. On ne garde que le premier chemin.
    """
    if not url_images:
        return ""
    for part in str(url_images).split(","):
        p = part.strip()
        if p:
            return p
    return ""
