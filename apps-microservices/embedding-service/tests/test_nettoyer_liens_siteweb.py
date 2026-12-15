"""Tests du script du stock (app/scripts/nettoyer_liens_siteweb.py) : retrait des liens web des pages déjà indexées
dans siteweb_2.

Ni Milvus, ni Redis, ni service d'embedding : la collection, le verrou, la garde et Embedding sont remplacés par des
doubles en mémoire. Le faux découpage coupe en mots avec un recouvrement, à la manière du découpage du flux.
pymilvus n'est pas installé sur les postes de dev : s'il manque, il est remplacé dans sys.modules, pour que le vrai
MilvusWebsiteCrud (et son _INSERT_FIELDS) se charge. Le script et liens_web.py sont chargés par leur chemin (même
méthode que test_processor_siteweb.py). Les sauvegardes sont écrites dans des dossiers temporaires.
"""
import asyncio
import importlib.util
import json
import re
import sys
import tempfile
import types
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
SCRIPT_PATH = SERVICE / "app" / "scripts" / "nettoyer_liens_siteweb.py"
LIENS_WEB_PATH = SERVICE / "app" / "core" / "liens_web.py"
COMMON_UTILS_SRC = SERVICE.parents[1] / "libs" / "common-utils" / "src"

DOMAINE = "exemple.fr"
URL_LIENS = "https://www.exemple.fr/produits/silos"
URL_SANS_LIEN = "https://www.exemple.fr/societe"
URL_ACCUEIL = "https://www.exemple.fr/"
MOTIFS = ("](http", "](/", "](#", "](javascript:")
TEXTE_LIENS = (
    "Nos [silos](/produits/silos) et nos [trémies](https://www.exemple.fr/tremies) sont fabriqués en France "
    "depuis 1990. Écrivez-nous à [contact@exemple.fr](mailto:contact@exemple.fr) ou appelez le "
    "[01 23 45 67 89](tel:+33123456789). ![Silo de stockage](/media/silo.jpg) Demandez un "
    "[devis gratuit](/devis) ou revenez en [haut de page](#haut)."
)
TEXTE_SANS_LIEN = (
    "Exemple fabrique des silos et des trémies pour l'agriculture et l'industrie, en France et en Europe, "
    "avec un bureau d'études intégré et une équipe de pose."
)
CHAMPS_PAGE = {
    "domaine": DOMAINE, "categorie": "Silos", "id_categorie": "12", "fournisseur": "Exemple SAS",
    "id_fournisseur": "345", "etat": "1", "affichage": "1", "source": "crawler", "fichier_source": "000000001.json",
}
DATE_AJOUT_LA_PLUS_ANCIENNE = "2026-01-05T10:00:00.000001"


def _charger_module(nom, chemin):
    spec = importlib.util.spec_from_file_location(nom, chemin)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _faux_pymilvus():
    faux = types.ModuleType("pymilvus")
    for nom in ("connections", "utility", "FieldSchema", "CollectionSchema", "DataType", "Collection"):
        setattr(faux, nom, None)
    faux.MilvusException = type("MilvusException", (Exception,), {})
    return faux


@pytest.fixture
def nettoyage(monkeypatch):
    try:
        import common_utils.database.Utils  # noqa: F401
    except ImportError:
        monkeypatch.syspath_prepend(str(COMMON_UTILS_SRC))
    try:
        import pymilvus  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "pymilvus", _faux_pymilvus())
    monkeypatch.setitem(
        sys.modules, "embedding_service.core.liens_web", _charger_module("liens_web_sous_test", LIENS_WEB_PATH)
    )
    return _charger_module("nettoyer_liens_siteweb_sous_test", SCRIPT_PATH)


def decouper(texte, taille, recouvrement):
    """Découpage en mots : `taille` mots par morceau, les `recouvrement` derniers repris au début du suivant."""
    if not texte:
        return []
    mots, morceaux, debut = texte.split(" "), [], 0
    while True:
        fin = min(debut + taille, len(mots))
        morceaux.append(" ".join(mots[debut:fin]))
        if fin == len(mots):
            return morceaux
        debut = fin - recouvrement


class FauxEmbedding:
    """Même interface qu'Embedding pour le script : _clean_text, _create_chunks, embed_data_clean."""

    def __init__(self, taille=8, recouvrement=3, sans_vecteur=(), refus=False):
        self.taille, self.recouvrement = taille, recouvrement
        self.sans_vecteur, self.refus = set(sans_vecteur), refus

    @staticmethod
    def _clean_text(text):
        return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""

    async def _create_chunks(self, text, template):
        assert template == "autre"
        return decouper(text, self.taille, self.recouvrement)

    async def embed_data_clean(self, data):
        if self.refus:
            raise ValueError("payload_too_large")
        textes = await self._create_chunks(self._clean_text(data.get("text", "")), "autre")
        sortie = []
        for i, texte in enumerate(textes):
            if i + 1 in self.sans_vecteur:
                continue
            ligne = {k: v for k, v in data.items() if k != "text"}
            ligne.update(embedding=[0.5] * 4, text=texte, chunk_id=str(i + 1), chunk_number=i + 1,
                         total_chunks=len(textes), _diag="champ hors schéma")
            sortie.append(ligne)
        return sortie


class FauxIterateur:
    def __init__(self, lignes, taille):
        self.lots = [lignes[i:i + taille] for i in range(0, len(lignes), taille)]
        self.ferme = False

    def next(self):
        return self.lots.pop(0) if self.lots else []

    def close(self):
        self.ferme = True


class FausseGarde:
    def __init__(self):
        self.actif, self.entrees = False, 0

    @contextmanager
    def slot(self):
        assert not self.actif
        self.actif, self.entrees = True, self.entrees + 1
        try:
            yield "bail"
        finally:
            self.actif = False


class FausseCollection:
    """siteweb_2 en mémoire : lit les trois formes d'expression du script, note ses lectures et ses écritures."""

    _RE_EGAL = re.compile(r'^(domaine|url) == "((?:[^"\\]|\\.)*)"$')
    _RE_IDS = re.compile(r"^id in \[([0-9, ]*)\]$")

    def __init__(self, lignes, garde=None, echecs_suppression=0):
        self.lignes = {ligne["id"]: dict(ligne) for ligne in lignes}
        self.garde, self.echecs_suppression = garde, echecs_suppression
        self.prochain_id, self.lectures, self.ecritures = 100000, 0, []
        self.avant_requete_url = []  # crochets joués une fois, avant la prochaine requête par url
        self.avant_insertion = []  # crochets joués une fois, avant la prochaine insertion

    def _selection(self, expr):
        m = self._RE_EGAL.match(expr)
        if m:
            champ, valeur = m.group(1), re.sub(r"\\(.)", r"\1", m.group(2))
            return [ligne for ligne in self.lignes.values() if ligne.get(champ) == valeur]
        m = self._RE_IDS.match(expr)
        assert m, "expression inattendue : " + expr
        ids = {int(x) for x in m.group(1).split(",") if x.strip()}
        return [ligne for ligne in self.lignes.values() if ligne["id"] in ids]

    @staticmethod
    def _projection(ligne, champs):
        return {k: ligne[k] for k in ["id"] + list(champs) if k in ligne}

    def query_iterator(self, batch_size, expr, output_fields, **kwargs):
        assert kwargs.get("consistency_level") == "Strong"
        self.lectures += 1
        return FauxIterateur([self._projection(ligne, output_fields) for ligne in self._selection(expr)], batch_size)

    def query(self, expr, output_fields, **kwargs):
        assert kwargs.get("consistency_level") == "Strong"
        if expr.startswith("url == "):
            while self.avant_requete_url:
                self.avant_requete_url.pop(0)(self)
        return [self._projection(ligne, output_fields) for ligne in self._selection(expr)]

    def insert(self, lignes, timeout=None):
        assert self.garde is not None and self.garde.actif, "insertion hors de la garde"
        while self.avant_insertion:
            self.avant_insertion.pop(0)(self)
        ids = []
        for ligne in lignes:
            self.prochain_id += 1
            self.lignes[self.prochain_id] = dict(ligne, id=self.prochain_id)
            ids.append(self.prochain_id)
        self.ecritures.append(("insert", ids))
        return types.SimpleNamespace(primary_keys=ids)

    def delete(self, expr, timeout=None):
        assert self.garde is not None and self.garde.actif, "suppression hors de la garde"
        assert expr.startswith("id in ["), "suppression autrement que par id : " + expr
        if self.echecs_suppression:
            self.echecs_suppression -= 1
            raise RuntimeError("Milvus indisponible")
        ids = sorted(ligne["id"] for ligne in self._selection(expr))
        for i in ids:
            del self.lignes[i]
        self.ecritures.append(("delete", ids))


class FauxRedis:
    def __init__(self):
        self.cles, self.prolongations = {}, 0

    def set(self, cle, valeur, nx=False, ex=None):
        assert nx and ex
        if cle in self.cles:
            return None
        self.cles[cle] = valeur
        return True

    def eval(self, script, nb_cles, cle, jeton, *args):
        if self.cles.get(cle) != jeton:
            return 0
        if "EXPIRE" in script:
            self.prolongations += 1
        else:
            del self.cles[cle]
        return 1


def morceaux(url, page_type, texte, premier_id, taille=8, recouvrement=3):
    """Morceaux indexés d'une page, comme les écrit la chaîne (date_ajout à la microseconde près par morceau)."""
    textes = decouper(texte, taille, recouvrement)
    return [
        {"id": premier_id + i, "url": url, "page_type": page_type, **CHAMPS_PAGE, "text": t, "embedding": [0.0] * 4,
         "chunk_id": str(i + 1), "chunk_number": i + 1, "total_chunks": len(textes),
         "date_ajout": "2026-01-05T10:00:00.%06d" % (i + 1), "date_maj": ""}
        for i, t in enumerate(textes)
    ]


def stock_type():
    """Une page avec liens, une page sans lien, un en-tête rangé sous l'adresse de la page avec liens, un pied."""
    return (
        morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
        + morceaux(URL_SANS_LIEN, "Presentation-societe", TEXTE_SANS_LIEN, 200)
        + morceaux(URL_LIENS, "header", "Accueil [Produits](/produits) Contact", 300)
        + morceaux(URL_ACCUEIL, "footer", "Mentions légales Plan du site", 400)
    )


def lancer(nettoyage, collection, appliquer, emb=None, verrou=None, pause=0.25, sauvegarde=None):
    pauses = []

    async def dormir(secondes):
        pauses.append(secondes)

    with tempfile.TemporaryDirectory() as dossier:  # --appliquer copie toujours les morceaux d'origine avant d'écrire
        if appliquer and sauvegarde is None:
            sauvegarde = nettoyage.Sauvegarde(dossier, DOMAINE)
        rapport, code = asyncio.run(nettoyage.nettoyer(
            DOMAINE, appliquer, nettoyage.StockSiteweb(collection), emb or FauxEmbedding(), collection.garde, verrou,
            pause, dormir=dormir, sauvegarde=sauvegarde,
        ))
    return rapport, code, pauses


def restaurer(nettoyage, collection, fichier, appliquer, verrou=None):
    async def dormir(secondes):
        pass

    sauvees = nettoyage.lire_sauvegarde(fichier, DOMAINE)
    return asyncio.run(nettoyage.restaurer(
        DOMAINE, appliquer, nettoyage.StockSiteweb(collection), sauvees, fichier, collection.garde, verrou, 0.25,
        dormir=dormir,
    ))


def nettoyer_avec_sauvegarde(nettoyage, collection, dossier):
    """--appliquer sur la collection ; rend la sauvegarde faite avant la première écriture."""
    sauvegarde = nettoyage.Sauvegarde(str(dossier), DOMAINE, "20261210-101500")
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True, sauvegarde=sauvegarde)
    assert code == 0, rapport
    return sauvegarde


def contenu(lignes):
    """Contenu des morceaux, ids exceptés (une restauration rend de nouveaux ids)."""
    return sorted(json.dumps({k: v for k, v in ligne.items() if k != "id"}, sort_keys=True, ensure_ascii=False)
                  for ligne in lignes)


def page_dans(collection, url, page_type):
    return sorted((ligne for ligne in collection.lignes.values()
                   if ligne["url"] == url and ligne["page_type"] == page_type), key=lambda ligne: ligne["chunk_number"])


# Condition 3 de la revue : _INSERT_FIELDS est importé de MilvusWebsiteCrud, pas recopié.
def test_insert_fields_vient_de_milvus_website_crud(nettoyage):
    crud = sys.modules["common_utils.database.MilvusWebsiteCrud"]
    assert nettoyage._INSERT_FIELDS is crud._INSERT_FIELDS
    assert set(nettoyage.CHAMPS_LUS) == (crud._INSERT_FIELDS - {"embedding"}) | {"id"}


@pytest.mark.parametrize("taille, recouvrement", [(8, 3), (5, 0), (4, 1), (40, 10)])
@pytest.mark.parametrize("texte", [TEXTE_LIENS, TEXTE_SANS_LIEN, "Trois mots seulement", "court"])
def test_recoller_redonne_le_texte(nettoyage, texte, taille, recouvrement):
    assert nettoyage.recoller(decouper(texte, taille, recouvrement)) == texte


def test_simulation_n_ecrit_rien(nettoyage):
    lignes = stock_type()
    collection = FausseCollection(lignes)
    rapport, code, _ = lancer(nettoyage, collection, appliquer=False)
    assert code == 0, rapport
    assert collection.ecritures == []
    assert collection.lignes == {ligne["id"]: ligne for ligne in lignes}
    assert "simulation, rien n'est écrit" in rapport
    assert "Morceaux lus : %d, dont 2 d'en-tête ou de pied de page" % len(lignes) in rapport
    assert "Pages lues (url + page_type) : 2" in rapport
    assert "sans lien (non touchées) : 1" in rapport
    assert "avec liens : 1 ; à réécrire : 1" in rapport
    assert "Coordonnées perdues (pages à réécrire) : 0 e-mail, 0 téléphone" in rapport
    assert "Motifs restants, pages à réécrire : ](http 0, ](/ 0, ](# 0, ](javascript: 0 (total 0)" in rapport
    nb = len(morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100))
    assert ("Sauvegarde vérifiée en lecture : %d morceaux, vecteurs de dimension 4 ; --appliquer les copiera avant "
            "d'écrire" % nb) in rapport


def test_appliquer_reecrit_la_page_avec_liens(nettoyage):
    lignes = stock_type()
    anciens = {ligne["id"] for ligne in lignes if ligne["page_type"] == "fiche_produit"}
    collection = FausseCollection(lignes, garde=FausseGarde())
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 0, rapport

    page = page_dans(collection, URL_LIENS, "fiche_produit")
    assert page and not {ligne["id"] for ligne in page} & anciens
    assert [ligne["chunk_number"] for ligne in page] == list(range(1, len(page) + 1))
    assert all(ligne["total_chunks"] == len(page) for ligne in page)
    texte = nettoyage.recoller([ligne["text"] for ligne in page])
    assert not any(motif in texte for motif in MOTIFS)
    assert "contact@exemple.fr" in texte and "01 23 45 67 89" in texte and "Silo de stockage" in texte
    for ligne in page:
        assert {k: ligne[k] for k in CHAMPS_PAGE} == CHAMPS_PAGE
        assert ligne["date_ajout"] == DATE_AJOUT_LA_PLUS_ANCIENNE
        datetime.fromisoformat(ligne["date_maj"])
        assert set(ligne) <= nettoyage._INSERT_FIELDS | {"id"}  # « _diag » d'embed_data_clean filtré
    # En-tête rangé sous la même adresse, page sans lien, pied de page : inchangés.
    for ligne in lignes:
        if ligne["page_type"] != "fiche_produit":
            assert collection.lignes[ligne["id"]] == ligne
    assert collection.garde.entrees == 1
    assert ("delete", sorted(anciens)) in collection.ecritures
    assert "avec liens : 1 ; réécrites : 1" in rapport
    assert "Coordonnées perdues (pages réécrites) : 0 e-mail, 0 téléphone" in rapport
    assert "date_ajout d'origine gardée : 1/1 pages réécrites" in rapport
    assert "URL distinctes du domaine : 3 -> 3" in rapport
    assert "Motifs restants, pages réécrites : ](http 0, ](/ 0, ](# 0, ](javascript: 0 (total 0)" in rapport


@pytest.mark.parametrize("raison", ["morceaux_manquants", "morceaux_en_double"])
def test_page_trouee_ou_en_double_sautee(nettoyage, raison):
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    if raison == "morceaux_manquants":
        lignes = [ligne for ligne in lignes if ligne["chunk_number"] != 2]
    else:
        lignes = lignes + [dict(lignes[1], id=199)]
    rapport, code, _ = lancer(nettoyage, FausseCollection(lignes), appliquer=False)
    assert "sautées : 1 (100,0 %%) : %s 1" % raison in rapport
    assert "  %s | fiche_produit | %d morceaux | %s" % (raison, len(lignes), URL_LIENS) in rapport
    assert "Plus de 5 % des pages lues sont sautées : --appliquer n'écrira rien." in rapport


def test_redecoupage_different_sautee(nettoyage):
    # Morceaux de 6 mots en base ; le service redécoupe par 8 : la page n'est pas redonnée à l'octet.
    collection = FausseCollection(morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100, taille=6))
    rapport, _, _ = lancer(nettoyage, collection, appliquer=False)
    assert ": redecoupage_different 1" in rapport


def test_appliquer_refuse_au_dela_de_5_pour_cent(nettoyage):
    trouee = [ligne for ligne in morceaux(URL_SANS_LIEN, "article", TEXTE_LIENS, 200) if ligne["chunk_number"] != 2]
    collection = FausseCollection(morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100) + trouee,
                                  garde=FausseGarde())
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 3
    assert collection.ecritures == []
    assert "Arrêt : plus de 5 % des pages lues sont sautées ; rien n'a été écrit." in rapport


def test_appliquer_ecrit_a_5_pour_cent_tout_juste(nettoyage, monkeypatch):
    monkeypatch.setattr(nettoyage, "LOT_LECTURE", 7)  # lecture du domaine en plusieurs lots
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    lignes += [ligne for ligne in morceaux(URL_ACCUEIL, "home", TEXTE_LIENS, 200) if ligne["chunk_number"] != 2]
    for n in range(18):
        lignes += morceaux("https://www.exemple.fr/page-%d" % n, "article", TEXTE_SANS_LIEN, 1000 + 100 * n)
    collection = FausseCollection(lignes, garde=FausseGarde())
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 0, rapport
    assert "Pages lues (url + page_type) : 20" in rapport
    assert "sautées : 1 (5,0 %)" in rapport
    # La page trouée est sautée avant d'être recollée : ses liens ne sont pas comptés.
    assert "avec liens : 1 ; réécrites : 1" in rapport


def test_page_bougee_avant_ecriture(nettoyage):
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    collection = FausseCollection(lignes, garde=FausseGarde())

    def la_chaine_reecrit_la_page(col):
        for ligne in lignes:
            del col.lignes[ligne["id"]]
        col.lignes[5000] = dict(lignes[0], id=5000, text="version de la chaîne", total_chunks=1)

    collection.avant_requete_url.append(la_chaine_reecrit_la_page)
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 0, rapport
    assert collection.ecritures == []
    assert set(collection.lignes) == {5000}
    assert ": page_bougee 1" in rapport


def test_page_bougee_pendant_l_ecriture_la_chaine_gagne(nettoyage):
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    collection = FausseCollection(lignes, garde=FausseGarde())

    def la_chaine_ajoute_un_morceau(col):
        col.lignes[6000] = dict(lignes[0], id=6000, text="version de la chaîne")

    collection.avant_insertion.append(la_chaine_ajoute_un_morceau)
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 0, rapport
    assert set(collection.lignes) == {6000}
    assert ": page_bougee 1" in rapport


@pytest.mark.parametrize("emb, raison", [
    (FauxEmbedding(sans_vecteur={2}), "vectorisation_incomplete"),
    (FauxEmbedding(refus=True), "vectorisation_refusee"),
])
def test_vecteurs_en_defaut_rien_n_est_ecrit(nettoyage, emb, raison):
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    collection = FausseCollection(lignes, garde=FausseGarde())
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True, emb=emb)
    assert code == 0, rapport
    assert collection.ecritures == []
    assert set(collection.lignes) == {ligne["id"] for ligne in lignes}
    assert ": %s 1" % raison in rapport


def test_erreur_de_suppression_remet_la_page_et_arrete(nettoyage):
    lignes = (morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
              + morceaux(URL_SANS_LIEN, "article", TEXTE_LIENS, 200))
    collection = FausseCollection(lignes, garde=FausseGarde(), echecs_suppression=1)
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True)
    assert code == 1
    assert collection.lignes == {ligne["id"]: ligne for ligne in lignes}  # 1re page remise, 2e jamais touchée
    assert "Arrêt sur erreur : %s (fiche_produit) : RuntimeError('Milvus indisponible')" % URL_LIENS in rapport
    assert "  nouveaux ids encore présents : aucun" in rapport
    assert "  en erreur : 1" in rapport
    assert "  non traitées (arrêt) : 1" in rapport


def test_verrou_deja_pris_arret_sans_lecture(nettoyage):
    redis = FauxRedis()
    autre = nettoyage.VerrouDomaine(redis, DOMAINE, 60)
    assert autre.prendre()
    collection = FausseCollection(stock_type(), garde=FausseGarde())
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True, verrou=nettoyage.VerrouDomaine(redis, DOMAINE, 60))
    assert code == 2
    assert collection.lectures == 0 and collection.ecritures == []
    assert redis.cles[autre.cle] == autre.jeton
    assert "déjà en cours de nettoyage" in rapport


def test_verrou_prolonge_puis_rendu_et_pause_entre_les_pages(nettoyage):
    redis = FauxRedis()
    lignes = (morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
              + morceaux(URL_SANS_LIEN, "article", TEXTE_LIENS, 200))
    collection = FausseCollection(lignes, garde=FausseGarde())
    verrou = nettoyage.VerrouDomaine(redis, DOMAINE, 60)
    rapport, code, pauses = lancer(nettoyage, collection, appliquer=True, verrou=verrou, pause=0.25)
    assert code == 0, rapport
    assert collection.garde.entrees == 2
    assert redis.prolongations == 2
    assert verrou.cle not in redis.cles
    assert pauses == [0.25]


def test_expressions_milvus(nettoyage):
    assert nettoyage.expr_domaine(DOMAINE) == 'domaine == "exemple.fr"'
    assert nettoyage.expr_url('https://www.exemple.fr/a"b\\c') == 'url == "https://www.exemple.fr/a\\"b\\\\c"'
    assert nettoyage.expr_ids([3, 1]) == "id in [3, 1]"


def test_coordonnees_perdues(nettoyage):
    avant = "Écrire à [Contact](mailto:contact@exemple.fr) ou au [standard](tel:+33123456789)."
    assert nettoyage.coordonnees_perdues(avant, nettoyage.retirer_liens_web(avant)) == (set(), set())
    assert nettoyage.coordonnees_perdues(avant, "Écrire à Contact ou au standard.") == (
        {"contact@exemple.fr"}, {"123456789"})


def test_arguments(nettoyage):
    args = nettoyage._lire_arguments(["--domaine", DOMAINE])
    assert (args.domaine, args.appliquer, args.pause, args.verrou_ttl) == (DOMAINE, False, 1.0, 1800)
    assert (args.sauvegardes, args.restaurer) == ("/sauvegardes", None)
    args = nettoyage._lire_arguments(["--domaine=exemple.fr", "--appliquer", "--pause=0.5"])
    assert (args.appliquer, args.pause) == (True, 0.5)
    args = nettoyage._lire_arguments(["--domaine", DOMAINE, "--restaurer", "/sauvegardes/exemple.fr_1.jsonl"])
    assert (args.restaurer, args.appliquer) == ("/sauvegardes/exemple.fr_1.jsonl", False)


# --- Étape 4 : une page qui perdrait une adresse n'est pas réécrite ----------------------------------------------

def test_page_qui_perdrait_une_adresse_est_sautee(nettoyage):
    texte = ("Pour un devis, [écrivez-nous](/contact?destinataire=devis@exemple.fr) en précisant le volume de "
             "stockage souhaité.")
    lignes = morceaux(URL_LIENS, "fiche_produit", texte, 100)
    rapport, code, _ = lancer(nettoyage, FausseCollection(lignes), appliquer=False)
    assert code == 0, rapport
    assert "sautées : 1 (100,0 %) : coordonnees_perdues 1" in rapport
    assert "  coordonnees_perdues | fiche_produit | %d morceaux | %s" % (len(lignes), URL_LIENS) in rapport


def test_nom_de_fichier_d_image_n_est_pas_une_adresse(nettoyage):
    avant = "![Logo](/media/logo@2x.png) ![Silo](/media/silo@3x.JPG?v=2) [Plan](/plan@2x.webp)"
    assert nettoyage.coordonnees_perdues(avant, nettoyage.retirer_liens_web(avant)) == (set(), set())


# --- Étape 5 : sauvegarde avant la première écriture -------------------------------------------------------------

def test_appliquer_copie_les_morceaux_d_origine_avant_d_ecrire(nettoyage, tmp_path):
    lignes = stock_type()
    page = sorted((ligne for ligne in lignes if ligne["page_type"] == "fiche_produit"), key=lambda ligne: ligne["id"])
    collection = FausseCollection(lignes, garde=FausseGarde())
    sauvegarde = nettoyage.Sauvegarde(str(tmp_path), DOMAINE, "20261210-101500")
    copie_faite = []
    collection.avant_insertion.append(lambda col: copie_faite.append(Path(sauvegarde.chemin).is_file()))
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True, sauvegarde=sauvegarde)
    assert code == 0, rapport
    assert copie_faite == [True]  # la copie existe avant la première insertion
    assert sauvegarde.chemin == str(tmp_path / "exemple.fr_20261210-101500.jsonl")
    copie = [json.loads(texte) for texte in Path(sauvegarde.chemin).read_text(encoding="utf-8").splitlines()]
    assert copie == page  # morceaux entiers, vecteur compris, tels qu'ils étaient
    assert ("Sauvegarde avant écriture (pour --restaurer) : %s ; morceaux : %d ; pages : 1"
            % (sauvegarde.chemin, len(page))) in rapport


def test_vecteurs_rendus_par_pymilvus_copies_et_relus_sans_perte(nettoyage, tmp_path):
    vecteur = [0.10000000149011612, -1.2345677614212036]  # valeurs float32 exactes

    class Tableau:  # comme un tableau numpy : tolist()
        def tolist(self):
            return list(vecteur)

    class Repetes:  # comme la liste protobuf d'un vecteur : itérable, sans être une list
        def __iter__(self):
            return iter(vecteur)

    with pytest.raises(TypeError):
        json.dumps(object(), default=nettoyage._valeur_json)
    lignes = [
        json.dumps(dict(morceaux("https://www.exemple.fr/page-%d" % i, "article", "Une page courte", 100 + i)[0],
                        embedding=valeur), ensure_ascii=False, default=nettoyage._valeur_json)
        for i, valeur in enumerate((Tableau(), Repetes()))
    ]
    fichier = tmp_path / "copie.jsonl"
    fichier.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    relues = nettoyage.lire_sauvegarde(str(fichier), DOMAINE)
    assert [list(ligne["embedding"]) for ligne in relues] == [vecteur, vecteur]


@pytest.mark.parametrize("appliquer", [False, True])
@pytest.mark.parametrize("defaut", ["morceau_disparu", "vecteur_absent"])
def test_relecture_des_morceaux_d_origine_en_defaut(nettoyage, tmp_path, monkeypatch, appliquer, defaut):
    lignes = stock_type()
    if defaut == "vecteur_absent":
        del lignes[0]["embedding"]  # 1er morceau de la page avec liens
    collection = FausseCollection(lignes, garde=FausseGarde())
    if defaut == "morceau_disparu":
        lire = nettoyage.StockSiteweb.lire_complets
        monkeypatch.setattr(nettoyage.StockSiteweb, "lire_complets",
                            lambda self, ids: (lot[1:] for lot in lire(self, ids)))
    rapport, code, _ = lancer(nettoyage, collection, appliquer, sauvegarde=nettoyage.Sauvegarde(str(tmp_path), DOMAINE))
    assert code == 2, rapport
    assert collection.ecritures == [] and list(tmp_path.iterdir()) == []  # ni écriture, ni copie incomplète
    assert ("Arrêt sur erreur : sauvegarde impossible" if appliquer
            else "Arrêt sur erreur : relecture des morceaux d'origine impossible") in rapport


@pytest.mark.parametrize("defaut", ["dossier_absent", "copie_deja_la"])
def test_copie_impossible_rien_n_est_ecrit(nettoyage, tmp_path, defaut):
    lignes = stock_type()
    collection = FausseCollection(lignes, garde=FausseGarde())
    dossier = tmp_path / "absent" if defaut == "dossier_absent" else tmp_path
    sauvegarde = nettoyage.Sauvegarde(str(dossier), DOMAINE, "20261210-101500")
    if defaut == "copie_deja_la":
        Path(sauvegarde.chemin).write_text("copie précédente\n", encoding="utf-8")
    rapport, code, _ = lancer(nettoyage, collection, appliquer=True, sauvegarde=sauvegarde)
    assert code == 2, rapport
    assert collection.ecritures == [] and collection.lignes == {ligne["id"]: ligne for ligne in lignes}
    assert "Arrêt sur erreur : sauvegarde impossible (" in rapport and ") : rien n'est écrit" in rapport
    assert "  non traitées (arrêt) : 1" in rapport
    if defaut == "copie_deja_la":
        assert Path(sauvegarde.chemin).read_text(encoding="utf-8") == "copie précédente\n"  # jamais écrasée


def test_appliquer_sans_dossier_de_sauvegarde_arret_avant_tout_branchement(nettoyage, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nettoyage, "_connecter_redis", lambda: pytest.fail("branchement tenté"))
    absent = tmp_path / "absent"
    assert nettoyage.main(["--domaine", DOMAINE, "--appliquer", "--sauvegardes", str(absent)]) == 2
    assert "Arrêt : dossier de sauvegarde %s absent ou en lecture seule" % absent in capsys.readouterr().out


class ErreurSansArgs(Exception):
    """Comme MilvusException : args vides, motif dans str() ; son repr serait « ErreurSansArgs() »."""

    def __init__(self, message):
        super().__init__()
        self.message = message

    def __str__(self):
        return "<ErreurSansArgs: (code=2, message=%s)>" % self.message


def test_arret_donne_le_motif_d_une_erreur_milvus(nettoyage, monkeypatch, capsys):
    assert nettoyage._motif(RuntimeError("Milvus indisponible")) == "RuntimeError('Milvus indisponible')"
    assert nettoyage._motif(TimeoutError()) == "TimeoutError()"

    def brancher(*args, **kwargs):
        raise ErreurSansArgs("Fail connecting to server")

    monkeypatch.setattr(nettoyage, "_connecter_redis", lambda: None)
    monkeypatch.setattr(nettoyage, "_brancher", brancher)
    assert nettoyage.main(["--domaine", DOMAINE]) == 2
    assert "Arrêt : <ErreurSansArgs: (code=2, message=Fail connecting to server)>" in capsys.readouterr().out


# --- Retour arrière (--restaurer) --------------------------------------------------------------------------------

def test_restaurer_remet_les_pages_comme_avant(nettoyage, tmp_path):
    lignes = stock_type()
    collection = FausseCollection(lignes, garde=FausseGarde())
    sauvegarde = nettoyer_avec_sauvegarde(nettoyage, collection, tmp_path)
    nettoyee = page_dans(collection, URL_LIENS, "fiche_produit")
    assert contenu(collection.lignes.values()) != contenu(lignes)
    rapport, code = restaurer(nettoyage, collection, sauvegarde.chemin, appliquer=True)
    assert code == 0, rapport
    assert contenu(collection.lignes.values()) == contenu(lignes)  # textes, champs, dates, vecteurs : comme avant
    assert not {ligne["id"] for ligne in nettoyee} & set(collection.lignes)
    assert collection.garde.entrees == 2  # la page nettoyée, puis la page restaurée
    assert "  restaurées : 1" in rapport
    assert "Morceaux de ces pages : %d actuels -> %d sauvegardés" % (len(nettoyee), sauvegarde.nb_morceaux) in rapport


def test_restaurer_en_simulation_n_ecrit_rien(nettoyage, tmp_path):
    collection = FausseCollection(stock_type(), garde=FausseGarde())
    sauvegarde = nettoyer_avec_sauvegarde(nettoyage, collection, tmp_path)
    lignes, ecritures = dict(collection.lignes), list(collection.ecritures)
    rapport, code = restaurer(nettoyage, collection, sauvegarde.chemin, appliquer=False)
    assert code == 0, rapport
    assert collection.lignes == lignes and collection.ecritures == ecritures
    assert "simulation, rien n'est écrit" in rapport and "  à restaurer : 1" in rapport


def test_restaurer_erreur_de_suppression_laisse_la_page_nettoyee(nettoyage, tmp_path):
    collection = FausseCollection(stock_type(), garde=FausseGarde())
    sauvegarde = nettoyer_avec_sauvegarde(nettoyage, collection, tmp_path)
    nettoyee = {i: dict(ligne) for i, ligne in collection.lignes.items()}
    collection.echecs_suppression = 1
    rapport, code = restaurer(nettoyage, collection, sauvegarde.chemin, appliquer=True)
    assert code == 1
    assert collection.lignes == nettoyee  # morceaux remis retirés : la page reste nettoyée
    assert "Arrêt sur erreur : %s (fiche_produit) : RuntimeError('Milvus indisponible')" % URL_LIENS in rapport
    assert "  nouveaux ids encore présents : aucun" in rapport


def test_restaurer_page_bougee_la_chaine_gagne(nettoyage, tmp_path):
    collection = FausseCollection(stock_type(), garde=FausseGarde())
    sauvegarde = nettoyer_avec_sauvegarde(nettoyage, collection, tmp_path)
    chaine = dict(page_dans(collection, URL_LIENS, "fiche_produit")[0], id=7000, text="version de la chaîne")
    collection.avant_insertion.append(lambda col: col.lignes.__setitem__(7000, chaine))
    rapport, code = restaurer(nettoyage, collection, sauvegarde.chemin, appliquer=True)
    assert code == 0, rapport
    assert [ligne["id"] for ligne in page_dans(collection, URL_LIENS, "fiche_produit")] == [7000]
    assert ": page_bougee 1" in rapport


def test_restaurer_verrou_deja_pris(nettoyage, tmp_path):
    collection = FausseCollection(stock_type(), garde=FausseGarde())
    sauvegarde = nettoyer_avec_sauvegarde(nettoyage, collection, tmp_path)
    redis = FauxRedis()
    assert nettoyage.VerrouDomaine(redis, DOMAINE, 60).prendre()
    ecritures = list(collection.ecritures)
    rapport, code = restaurer(nettoyage, collection, sauvegarde.chemin, appliquer=True,
                              verrou=nettoyage.VerrouDomaine(redis, DOMAINE, 60))
    assert code == 2 and collection.ecritures == ecritures
    assert "déjà en cours de nettoyage" in rapport


@pytest.mark.parametrize("defaut, message", [
    ("autre_domaine", "domaine 'autre.fr'"),
    ("vecteur_absent", "champs absents"),
    ("vecteur_illisible", "vecteur illisible"),
    ("dimensions_differentes", "dimensions différentes"),
    ("ids_en_double", "ids en double"),
    ("page_incomplete", "page incomplète"),
    ("en_tete", "en-tête"),
    ("vide", "aucun morceau"),
    ("json_invalide", "Expecting"),
])
def test_lire_sauvegarde_refuse_un_fichier_douteux(nettoyage, tmp_path, defaut, message):
    lignes = morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)
    if defaut == "autre_domaine":
        lignes[0]["domaine"] = "autre.fr"
    elif defaut == "vecteur_absent":
        del lignes[0]["embedding"]
    elif defaut == "vecteur_illisible":
        lignes[0]["embedding"] = "0.0,0.0"
    elif defaut == "dimensions_differentes":
        lignes[0]["embedding"] = [0.0] * 3
    elif defaut == "ids_en_double":
        lignes.append(dict(lignes[0]))
    elif defaut == "page_incomplete":
        del lignes[1]
    elif defaut == "en_tete":
        lignes += morceaux(URL_LIENS, "header", "Accueil Produits Contact", 300)
    elif defaut == "vide":
        lignes = []
    fichier = tmp_path / "copie.jsonl"
    fichier.write_text("{pas du json\n" if defaut == "json_invalide" else
                       "".join(json.dumps(ligne, ensure_ascii=False) + "\n" for ligne in lignes), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        nettoyage.lire_sauvegarde(str(fichier), DOMAINE)


def test_restaurer_sauvegarde_inutilisable_arret_avant_tout_branchement(nettoyage, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nettoyage, "_connecter_redis", lambda: pytest.fail("branchement tenté"))
    fichier = tmp_path / "copie.jsonl"
    ligne = dict(morceaux(URL_LIENS, "fiche_produit", TEXTE_LIENS, 100)[0], domaine="autre.fr")
    fichier.write_text(json.dumps(ligne, ensure_ascii=False) + "\n", encoding="utf-8")
    assert nettoyage.main(["--domaine", DOMAINE, "--restaurer", str(fichier), "--appliquer"]) == 2
    assert "Arrêt : sauvegarde %s inutilisable" % fichier in capsys.readouterr().out
