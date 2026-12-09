"""Tests de retirer_liens_web() (app/core/liens_web.py) : sortie exacte attendue pour chaque forme de lien.

Le module est chargé par son chemin, comme dans test_consumer_tunables.py.
"""
import importlib.util
from pathlib import Path

import pytest

LIENS_WEB_PATH = Path(__file__).resolve().parents[1] / "app" / "core" / "liens_web.py"


def _charger():
    spec = importlib.util.spec_from_file_location("liens_web_under_test", LIENS_WEB_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retirer_liens_web = _charger().retirer_liens_web


@pytest.mark.parametrize(
    "texte, attendu",
    [
        # Liens web : le texte seul.
        ("Nos [silos](/produits/silos) et [trémies](https://www.exemple.fr/tremies).", "Nos silos et trémies."),
        ("[Haut de page](#haut)", "Haut de page"),
        ('[Fiche technique](https://www.exemple.fr/doc.pdf "Télécharger")', "Fiche technique"),
        ("[Plan d'accès](<https://www.exemple.fr/plan d'accès>)", "Plan d'accès"),
        # Cible avec parenthèses : rien ne doit rester derrière le texte (pas de « ;) »).
        ("Voir [x](javascript:void(0);) ici", "Voir x ici"),
        ("Voir [x](javascript:void(0)) ici", "Voir x ici"),
        ("[Notice](https://www.exemple.fr/notice_(v2).pdf) jointe", "Notice jointe"),
        # Cible avec espaces (liens internes Umbraco).
        ("Voir nos [silos](/{localLink :umb ://document/abc123}) en acier", "Voir nos silos en acier"),
        # Contacts : texte + adresse en clair si le texte ne la contient pas.
        ("[Écrivez-nous](mailto:contact@exemple.fr)", "Écrivez-nous (contact@exemple.fr)"),
        ("[Devis](mailto:devis@exemple.fr?subject=Demande%20de%20devis)", "Devis (devis@exemple.fr)"),
        ("[CONTACT@exemple.fr](mailto:contact@exemple.fr)", "CONTACT@exemple.fr"),
        ("[](mailto:info@exemple.fr)", "info@exemple.fr"),
        ("[Appelez-nous](tel:+33123456789)", "Appelez-nous (+33123456789)"),
        ("[01 23 45 67 89](tel:+33123456789)", "01 23 45 67 89"),
        ("[dataprotection[@]exemple.fr](mailto:dataprotection@exemple.fr)",
         "dataprotection[@]exemple.fr (dataprotection@exemple.fr)"),
        # Images : le texte alternatif ; image dans un lien : deux passes.
        ("![Silo de stockage](/media/silo.jpg)", "Silo de stockage"),
        ("Avant ![](/media/x.png) après", "Avant  après"),
        ("[![Logo Exemple](/media/logo.png)](/)", "Logo Exemple"),
        # Lien automatique : l'adresse en clair, sans chevrons.
        ("Site : <https://www.exemple.fr/catalogue>", "Site : https://www.exemple.fr/catalogue"),
        # Pas de lien : texte inchangé.
        ("Silo [option] (acier galvanisé) 3 m³", "Silo [option] (acier galvanisé) 3 m³"),
        ("", ""),
    ],
)
def test_sortie_exacte(texte, attendu):
    assert retirer_liens_web(texte) == attendu


def test_aucun_motif_de_lien_ne_reste():
    texte = (
        "## Convoyeurs\n[Convoyeur 102 mm](/produits/convoyeur-102) [Auge](https://www.exemple.fr/auge) "
        "[Retour](#top) [Ouvrir](javascript:void(0);) ![Trémie](/media/tremie.jpg) "
        "[![Logo](/media/logo.png)](/) [silos](/{localLink :umb ://document/abc123})"
    )
    sortie = retirer_liens_web(texte)
    for motif in ("](http", "](/", "](#", "](javascript:"):
        assert motif not in sortie
    assert sortie == "## Convoyeurs\nConvoyeur 102 mm Auge Retour Ouvrir Trémie Logo silos"


def test_deuxieme_passe_sans_effet():
    texte = (
        "[Devis](mailto:devis@exemple.fr) [01 23 45 67 89](tel:+33123456789) "
        "[![Logo](/media/logo.png)](/) <https://www.exemple.fr> [x](javascript:void(0);)"
    )
    une_passe = retirer_liens_web(texte)
    assert retirer_liens_web(une_passe) == une_passe


@pytest.mark.parametrize(
    "texte",
    [
        "[" * 20000 + "texte",
        "[a](" + "b" * 3000,
        "[" + "a" * 6000 + "](/trop-long)",
        "[x]" * 30000,
    ],
)
def test_textes_pathologiques_inchanges(texte):
    # Crochets sans fin, cible non fermée ou texte au-delà des bornes : le texte reste tel quel.
    assert retirer_liens_web(texte) == texte
