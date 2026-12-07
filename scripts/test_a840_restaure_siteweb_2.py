"""Tests for a840_restaure_siteweb_2.py -- restauration fidele de siteweb_2 (A840).

Run: python scripts/test_a840_restaure_siteweb_2.py
No framework, matching the convention of the sibling graphify test scripts.
Ni pymilvus ni Milvus : connecteur et collection simules, injectes a main().
"""

import ast
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

_OUT_IMPORT = io.StringIO()
_ERR_IMPORT = io.StringIO()
with contextlib.redirect_stdout(_OUT_IMPORT), contextlib.redirect_stderr(_ERR_IMPORT):
    import a840_restaure_siteweb_2 as mod  # noqa: E402

PASSED = 0
FAILED = 0
TAB = chr(9)
LF = chr(10)
CR = chr(13)
BS = chr(92)


def check(name, actual, expected):
    global PASSED, FAILED
    if actual == expected:
        PASSED += 1
        print(f"  ok   {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}{LF}         attendu: {expected!r}{LF}         obtenu : {actual!r}")


# --- Fixtures : sauvegarde a la forme de T05 (index A840, section Artefacts) ----

ENTETE = TAB.join(["id_domaine", "url", "id", "sha256", "ligne_b64"])
ENTETE_JOURNAL = TAB.join(["id", "url", "issue", "nouvel_id", "message"])
CHAMPS_F19 = (
    "url", "embedding", "page_type", "domaine", "categorie", "id_categorie", "fournisseur",
    "id_fournisseur", "etat", "affichage", "text", "source", "fichier_source", "chunk_id",
    "chunk_number", "total_chunks", "date_ajout", "date_maj",
)
EXPR = 'domaine in ["exemple.fr", "www.exemple.fr"]'
SORTIE_CHAMPS = ["id", "url", "chunk_number", "date_ajout"]
TEXTE_UNICODE = "El" + chr(0xE9) + "vateur " + chr(0x2014) + " " + chr(0xE7) + "a / 3 m"
SCHEMA = (Path(__file__).resolve().parent.parent / "libs" / "common-utils" / "src"
          / "common_utils" / "database" / "MilvusWebsiteCrud.py")
RACINE = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


def ligne_milvus(id_origine, url, chunk_number, date_ajout, domaine="exemple.fr", date_maj=None,
                 texte="texte"):
    """Une ligne relue par T05 : id d'origine + les 18 champs inserables."""
    return {
        "id": id_origine, "url": url, "embedding": [0.5, -1.25, 3], "page_type": "page",
        "domaine": domaine, "categorie": "Levage", "id_categorie": "12", "fournisseur": "ACME",
        "id_fournisseur": "34", "etat": "1", "affichage": "1", "text": texte, "source": "crawler",
        "fichier_source": "f.json", "chunk_id": f"{id_origine}-c", "chunk_number": chunk_number,
        "total_chunks": 2, "date_ajout": date_ajout, "date_maj": date_maj,
    }


def json_t05(ligne):
    """Octets JSON de T05 : cles triees, sans echappement unicode ni de /, compact."""
    return json.dumps(ligne, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def ligne_tsv(id_domaine, ligne, sha=None, id_col=None):
    """Une ligne de sauvegarde : id_domaine, url, id, sha256, ligne_b64."""
    octets = json_t05(ligne)
    sha = hashlib.sha256(octets).hexdigest() if sha is None else sha
    id_col = ligne["id"] if id_col is None else id_col
    b64 = base64.b64encode(octets).decode("ascii")
    return TAB.join([str(id_domaine), ligne["url"], str(id_col), sha, b64])


def nouveau_dossier():
    return tempfile.mkdtemp(dir=RACINE.name)


def ecrire_octets(texte):
    """Ecrit la sauvegarde en binaire (aucune traduction de fin de ligne) ; rend son chemin."""
    chemin = os.path.join(nouveau_dossier(), "a840_sauvegarde_20261205120000.tsv")
    with open(chemin, "wb") as f:
        f.write(texte.encode("utf-8"))
    return chemin


def sauvegarde(lignes, entete=ENTETE):
    return ecrire_octets(entete + LF + "".join(l + LF for l in lignes))


def attendu_insere(ligne):
    return {k: ligne[k] for k in CHAMPS_F19}


def champs_du_schema():
    """Noms des FieldSchema du schema reel, sans 'id' : oracle independant du module teste."""
    if not SCHEMA.is_file():
        return None
    noms = set()
    for noeud in ast.walk(ast.parse(SCHEMA.read_text(encoding="utf-8"))):
        if (isinstance(noeud, ast.Call) and isinstance(noeud.func, ast.Name)
                and noeud.func.id == "FieldSchema"):
            for kw in noeud.keywords:
                if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                    noms.add(kw.value.value)
    return noms - {"id"}


def exception_de(chemin):
    """Nom de l'exception de lire_sauvegarde ('ValueError' pour toute sous-classe)."""
    try:
        mod.lire_sauvegarde(chemin)
    except ValueError:
        return "ValueError"
    except Exception as e:  # noqa: BLE001
        return type(e).__name__
    return "aucune"


def issue_seule(ligne, id_col=None):
    lues = mod.lire_sauvegarde(sauvegarde([ligne_tsv(3465, ligne, id_col=id_col)]))
    return lues[0].get("issue") if len(lues) == 1 else ("lignes", len(lues))


def refuse(argv):
    """True si lire_options rend au moins une erreur."""
    return len(mod.lire_options(argv).get("erreurs", [])) > 0


# --- Doubles : collection pymilvus et connecteur ---------------------------------

class FauxIterateur:
    def __init__(self, coll, vues):
        self.coll = coll
        self.restant = list(vues)

    def next(self):
        page = self.restant[:FauxCollection.PAGE]
        self.restant = self.restant[FauxCollection.PAGE:]
        return page

    def close(self):
        self.coll.journal.append("close")


class FauxCollection:
    PAGE = 2  # pages de 2 : la boucle next() doit depasser la 1re page

    def __init__(self, existantes=(), perdre=False, echec_insert_a=None, echec_iterateur=False):
        self.lignes = [dict(l) for l in existantes]
        self.perdre = perdre
        self.echec_insert_a = echec_insert_a
        self.echec_iterateur = echec_iterateur
        self.journal = []
        self.iterateurs = []
        self.inserts = []
        self.prochain_id = 9001

    def query_iterator(self, *, batch_size, expr, output_fields, **autres):
        self.journal.append("query_iterator")
        self.iterateurs.append({"batch_size": batch_size, "expr": expr, "output_fields": output_fields})
        if self.echec_iterateur:
            raise RuntimeError("iterateur en echec")
        return FauxIterateur(self, [{k: l[k] for k in SORTIE_CHAMPS} for l in self.lignes])

    def insert(self, data, **autres):
        self.journal.append("insert")
        self.inserts.append([dict(d) for d in data])
        if self.echec_insert_a == len(self.inserts):
            raise RuntimeError("boom" + LF + "ligne2" + TAB + "fin")
        if not self.perdre:
            for d in data:
                self.lignes.append(dict(d, id=self.prochain_id))
                self.prochain_id += 1

    def flush(self, **autres):
        self.journal.append("flush")


class FauxConnecteur:
    def __init__(self, collection, echec=False):
        self.collection = collection
        self.echec = echec
        self.appels = []

    def __call__(self, collection):
        self.appels.append(collection)
        if self.echec:
            raise RuntimeError("connexion refusee")
        return self.collection


def lancer(argv, connecteur):
    """main() sur argv, stdout et stderr captures ; rend (rc, lignes de stdout)."""
    sortie = io.StringIO()
    with contextlib.redirect_stdout(sortie), contextlib.redirect_stderr(io.StringIO()):
        rc = mod.main(argv, connecteur=connecteur)
    return rc, sortie.getvalue().splitlines()


def journal_de(dossier):
    """(chemin, octets) du seul a840_restaure_*.tsv du dossier ; (None, b'') sinon."""
    noms = sorted(n for n in os.listdir(dossier) if n.startswith("a840_restaure_"))
    if len(noms) != 1:
        return None, b""
    chemin = os.path.join(dossier, noms[0])
    with open(chemin, "rb") as f:
        return chemin, f.read()


def colonnes(octets):
    """Lignes du journal apres l'en-tete, 4 premieres colonnes (message libre)."""
    return [tuple(l.split(TAB)[:4]) for l in octets.decode("utf-8").split(LF)[1:] if l != ""]


def resume(dossier, mode, lignes, valides, restaurees, deja, erreurs):
    chemin, _ = journal_de(dossier)
    return (f"RESUME mode={mode} lignes={lignes} valides={valides} restaurees={restaurees} "
            f"deja_presentes={deja} erreurs={erreurs} journal={chemin}")


def run_cas(args, lignes=None, collection=None, connecteur_echec=False, chemin=None):
    """main() avec une sauvegarde et un dossier de sorties neufs."""
    s = nouveau_dossier()
    coll = FauxCollection() if collection is None else collection
    cx = FauxConnecteur(coll, echec=connecteur_echec)
    if chemin is None:
        chemin = sauvegarde(STANDARD if lignes is None else lignes)
    rc, out = lancer(["--sauvegarde=" + chemin, "--sorties=" + s] + args, cx)
    return SimpleNamespace(rc=rc, out=out, cx=cx, coll=coll, s=s, octets=journal_de(s)[1])


DA101 = "2026-11-01T08:00:00.000001"
DA102 = "2026-11-01T08:00:00.000002"
DM102 = "2026-11-02T09:30:00.5"
DA103 = "2026-11-03T10:00:00"
U_A = "https://exemple.fr/a"
U_B = "https://www.exemple.fr/b/"
L101 = ligne_milvus(101, U_A, 0, DA101)
L102 = ligne_milvus(102, U_A, 1, DA102, date_maj=DM102)
L103 = ligne_milvus(103, U_B, 0, DA103, domaine="www.exemple.fr", texte=TEXTE_UNICODE)
L104 = ligne_milvus(104, "https://exemple.fr/c", 0, "2026-11-04T10:00:00")
L105 = ligne_milvus(105, "https://exemple.fr/d", 0, "2026-11-05T10:00:00")
del L105["embedding"]
STANDARD = [
    ligne_tsv(3465, L101),
    ligne_tsv(3465, L102),
    ligne_tsv(3465, L103),
    ligne_tsv(3465, L104, sha="0" * 64),  # empreinte fausse
    ligne_tsv(3465, L105),                 # sans embedding
]
GROS = [ligne_tsv(3465, ligne_milvus(1000 + i, f"https://exemple.fr/p{i}", 0, "2026-11-06T10:00:00"))
        for i in range(205)]

# --- Import : rien execute, bibliotheque standard seule --------------------------

check("import : rien sur stdout", _OUT_IMPORT.getvalue(), "")
check("import : rien sur stderr", _ERR_IMPORT.getvalue(), "")
check("import : ni pymilvus ni common_utils charges",
      sorted(m for m in ("pymilvus", "common_utils") if m in sys.modules), [])
check("import : main appelable", callable(getattr(mod, "main", None)), True)

# --- CHAMPS_INSERABLES --------------------------------------------------------------

check("CHAMPS_INSERABLES : les 18 champs dans l'ordre de F19", mod.CHAMPS_INSERABLES, CHAMPS_F19)
check("CHAMPS_INSERABLES = FieldSchema du schema reel sans id",
      set(mod.CHAMPS_INSERABLES), champs_du_schema())

# --- lire_options -----------------------------------------------------------------

SORTIES_OPT = nouveau_dossier()
BASE = ["--sauvegarde=s.tsv", "--sorties=" + SORTIES_OPT]
check("options : defauts", mod.lire_options(BASE), {
    "sauvegarde": "s.tsv", "sorties": SORTIES_OPT, "ids": None, "apply": False,
    "attendu": None, "max_lignes": 500, "collection": "siteweb_2", "erreurs": []})
check("options : coupure au premier =",
      mod.lire_options(["--sauvegarde=a=b.tsv", "--sorties=" + SORTIES_OPT]).get("sauvegarde"), "a=b.tsv")
O_COMPLET = mod.lire_options(BASE + ["--ids=101,103", "--apply", "--attendu=2", "--max-lignes=5000",
                                     "--collection=siteweb_test"])
check("options : jeu complet",
      {k: O_COMPLET.get(k) for k in ("ids", "apply", "attendu", "max_lignes", "collection", "erreurs")},
      {"ids": [101, 103], "apply": True, "attendu": 2, "max_lignes": 5000,
       "collection": "siteweb_test", "erreurs": []})
check("options : option inconnue refusee", refuse(BASE + ["--foo=1"]), True)
check("options : argument positionnel refuse", refuse(BASE + ["x"]), True)
check("options : doublon refuse", refuse(BASE + ["--ids=1", "--ids=2"]), True)
check("options : --attendu sans --apply refuse", refuse(BASE + ["--attendu=2"]), True)
check("options : --apply sans --attendu refuse", refuse(BASE + ["--apply"]), True)
check("options : --attendu non entier refuse", refuse(BASE + ["--apply", "--attendu=x"]), True)
check("options : --max-lignes=0 refuse", refuse(BASE + ["--max-lignes=0"]), True)
check("options : --max-lignes=5001 refuse", refuse(BASE + ["--max-lignes=5001"]), True)
check("options : --ids=0 refuse", refuse(BASE + ["--ids=0"]), True)
check("options : --ids non entier refuse", refuse(BASE + ["--ids=a"]), True)
check("options : --sauvegarde absente refusee", refuse(["--sorties=" + SORTIES_OPT]), True)
check("options : --sorties absente refusee", refuse(["--sauvegarde=s.tsv"]), True)
check("options : --sorties inexistant refuse",
      refuse(["--sauvegarde=s.tsv", "--sorties=" + os.path.join(SORTIES_OPT, "absent")]), True)

# --- lire_sauvegarde ----------------------------------------------------------------

LUES = mod.lire_sauvegarde(sauvegarde(STANDARD))
check("sauvegarde : 5 lignes lues", len(LUES), 5)
LUES = list(LUES) + [{}] * max(0, 5 - len(LUES))
check("sauvegarde : colonnes de la 1re ligne",
      tuple(LUES[0].get(k) for k in ("id_domaine", "url", "id", "sha256", "issue")),
      ("3465", U_A, 101, hashlib.sha256(json_t05(L101)).hexdigest(), None))
check("sauvegarde : octets = JSON d'origine", LUES[0].get("octets"), json_t05(L101))
check("sauvegarde : ligne decodee = ligne d'origine", LUES[1].get("ligne"), L102)
check("sauvegarde : texte unicode intact", (LUES[2].get("ligne") or {}).get("text"), TEXTE_UNICODE)
check("sauvegarde : empreinte fausse -> empreinte_ko", LUES[3].get("issue"), "empreinte_ko")
check("sauvegarde : sans embedding -> ligne_incomplete", LUES[4].get("issue"), "ligne_incomplete")
check("sauvegarde : embedding chaine -> ligne_incomplete",
      issue_seule(dict(ligne_milvus(106, "https://exemple.fr/e", 0, DA101), embedding="0.5,1.25")),
      "ligne_incomplete")
check("sauvegarde : embedding avec un non-nombre -> ligne_incomplete",
      issue_seule(dict(ligne_milvus(107, "https://exemple.fr/f", 0, DA101), embedding=[0.5, "x"])),
      "ligne_incomplete")
L_SANS_DM = ligne_milvus(108, "https://exemple.fr/g", 0, DA101)
del L_SANS_DM["date_maj"]
check("sauvegarde : cle date_maj absente -> ligne_incomplete", issue_seule(L_SANS_DM), "ligne_incomplete")
L_SANS_ID = ligne_milvus(109, "https://exemple.fr/h", 0, DA101)
del L_SANS_ID["id"]
check("sauvegarde : id absent du JSON -> ligne_incomplete",
      issue_seule(L_SANS_ID, id_col=109), "ligne_incomplete")
check("sauvegarde : en-tete avec colonne en trop -> ValueError",
      exception_de(sauvegarde(STANDARD[:1], entete=ENTETE + TAB + "x")), "ValueError")
check("sauvegarde : en-tete precede d'un BOM -> ValueError",
      exception_de(sauvegarde(STANDARD[:1], entete=chr(0xFEFF) + ENTETE)), "ValueError")
check("sauvegarde : ligne CRLF -> ValueError",
      exception_de(ecrire_octets(ENTETE + LF + STANDARD[0] + CR + LF)), "ValueError")
check("sauvegarde : id en double -> ValueError",
      exception_de(sauvegarde([STANDARD[0], STANDARD[0]])), "ValueError")
B64_101 = base64.b64encode(json_t05(L101)).decode("ascii")
check("sauvegarde : base64 invalide -> empreinte_ko", mod.lire_sauvegarde(
      sauvegarde([TAB.join(["3465", U_A, "101", "0" * 64, "@@@@"])]))[0].get("issue"), "empreinte_ko")
check("sauvegarde : id non entier -> ValueError",
      exception_de(sauvegarde([TAB.join(["3465", U_A, "abc", "0" * 64, B64_101])])), "ValueError")
check("sauvegarde : ligne a 4 colonnes -> ValueError",
      exception_de(sauvegarde([TAB.join(["3465", U_A, "101", "0" * 64])])), "ValueError")

# --- ligne_a_inserer, cle_presence --------------------------------------------------

INS = mod.ligne_a_inserer(L102)
check("ligne_a_inserer : 18 champs d'origine", INS, attendu_insere(L102))
check("ligne_a_inserer : aucune cle id", "id" in INS, False)
INS2 = mod.ligne_a_inserer(dict(L101, chunk_number="7", total_chunks="2"))
check("ligne_a_inserer : chunk_number et total_chunks en int",
      (INS2.get("chunk_number"), INS2.get("total_chunks")), (7, 2))
check("ligne_a_inserer : date_ajout et date_maj tels quels",
      (INS2.get("date_ajout"), INS2.get("date_maj")), (DA101, None))
check("ligne_a_inserer : cle hors schema ecartee",
      sorted(mod.ligne_a_inserer(dict(L101, champ_inconnu="x"))), sorted(CHAMPS_F19))
check("cle_presence : (url, chunk_number, date_ajout)", mod.cle_presence(L102), (U_A, 1, DA102))

# --- deja_presentes -----------------------------------------------------------------

COLL = FauxCollection(existantes=[dict(L101, id=700, url="https://exemple.fr/autre"),
                                  dict(L104, id=701), dict(L102, id=777)])
TROUVE = mod.deja_presentes(COLL, ["exemple.fr", "www.exemple.fr"], {(U_A, 0, DA101), (U_A, 1, DA102)})
check("deja_presentes : cle presente en page 2 -> son id", TROUVE, {(U_A, 1, DA102): 777})
check("deja_presentes : arguments de query_iterator", COLL.iterateurs,
      [{"batch_size": 1000, "expr": EXPR, "output_fields": SORTIE_CHAMPS}])
check("deja_presentes : iterateur ferme", COLL.journal, ["query_iterator", "close"])


def refus_domaine(domaine):
    coll = FauxCollection()
    try:
        mod.deja_presentes(coll, [domaine], {(U_A, 0, DA101)})
    except ValueError:
        return ("ValueError", coll.journal)
    return ("aucune", coll.journal)


check("deja_presentes : domaine avec guillemet refuse avant lecture",
      refus_domaine('ex"emple.fr'), ("ValueError", []))
check("deja_presentes : domaine avec antislash refuse avant lecture",
      refus_domaine("ex" + BS + "emple.fr"), ("ValueError", []))

# --- restaurer (dry-run) ------------------------------------------------------------

check("restaurer dry-run : une entree par ligne",
      [(e.get("id"), e.get("issue"), e.get("nouvel_id")) for e in mod.restaurer(LUES, None, False)],
      [(101, "a_restaurer", None), (102, "a_restaurer", None), (103, "a_restaurer", None),
       (104, "empreinte_ko", None), (105, "ligne_incomplete", None)])

# --- main : dry-run -----------------------------------------------------------------

R = run_cas([])
CHEMIN_J, _ = journal_de(R.s)
check("dry-run : rc 0", R.rc, 0)
check("dry-run : aucun appel au connecteur", R.cx.appels, [])
check("dry-run : nom du journal",
      bool(CHEMIN_J) and re.fullmatch("a840_restaure_[0-9]{14}[.]tsv", os.path.basename(CHEMIN_J)) is not None,
      True)
check("dry-run : en-tete du journal", R.octets.decode("utf-8").split(LF)[0], ENTETE_JOURNAL)
check("dry-run : journal en LF, fini par LF",
      (CR.encode("ascii") in R.octets, R.octets.endswith(LF.encode("ascii"))), (False, True))
check("dry-run : lignes du journal", colonnes(R.octets), [
    ("101", U_A, "a_restaurer", ""), ("102", U_A, "a_restaurer", ""), ("103", U_B, "a_restaurer", ""),
    ("104", "https://exemple.fr/c", "empreinte_ko", ""), ("105", "https://exemple.fr/d", "ligne_incomplete", "")])
check("dry-run : RESUME", R.out[-1:], [resume(R.s, "dry-run", 5, 3, 0, 0, 2)])
check("dry-run : --max-lignes ne borne que l'apply", run_cas(["--max-lignes=1"]).rc, 0)

# --- main : refus avant toute ecriture ----------------------------------------------

R = run_cas(["--apply"])
check("apply sans --attendu : rc 1, ni connexion ni sortie", (R.rc, R.cx.appels, R.out), (1, [], []))
R = run_cas(["--apply", "--attendu=4"])
check("--attendu faux : rc 2, rien insere, aucun journal",
      (R.rc, R.cx.appels, R.coll.inserts, journal_de(R.s)[0], R.out), (2, [], [], None, []))
check("--attendu faux et --max-lignes depasse : rc 2 (attendu juge d'abord)",
      run_cas(["--apply", "--attendu=4", "--max-lignes=1"]).rc, 2)
R = run_cas(["--apply", "--attendu=3", "--max-lignes=2"])
check("--max-lignes depasse : rc 1, rien insere", (R.rc, R.cx.appels, R.coll.inserts), (1, [], []))
R = run_cas([], chemin=sauvegarde(STANDARD[:1], entete=ENTETE + TAB + "x"))
check("en-tete inexact : rc 3, pas de RESUME", (R.rc, R.out), (3, []))
R = run_cas([], chemin=ecrire_octets(ENTETE + LF + STANDARD[0] + CR + LF))
check("ligne CRLF : rc 3, pas de RESUME", (R.rc, R.out), (3, []))
R = run_cas([], chemin=os.path.join(nouveau_dossier(), "absente.tsv"))
check("sauvegarde absente : rc 3", (R.rc, R.out), (3, []))
R = run_cas(["--apply", "--attendu=3"], connecteur_echec=True)
check("connexion en echec : rc 3, rien insere", (R.rc, R.coll.inserts, R.out), (3, [], []))
R = run_cas(["--apply", "--attendu=3"], collection=FauxCollection(echec_iterateur=True))
check("lecture de presence en echec : rc 3, rien insere, lignes valides en erreur et RESUME",
      (R.rc, R.coll.inserts, R.out[-1:]), (3, [], [resume(R.s, "apply", 5, 3, 0, 0, 5)]))
L_GUILLEMET = ligne_milvus(201, "https://exemple.fr/q", 0, DA101, domaine='ex"emple.fr')
R = run_cas(["--apply", "--attendu=1"], lignes=[ligne_tsv(3465, L_GUILLEMET)])
check("domaine avec guillemet : rc 3, aucune lecture ni insertion",
      (R.rc, R.coll.journal, R.coll.inserts), (3, [], []))

# --- main : apply nominal -----------------------------------------------------------

R = run_cas(["--apply", "--attendu=3"])
check("apply : rc 0", R.rc, 0)
check("apply : connecteur appele une fois sur siteweb_2", R.cx.appels, ["siteweb_2"])
check("apply : un lot de 3", [len(l) for l in R.coll.inserts], [3])
check("apply : dicts inseres = 18 champs d'origine", R.coll.inserts[:1],
      [[attendu_insere(L101), attendu_insere(L102), attendu_insere(L103)]])
check("apply : date_ajout et date_maj d'origine",
      [(d.get("date_ajout"), d.get("date_maj")) for lot in R.coll.inserts for d in lot],
      [(DA101, None), (DA102, DM102), (DA103, None)])
check("apply : aucune cle id inseree", any("id" in d for lot in R.coll.inserts for d in lot), False)
check("apply : presence, insert, flush, relecture", R.coll.journal,
      ["query_iterator", "close", "insert", "flush", "query_iterator", "close"])
check("apply : expr des deux lectures", [i["expr"] for i in R.coll.iterateurs], [EXPR, EXPR])
check("apply : journal", colonnes(R.octets), [
    ("101", U_A, "restauree", "9001"), ("102", U_A, "restauree", "9002"), ("103", U_B, "restauree", "9003"),
    ("104", "https://exemple.fr/c", "empreinte_ko", ""), ("105", "https://exemple.fr/d", "ligne_incomplete", "")])
check("apply : RESUME", R.out[-1:], [resume(R.s, "apply", 5, 3, 3, 0, 2)])

# --- main : cle deja presente, relecture sans la cle --------------------------------

R = run_cas(["--apply", "--attendu=3"], collection=FauxCollection(existantes=[dict(L102, id=777)]))
check("deja presente : rc 0", R.rc, 0)
check("deja presente : seules 101 et 103 inserees",
      [(d.get("url"), d.get("chunk_number")) for lot in R.coll.inserts for d in lot], [(U_A, 0), (U_B, 0)])
check("deja presente : journal", colonnes(R.octets)[:3],
      [("101", U_A, "restauree", "9001"), ("102", U_A, "deja_presente", ""), ("103", U_B, "restauree", "9002")])
check("deja presente : RESUME", R.out[-1:], [resume(R.s, "apply", 5, 3, 2, 1, 2)])
R = run_cas(["--apply", "--attendu=3"], collection=FauxCollection(perdre=True))
check("relecture sans la cle : rc 3", R.rc, 3)
check("relecture sans la cle : erreur", [c[2] for c in colonnes(R.octets)],
      ["erreur", "erreur", "erreur", "empreinte_ko", "ligne_incomplete"])
check("relecture sans la cle : RESUME", R.out[-1:], [resume(R.s, "apply", 5, 3, 0, 0, 5)])

# --- main : lots de 100 au plus ------------------------------------------------------

R = run_cas(["--apply", "--attendu=205"], lignes=GROS)
check("205 lignes : lots de 100, 100, 5", [len(l) for l in R.coll.inserts], [100, 100, 5])
check("205 lignes : rc 0 et RESUME", (R.rc, R.out[-1:]), (0, [resume(R.s, "apply", 205, 205, 205, 0, 0)]))
R = run_cas(["--apply", "--attendu=205"], lignes=GROS, collection=FauxCollection(echec_insert_a=2))
check("lot 2 en echec : lot 3 non tente", len(R.coll.inserts), 2)
check("lot 2 en echec : rc 3 et RESUME",
      (R.rc, R.out[-1:]), (3, [resume(R.s, "apply", 205, 205, 100, 0, 105)]))
check("lot 2 en echec : restauree puis erreur", [c[2] for c in colonnes(R.octets)],
      ["restauree"] * 100 + ["erreur"] * 105)
check("lot 2 en echec : 206 lignes de 5 champs (message assaini)",
      [len(l.split(TAB)) for l in R.octets.decode("utf-8").split(LF) if l != ""], [5] * 206)

# --- main : --ids et --collection ----------------------------------------------------

R = run_cas(["--ids=101,103", "--apply", "--attendu=2", "--collection=siteweb_test"])
check("--ids : connecteur sur --collection", R.cx.appels, ["siteweb_test"])
check("--ids : seules 101 et 103 au journal", [c[0] + ":" + c[2] for c in colonnes(R.octets)],
      ["101:restauree", "103:restauree"])
check("--ids : rc 0 et RESUME", (R.rc, R.out[-1:]), (0, [resume(R.s, "apply", 2, 2, 2, 0, 0)]))

RACINE.cleanup()
print(f"{LF}  {PASSED} passes, {FAILED} echecs")
sys.exit(0 if FAILED == 0 and PASSED > 0 else 1)
