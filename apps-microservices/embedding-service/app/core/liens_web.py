"""Retrait des liens web du texte d'une page de site fournisseur, avant son indexation (collection siteweb).

Le texte des pages arrive en Markdown : chaque lien y garde son adresse (« [Silos](/produits/silos) »), soit 13,7 %
du texte indexé sur un banc de 42 pages réelles. Règles appliquées :
- lien web (http, https, chemin relatif, ancre, javascript:…) : son texte seul ;
- lien mailto:, tel:, callto:, sms: : son texte, suivi de l'adresse entre parenthèses si le texte ne la contient pas ;
- image : son texte alternatif ;
- lien automatique « <https://…> » : l'adresse en clair, sans les chevrons (c'est le texte affiché sur la page).
Une deuxième passe ne change rien.
"""
import re

_CONTACT = ("mailto:", "tel:", "callto:", "sms:")
# Texte du lien : crochets imbriqués sur un niveau (« [![logo](logo.png)](/) », « [contact[@]site.fr](mailto:…) »).
# Borné à 5 000 caractères : au-delà, le lien reste en place.
_TEXTE = r"((?:[^\[\]]|\[[^\[\]]*\]){0,5000})"
# Cible : adresse de contact (arrêt avant un titre « "…" »), ou cible web. Une cible web peut contenir des espaces
# (liens internes Umbraco « /{localLink:umb://document/…} ») et des parenthèses équilibrées sur un niveau
# (« javascript:void(0); ») ; elle s'arrête à la première « ) » libre et fait 2 000 caractères au plus.
_CIBLE = r"((?:mailto|tel|callto|sms):[^()<>\"\n]*?|(?:[^()<>]|\([^()]*\)){0,2000}?)"
_RE_LIEN = re.compile(r"(!?)\[" + _TEXTE + r"\]\(\s*<?" + _CIBLE + r">?(?:\s+\"[^\"]*\")?\s*\)", re.IGNORECASE)
_RE_LIEN_AUTO = re.compile(r"<((?:https?|ftp)://[^<>\s]+)>", re.IGNORECASE)


def _chiffres(texte):
    return "".join(c for c in texte if c.isdigit())


def _adresse_deja_dans_texte(adresse, texte, est_telephone):
    if est_telephone:  # « +33 1 23 45 67 89 » et « 01.23.45.67.89 » : mêmes 9 derniers chiffres
        chiffres = _chiffres(adresse)
        return bool(chiffres) and chiffres[-9:] in _chiffres(texte)
    return adresse.lower() in texte.lower()


def _remplacer(m):
    est_image, texte, cible = m.group(1), m.group(2), m.group(3).strip()
    if est_image:
        return texte
    bas = cible.lower()
    if bas.startswith(_CONTACT):
        adresse = cible.split(":", 1)[1].split("?", 1)[0].strip()
        if adresse and not _adresse_deja_dans_texte(adresse, texte, not bas.startswith("mailto:")):
            return "%s (%s)" % (texte.strip(), adresse) if texte.strip() else adresse
    return texte


def retirer_liens_web(texte: str) -> str:
    """Rend le texte sans les adresses de ses liens web ; les adresses e-mail et téléphone restent en clair."""
    avant = None
    while avant != texte:  # un lien autour d'une image demande deux passes
        avant = texte
        texte = _RE_LIEN.sub(_remplacer, texte)
    return _RE_LIEN_AUTO.sub(lambda m: m.group(1), texte)
