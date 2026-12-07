"""A840 -- restauration fidele de lignes de siteweb_2 supprimees par le ponctuel BO
pct_a840_purge_jumelles.php (--apply), depuis sa sauvegarde TSV.

Run : python scripts/a840_restaure_siteweb_2.py --sauvegarde=<tsv> --sorties=<dossier>
          [--ids=<id,...>] [--apply --attendu=<N>] [--max-lignes=<n>] [--collection=<nom>]

Dry-run par defaut : aucune connexion Milvus, journal des lignes a restaurer.
--apply : insertion pymilvus directe qui conserve date_ajout et date_maj d'origine (la
route REST POST /siteweb_2 est un bouchon et insert_website() reecrit les dates) ; une
ligne dont la cle (url, chunk_number, date_ajout) est deja presente n'est jamais
reinseree ; lots de 100 au plus, flush, puis relecture de chaque cle.
Codes de sortie : 0 fini ; 1 options ; 2 --attendu different du compte de lignes valides ;
3 sauvegarde illisible, journal non creable, connexion, insertion ou relecture en echec.
Bibliotheque standard seule au niveau module : pymilvus et common_utils sont importes dans
connecter() seulement (le test tourne sans eux, collection simulee injectee).
"""
import base64
import binascii
import hashlib
import json
import os
import re
import sys
from datetime import datetime

EN_TETE_SAUVEGARDE = "id_domaine\turl\tid\tsha256\tligne_b64"
EN_TETE_JOURNAL = "id\turl\tissue\tnouvel_id\tmessage"
COLONNES_JOURNAL = ("id", "url", "issue", "nouvel_id", "message")
# Les 18 champs insérables de siteweb_2 (id est auto_id), ordre du schéma
# MilvusWebsiteCrud._get_or_create_collection.
CHAMPS_INSERABLES = (
    "url",
    "embedding",
    "page_type",
    "domaine",
    "categorie",
    "id_categorie",
    "fournisseur",
    "id_fournisseur",
    "etat",
    "affichage",
    "text",
    "source",
    "fichier_source",
    "chunk_id",
    "chunk_number",
    "total_chunks",
    "date_ajout",
    "date_maj",
)
CHAMPS_ENTIERS = ("chunk_number", "total_chunks")
CHAMPS_RELECTURE = ("id", "url", "chunk_number", "date_ajout")
OPTIONS_VALEUR = ("sauvegarde", "sorties", "ids", "attendu", "max-lignes", "collection")
OPTIONS_DRAPEAU = ("apply",)
MAX_LIGNES_DEFAUT = 500
MAX_LIGNES_PLAFOND = 5000
TAILLE_LOT = 100
TAILLE_PAGE_LECTURE = 1000
COLLECTION_DEFAUT = "siteweb_2"
ALIAS_CONNEXION = "a840_restaure"
ISSUES_ERREUR = ("empreinte_ko", "ligne_incomplete", "erreur")
MESSAGES_ISSUE = {
    "empreinte_ko": "sha256 different de la sauvegarde, ou ligne_b64 non base64",
    "ligne_incomplete": "JSON illisible, champ insérable ou id absent, id different, "
    "embedding non liste de nombres, ou chunk_number/total_chunks non entier",
}
ENTIER = re.compile(r"[0-9]+")
NOM_COLLECTION = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ASSAINIR = re.compile(r"[\t\r\n]+")


def _entier(valeur):
    """Entier décimal sans signe ni espace, sinon None."""
    if not isinstance(valeur, str) or ENTIER.fullmatch(valeur) is None:
        return None
    return int(valeur)


def _texte_exception(exc):
    return type(exc).__name__ + ": " + str(exc)


def lire_options(argv: list) -> dict:
    """Options --nom=valeur (coupure au premier '=') ; erreurs listées, jamais levées."""
    opts = {
        "sauvegarde": None,
        "sorties": None,
        "ids": None,
        "apply": False,
        "attendu": None,
        "max_lignes": MAX_LIGNES_DEFAUT,
        "collection": COLLECTION_DEFAUT,
        "erreurs": [],
    }
    erreurs = opts["erreurs"]
    vues = set()
    for arg in argv:
        if not arg.startswith("--"):
            erreurs.append("argument inattendu : " + arg)
            continue
        nom, egal, valeur = arg[2:].partition("=")
        if nom not in OPTIONS_VALEUR and nom not in OPTIONS_DRAPEAU:
            erreurs.append("option inconnue : --" + nom)
            continue
        if nom in vues:
            erreurs.append("option en double : --" + nom)
            continue
        vues.add(nom)
        if nom in OPTIONS_DRAPEAU:
            if egal:
                erreurs.append("--" + nom + " ne prend pas de valeur")
            else:
                opts["apply"] = True
            continue
        if not egal:
            erreurs.append("--" + nom + " attend une valeur (--" + nom + "=...)")
            continue
        if nom == "sauvegarde":
            if valeur == "":
                erreurs.append("--sauvegarde vide")
            else:
                opts["sauvegarde"] = valeur
        elif nom == "sorties":
            if not os.path.isdir(valeur):
                erreurs.append("--sorties n'est pas un dossier existant : " + valeur)
            else:
                opts["sorties"] = valeur
        elif nom == "ids":
            ids = [_entier(partie) for partie in valeur.split(",")]
            if any(i is None or i <= 0 for i in ids):
                erreurs.append("--ids : entiers > 0 separes par des virgules")
            else:
                opts["ids"] = ids
        elif nom == "attendu":
            n = _entier(valeur)
            if n is None:
                erreurs.append("--attendu : entier >= 0 attendu")
            else:
                opts["attendu"] = n
        elif nom == "max-lignes":
            n = _entier(valeur)
            if n is None or n < 1 or n > MAX_LIGNES_PLAFOND:
                erreurs.append("--max-lignes hors 1.." + str(MAX_LIGNES_PLAFOND))
            else:
                opts["max_lignes"] = n
        elif nom == "collection":
            if NOM_COLLECTION.fullmatch(valeur) is None:
                erreurs.append("--collection invalide : " + valeur)
            else:
                opts["collection"] = valeur
    if "sauvegarde" not in vues:
        erreurs.append("--sauvegarde exigee")
    if "sorties" not in vues:
        erreurs.append("--sorties exigee")
    if "attendu" in vues and not opts["apply"]:
        erreurs.append("--attendu sans --apply")
    if opts["apply"] and "attendu" not in vues:
        erreurs.append("--apply sans --attendu")
    return opts


def _est_nombre(valeur):
    return isinstance(valeur, (int, float)) and not isinstance(valeur, bool)


def _est_entier(valeur):
    if isinstance(valeur, bool):
        return False
    return isinstance(valeur, int) or _entier(valeur) is not None


def _ligne_complete(ligne, id_origine):
    """Vrai si le JSON décodé porte les 18 champs insérables + id (= id du TSV)."""
    if not isinstance(ligne, dict):
        return False
    if any(champ not in ligne for champ in CHAMPS_INSERABLES + ("id",)):
        return False
    if str(ligne["id"]) != str(id_origine):
        return False
    embedding = ligne["embedding"]
    if not isinstance(embedding, list) or not embedding:
        return False
    if not all(_est_nombre(x) for x in embedding):
        return False
    return all(_est_entier(ligne[champ]) for champ in CHAMPS_ENTIERS)


def lire_sauvegarde(chemin: str) -> list:
    """Lignes de la sauvegarde ; structure fausse (en-tête, CR, colonnes, id) => ValueError."""
    with open(chemin, "rb") as fh:
        brut = fh.read()
    texte = brut.decode("utf-8")
    lignes_brutes = texte.split("\n")
    if lignes_brutes[-1] == "":
        lignes_brutes.pop()
    if not lignes_brutes or lignes_brutes[0] != EN_TETE_SAUVEGARDE:
        raise ValueError("en-tete inexact (attendu : id_domaine url id sha256 ligne_b64, TAB, LF)")
    resultat = []
    vus = set()
    for numero, brute in enumerate(lignes_brutes[1:], start=2):
        if "\r" in brute:
            raise ValueError("ligne %d : CR present (fin de ligne CRLF ?)" % numero)
        champs = brute.split("\t")
        if len(champs) != 5:
            raise ValueError("ligne %d : %d colonnes au lieu de 5" % (numero, len(champs)))
        id_domaine, url, id_brut, sha256, ligne_b64 = champs
        id_origine = _entier(id_brut)
        if id_origine is None or id_origine <= 0:
            raise ValueError("ligne %d : id invalide" % numero)
        if id_origine in vus:
            raise ValueError("ligne %d : id %d en double" % (numero, id_origine))
        vus.add(id_origine)
        entree = {
            "id_domaine": id_domaine,
            "url": url,
            "id": id_origine,
            "sha256": sha256,
            "octets": None,
            "issue": None,
            "ligne": None,
        }
        resultat.append(entree)
        try:
            octets = base64.b64decode(ligne_b64, validate=True)
        except (binascii.Error, ValueError):
            entree["issue"] = "empreinte_ko"
            continue
        entree["octets"] = octets
        if hashlib.sha256(octets).hexdigest() != sha256:
            entree["issue"] = "empreinte_ko"
            continue
        try:
            ligne = json.loads(octets.decode("utf-8"))
        except ValueError:
            ligne = None
        if isinstance(ligne, dict):
            entree["ligne"] = ligne
        if not _ligne_complete(ligne, id_origine):
            entree["issue"] = "ligne_incomplete"
    return resultat


def ligne_a_inserer(ligne: dict) -> dict:
    """Les 18 champs insérables, valeurs d'origine ; seuls chunk_number/total_chunks en int."""
    a_inserer = {champ: ligne[champ] for champ in CHAMPS_INSERABLES}
    for champ in CHAMPS_ENTIERS:
        a_inserer[champ] = int(a_inserer[champ])
    return a_inserer


def cle_presence(ligne: dict) -> tuple:
    return (ligne["url"], int(ligne["chunk_number"]), ligne["date_ajout"])


def _expr_domaines(domaines):
    for domaine in domaines:
        if not isinstance(domaine, str) or '"' in domaine or "\\" in domaine:
            raise ValueError("domaine refuse (guillemet ou antislash) : %r" % (domaine,))
    return "domaine in [" + ", ".join('"' + d + '"' for d in domaines) + "]"


def deja_presentes(collection, domaines: list, cles: set) -> dict:
    """{clé: id} des clés de `cles` présentes dans la collection pour ces domaines.

    Lecture par query_iterator (pymilvus >= 2.3), jamais query() paginé par position (F8).
    Une clé présente plusieurs fois rend le plus petit id.
    """
    expr = _expr_domaines(domaines)
    if not domaines:
        return {}
    trouvees = {}
    iterateur = collection.query_iterator(
        batch_size=TAILLE_PAGE_LECTURE, expr=expr, output_fields=list(CHAMPS_RELECTURE)
    )
    try:
        while True:
            page = iterateur.next()
            if not page:
                break
            for rangee in page:
                cle = cle_presence(rangee)
                if cle not in cles:
                    continue
                id_lu = int(rangee["id"])
                if cle not in trouvees or id_lu < trouvees[cle]:
                    trouvees[cle] = id_lu
    finally:
        iterateur.close()
    return trouvees


def _domaines(entrees):
    return sorted({entree["ligne"]["domaine"] for entree in entrees})


def _inserer(valides, collection):
    """Apply : {id d'origine: (issue, nouvel_id, message)} pour chaque ligne valide."""
    issues = {}
    cles = {cle_presence(entree["ligne"]) for entree in valides}
    try:
        avant = deja_presentes(collection, _domaines(valides), cles)
    except Exception as exc:
        for entree in valides:
            issues[entree["id"]] = ("erreur", None, "lecture prealable : " + _texte_exception(exc))
        return issues
    a_inserer = []
    for entree in valides:
        cle = cle_presence(entree["ligne"])
        if cle in avant:
            issues[entree["id"]] = ("deja_presente", None, "cle deja presente sous l'id %d" % avant[cle])
        else:
            a_inserer.append(entree)
    inserees = []
    echec = None
    for debut in range(0, len(a_inserer), TAILLE_LOT):
        lot = a_inserer[debut:debut + TAILLE_LOT]
        if echec is not None:
            for entree in lot:
                issues[entree["id"]] = ("erreur", None, "lot non tente apres un echec : " + echec)
            continue
        try:
            collection.insert([ligne_a_inserer(entree["ligne"]) for entree in lot])
        except Exception as exc:
            echec = _texte_exception(exc)
            for entree in lot:
                issues[entree["id"]] = ("erreur", None, "insertion : " + echec)
            continue
        inserees.extend(lot)
    if not inserees:
        return issues
    try:
        collection.flush()
        apres = deja_presentes(
            collection, _domaines(inserees), {cle_presence(entree["ligne"]) for entree in inserees}
        )
    except Exception as exc:
        for entree in inserees:
            issues[entree["id"]] = ("erreur", None, "flush ou relecture : " + _texte_exception(exc))
        return issues
    for entree in inserees:
        cle = cle_presence(entree["ligne"])
        if cle in apres:
            issues[entree["id"]] = ("restauree", apres[cle], "")
        else:
            issues[entree["id"]] = ("erreur", None, "cle absente a la relecture apres insertion")
    return issues


def restaurer(lignes: list, collection, apply: bool) -> list:
    """Une ligne de journal (dict aux clés COLONNES_JOURNAL) par ligne reçue, dans l'ordre reçu."""
    valides = [entree for entree in lignes if entree["issue"] is None]
    issues = _inserer(valides, collection) if apply and valides else {}
    journal = []
    for entree in lignes:
        if entree["issue"] is not None:
            issue, nouvel_id, message = entree["issue"], None, MESSAGES_ISSUE[entree["issue"]]
        elif not apply:
            issue, nouvel_id, message = "a_restaurer", None, ""
        else:
            issue, nouvel_id, message = issues[entree["id"]]
        journal.append(
            {"id": entree["id"], "url": entree["url"], "issue": issue, "nouvel_id": nouvel_id, "message": message}
        )
    return journal


def connecter(collection: str):
    """SEULE fonction qui importe pymilvus et common_utils (présents dans l'image du service)."""
    from pymilvus import Collection, connections
    from common_utils.database.config.settings import Configuration

    config = Configuration()
    connections.connect(
        alias=ALIAS_CONNEXION,
        host=config.ZILLIZ_URI,
        port=config.ZILLIZ_PORT,
        user=config.ZILLIZ_USER,
        password=config.ZILLIZ_PASSWORD,
        timeout=10,
    )
    return Collection(collection, using=ALIAS_CONNEXION)


def _assainir(valeur):
    if valeur is None:
        return ""
    return ASSAINIR.sub(" ", str(valeur))


def _ouvrir_journal(dossier):
    """Journal neuf (mode x) ; nom déjà pris dans la même seconde => suffixe _1.._9."""
    base = "a840_restaure_" + datetime.now().strftime("%Y%m%d%H%M%S")
    for k in range(10):
        nom = base + (".tsv" if k == 0 else "_%d.tsv" % k)
        chemin = os.path.join(dossier, nom)
        try:
            return chemin, open(chemin, "x", encoding="utf-8", newline="\n")
        except FileExistsError:
            continue
    raise FileExistsError("journal : 10 noms deja pris pour " + base)


def _erreur(message):
    print("ERREUR " + message, file=sys.stderr)


def main(argv: list, connecteur=connecter) -> int:
    opts = lire_options(argv)
    if opts["erreurs"]:
        _erreur("options : " + " ; ".join(opts["erreurs"]))
        return 1
    try:
        lignes = lire_sauvegarde(opts["sauvegarde"])
    except (OSError, ValueError) as exc:
        _erreur("sauvegarde : " + _texte_exception(exc))
        return 3
    if opts["ids"] is not None:
        voulus = set(opts["ids"])
        absents = sorted(voulus - {entree["id"] for entree in lignes})
        if absents:
            print(
                "AVERTISSEMENT --ids absents de la sauvegarde : " + ",".join(str(i) for i in absents),
                file=sys.stderr,
            )
        lignes = [entree for entree in lignes if entree["id"] in voulus]
    n_valides = sum(1 for entree in lignes if entree["issue"] is None)
    if opts["apply"]:
        if n_valides != opts["attendu"]:
            _erreur("--attendu=%d mais %d lignes valides retenues" % (opts["attendu"], n_valides))
            return 2
        if n_valides > opts["max_lignes"]:
            _erreur("%d lignes valides > --max-lignes=%d" % (n_valides, opts["max_lignes"]))
            return 1
    try:
        chemin_journal, fh = _ouvrir_journal(opts["sorties"])
    except OSError as exc:
        _erreur("journal : " + _texte_exception(exc))
        return 3
    with fh:
        fh.write(EN_TETE_JOURNAL + "\n")
        fh.flush()
        collection = None
        if opts["apply"]:
            try:
                collection = connecteur(opts["collection"])
            except Exception as exc:
                _erreur("connexion Milvus : " + _texte_exception(exc))
                return 3
        journal = restaurer(lignes, collection, opts["apply"])
        for rangee in journal:
            fh.write("\t".join(_assainir(rangee[colonne]) for colonne in COLONNES_JOURNAL) + "\n")
        fh.flush()
    comptes = {}
    for rangee in journal:
        comptes[rangee["issue"]] = comptes.get(rangee["issue"], 0) + 1
    print(
        "RESUME mode=%s lignes=%d valides=%d restaurees=%d deja_presentes=%d erreurs=%d journal=%s"
        % (
            "apply" if opts["apply"] else "dry-run",
            len(lignes),
            n_valides,
            comptes.get("restauree", 0),
            comptes.get("deja_presente", 0),
            sum(comptes.get(issue, 0) for issue in ISSUES_ERREUR),
            chemin_journal,
        )
    )
    if opts["apply"] and comptes.get("erreur", 0) > 0:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
