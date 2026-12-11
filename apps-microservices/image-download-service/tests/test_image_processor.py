"""Tests garde-fou sur ImageProcessor — couvrent les régressions R1, R2, R3
du fix de parité avec le PHP creer_image() (commit 582fdc6c).
"""

import io
import logging

from PIL import Image

from core.image_processor import ImageProcessor
from core.downloader import _build_filename


# Slug et product_id communs à tous les tests
_SLUG = "produit-test"
_PID = "1"
_STUB_URL = "https://stub.com/fake.jpg"


def test_png_transparent_flattened_on_white(transparent_png_bytes, tmp_path):
    """R1 — Un PNG avec pixel transparent doit ressortir opaque sur fond blanc.

    Garde-fou sur : app/core/image_processor.py:99-104
        if output_format == 'PNG':
            if image.mode != 'RGBA':
                image = image.convert('RGBA')
            canvas = Image.new('RGB', image.size, (255, 255, 255))
            canvas.paste(image, mask=image.split()[-1])
            image = canvas

    Parité PHP : case 3 de creer_image() (imagecreatetruecolor + imagefill(blanc)).
    """
    processor = ImageProcessor()
    filename = _build_filename(_SLUG, _PID, _STUB_URL, ".png")

    result = processor.process_image(
        content=transparent_png_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename,
    )

    assert result["main_path"].endswith(".png"), \
        f"extension attendue .png, obtenu : {result['main_path']}"

    with Image.open(result["main_path"]) as out:
        out.load()
        assert out.mode == "RGB", \
            f"attendu mode RGB (flatten fait), obtenu : {out.mode}"
        assert out.getpixel((0, 0)) == (255, 255, 255), \
            f"pixel transparent doit devenir blanc, obtenu : {out.getpixel((0, 0))}"


def test_pyvips_path_png_also_flattens(transparent_png_bytes, tmp_path, monkeypatch):
    """R1 via branche pyvips — le flatten sur blanc doit aussi fonctionner
    en shrink-on-load.

    Garde-fou sur : app/core/image_processor.py:187-189
        if output_format_suffix == '.png' and main_vips.hasalpha():
            main_vips = main_vips.flatten(background=[255, 255, 255])

    On force la branche pyvips en réduisant LARGE_IMAGE_THRESHOLD à 10 :
    une image 10×10 (100 pixels) déclenche alors le chemin pyvips.
    """
    from core import image_processor

    monkeypatch.setattr(image_processor, "LARGE_IMAGE_THRESHOLD", 10)

    processor = image_processor.ImageProcessor()
    filename = _build_filename(_SLUG, _PID, _STUB_URL, ".png")

    result = processor.process_image(
        content=transparent_png_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename,
    )

    assert result["main_path"].endswith(".png"), \
        f"extension attendue .png, obtenu : {result['main_path']}"

    with Image.open(result["main_path"]) as out:
        out.load()
        assert out.mode == "RGB", \
            f"pyvips flatten attendu (mode RGB), obtenu : {out.mode}"
        assert out.getpixel((0, 0)) == (255, 255, 255), (
            f"pixel transparent doit devenir blanc (branche pyvips), "
            f"obtenu : {out.getpixel((0, 0))}"
        )


def test_webp_transparent_converted_to_png_on_white(transparent_webp_bytes, tmp_path):
    """R2 — Un WebP avec alpha doit ressortir en PNG opaque sur fond blanc.

    Garde-fou sur : app/core/image_processor.py:86-93 (conversion WEBP→PNG)
                  + app/core/image_processor.py:99-104 (flatten blanc)

    Parité PHP : case 18 de creer_image() (WebP → PNG avec imagefill blanc).

    Note : le filename est pré-construit avec .png car WebP est converti en PNG par
    le processeur ; l'appelant (download_and_process) détecte .webp dans l'URL et
    construit le filename avec .webp, mais ici on teste l'ImageProcessor directement
    avec le bon format de sortie pour valider l'assertion d'extension.
    """
    processor = ImageProcessor()
    # WebP → converti en PNG par process_image, donc on pré-build avec .png
    filename = _build_filename(_SLUG, _PID, _STUB_URL, ".png")

    result = processor.process_image(
        content=transparent_webp_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename,
    )

    assert result["main_path"].endswith(".png"), \
        f"WebP doit être converti en PNG, obtenu : {result['main_path']}"

    with Image.open(result["main_path"]) as out:
        out.load()
        assert out.mode == "RGB", \
            f"attendu mode RGB (flatten fait), obtenu : {out.mode}"
        assert out.getpixel((0, 0)) == (255, 255, 255), \
            f"WebP transparent doit être composé sur fond blanc, obtenu : {out.getpixel((0, 0))}"


def test_gif_transparency_preserved(transparent_gif_bytes, tmp_path):
    """R3 — Un GIF avec transparence de palette doit la conserver après process.

    Garde-fou sur : app/core/image_processor.py:125-127
        save_kwargs["save_all"] = True
        if gif_transparency is not None:
            save_kwargs["transparency"] = gif_transparency

    Parité PHP : case 1 de creer_image() (imagecolortransparent + imagepalettecopy).

    Note : si cette assertion échoue malgré un code source correct (piège Pillow
    version-dépendant), le plan B est d'asserter `out.mode == "P"` et que
    `out.getpixel((0,0))` vaut l'index transparent du GIF.
    """
    processor = ImageProcessor()
    filename = _build_filename(_SLUG, _PID, _STUB_URL, ".gif")

    result = processor.process_image(
        content=transparent_gif_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename,
    )

    assert result["main_path"].endswith(".gif"), \
        f"extension attendue .gif, obtenu : {result['main_path']}"

    with Image.open(result["main_path"]) as out:
        out.load()
        assert "transparency" in out.info, \
            "la transparence GIF doit être préservée au save (info['transparency'])"


def test_webp_url_filename_extension_corrected_to_png(transparent_webp_bytes, tmp_path):
    """Bug R2b — URL WebP produit un filename .webp, mais le contenu est PNG.

    Scénario réel : download_and_process() détecte '.webp' dans l'URL et passe
    filename='produit-test-1-<hash>.webp' à process_image().
    Après conversion WEBP→PNG, _build_paths doit corriger l'extension en .png
    pour que le fichier sur disque porte l'extension cohérente avec son contenu.

    Garde-fou sur : app/core/image_processor.py – _build_paths()
        if filename:
            base, _ = os.path.splitext(filename)
            filename = base + extension   # enforce actual output extension
    """
    processor = ImageProcessor()
    # Simule le filename URL-dérivé avec extension .webp (le bug réel)
    filename_with_wrong_ext = _build_filename(_SLUG, _PID, _STUB_URL, ".webp")

    result = processor.process_image(
        content=transparent_webp_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename_with_wrong_ext,
    )

    assert result["main_path"].endswith(".png"), (
        f"WebP converti en PNG : le fichier doit porter l'extension .png, "
        f"obtenu : {result['main_path']}"
    )
    assert result["filename"].endswith(".png"), (
        f"filename retourné doit finir en .png (pas .webp), "
        f"obtenu : {result['filename']}"
    )

    # Vérifie que le fichier est bien lisible en tant que PNG
    with Image.open(result["main_path"]) as out:
        out.load()
        assert out.format == "PNG", f"contenu attendu PNG, détecté : {out.format}"


def test_jpeg_stays_rgb_no_regression(opaque_jpeg_bytes, tmp_path):
    """Non-régression JPEG — ne doit PAS être aplati sur blanc par erreur.

    Le code de flatten (ligne 99 de image_processor.py) est protégé par
    `if output_format == 'PNG':`. Ce test vérifie que cette condition
    filtre bien les JPEG (sinon un JPEG rouge sortirait blanc).
    """
    processor = ImageProcessor()
    filename = _build_filename(_SLUG, _PID, _STUB_URL, ".jpg")

    result = processor.process_image(
        content=opaque_jpeg_bytes,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(tmp_path),
        filename=filename,
    )

    assert result["main_path"].endswith(".jpg"), \
        f"extension attendue .jpg, obtenu : {result['main_path']}"

    with Image.open(result["main_path"]) as out:
        out.load()
        assert out.mode == "RGB", \
            f"JPEG attendu en RGB, obtenu : {out.mode}"

        # Vérifie que le pixel reste rouge (pas blanc suite à un flatten erroné).
        # JPEG est lossy — on tolère ±55 sur chaque canal.
        r, g, b = out.getpixel((0, 0))
        assert r >= 200 and g <= 55 and b <= 55, (
            f"JPEG rouge attendu, obtenu ({r},{g},{b}) — "
            f"le code aurait-il flatten le JPEG sur fond blanc par erreur ?"
        )


# --- A691 : orientation EXIF (photo de smartphone pivotée) et MPO rangé en JPEG (A852) ---
# Images fabriquées en mémoire : aucune photo réelle dans le dépôt (il est public).


def _mpo_smartphone(orientation):
    """MPO 4032x3024 fabriqué en mémoire, comme une photo de smartphone (deux images),
    avec la balise EXIF d'orientation donnée."""
    premiere = Image.new("RGB", (4032, 3024), (0, 0, 255))
    seconde = Image.new("RGB", (640, 480), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = orientation
    tampon = io.BytesIO()
    premiere.save(tampon, "MPO", save_all=True, append_images=[seconde], exif=exif.tobytes())
    return tampon.getvalue()


def _synthetique(fmt, orientation=None, exif_brut=None):
    """Image 40x20 bleue, repère rouge en haut à gauche de l'image BRUTE (avant redressement)."""
    image = Image.new("RGB", (40, 20), (0, 0, 255))
    image.paste((255, 0, 0), (0, 0, 10, 10))
    options = {}
    if orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = orientation
        options["exif"] = exif.tobytes()
    if exif_brut is not None:
        options["exif"] = exif_brut
    if fmt == "JPEG":
        options["dpi"] = (72, 72)  # résolution dans l'en-tête JFIF
        options["quality"] = 95
    tampon = io.BytesIO()
    image.save(tampon, fmt, **options)
    return tampon.getvalue()


def _traiter(contenu, dossier, extension):
    dossier.mkdir(parents=True, exist_ok=True)
    processor = ImageProcessor()
    return processor.process_image(
        content=contenu,
        domain="test.com",
        product_id=_PID,
        product_name=_SLUG,
        base_storage_dir=str(dossier),
        filename=_build_filename(_SLUG, _PID, _STUB_URL, extension),
    )


def _taille(chemin):
    with Image.open(chemin) as image:
        return image.size


def _format(chemin):
    with Image.open(chemin) as image:
        return image.format


def _coin_rouge(chemin):
    """Coin de l'image produite où se trouve le repère rouge."""
    with Image.open(chemin) as image:
        image = image.convert("RGB")
        largeur, hauteur = image.size
        coins = {
            "haut-gauche": (2, 2),
            "haut-droite": (largeur - 3, 2),
            "bas-gauche": (2, hauteur - 3),
            "bas-droite": (largeur - 3, hauteur - 3),
        }
        return max(coins, key=lambda nom: image.getpixel(coins[nom])[0] - image.getpixel(coins[nom])[2])


def test_a691_mpo_orientation_6_sort_en_portrait(tmp_path):
    """A691, Réussi si 1 : MPO 4032x3024 à orientation 6 (smartphone tenu debout)
    => image principale 600x800 et vignette 82x110, en portrait."""
    resultat = _traiter(_mpo_smartphone(6), tmp_path, ".jpg")

    assert _taille(resultat["main_path"]) == (600, 800)
    assert _taille(resultat["thumb_path"]) == (82, 110)


def test_a691_mpo_orientation_1_garde_ses_dimensions(tmp_path):
    """A691, Réussi si 2 : MPO 4032x3024 à orientation 1
    => 800x600 et 110x83, comme avant le correctif."""
    resultat = _traiter(_mpo_smartphone(1), tmp_path, ".jpg")

    assert _taille(resultat["main_path"]) == (800, 600)
    assert _taille(resultat["thumb_path"]) == (110, 83)


def test_a691_exif_illisible_image_produite_sans_redressement(tmp_path, caplog):
    """A691, Réussi si 3 : JPEG 40x20 à en-tête EXIF illisible (résolution dans l'en-tête JFIF)
    => pas d'exception, image produite en 40x20 (non redressée), avertissement au journal."""
    illisible = b"Exif" + bytes(2) + bytes.fromhex("deadbeef") * 4
    caplog.set_level(logging.WARNING)

    resultat = _traiter(_synthetique("JPEG", exif_brut=illisible), tmp_path, ".jpg")

    assert _taille(resultat["main_path"]) == (40, 20)
    assert "Unreadable EXIF orientation" in caplog.text


def test_a691_webp_en_png_et_jpeg_en_jpg_apres_redressement(tmp_path):
    """A691, Réussi si 4 : orientation 6 => le JPEG sort en .jpg (JPEG) et le WebP en .png (PNG),
    tous deux redressés en 20x40, repère rouge en haut à droite."""
    jpeg = _traiter(_synthetique("JPEG", orientation=6), tmp_path / "jpeg", ".jpg")
    assert jpeg["main_path"].endswith(".jpg"), jpeg["main_path"]
    assert _format(jpeg["main_path"]) == "JPEG"
    assert _taille(jpeg["main_path"]) == (20, 40)
    assert _coin_rouge(jpeg["main_path"]) == "haut-droite"

    webp = _traiter(_synthetique("WEBP", orientation=6), tmp_path / "webp", ".png")
    assert webp["main_path"].endswith(".png"), webp["main_path"]
    assert _format(webp["main_path"]) == "PNG"
    assert _taille(webp["main_path"]) == (20, 40)
    assert _coin_rouge(webp["main_path"]) == "haut-droite"


def test_a691_mpo_range_en_jpeg(tmp_path):
    """A691 et A852, Réussi si 5 : les deux MPO fabriqués (orientations 6 et 1) sortent en .jpg,
    image principale et vignette, au lieu d'un PNG aplati."""
    for orientation in (6, 1):
        resultat = _traiter(_mpo_smartphone(orientation), tmp_path / f"orientation_{orientation}", ".jpg")
        for cle in ("main_path", "thumb_path"):
            assert resultat[cle].endswith(".jpg"), resultat[cle]
            assert _format(resultat[cle]) == "JPEG"
