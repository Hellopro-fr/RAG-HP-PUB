"""Tests unitaires des expressions Milvus de l'alimentation Typesense (BO seulement, date_ajout)."""
from app.utils.milvus_filters import and_expr, first_image, recent_expr, shift_since


class TestAndExpr:
    def test_combine_parenthese_chaque_partie(self):
        assert and_expr('source == "BO"', 'a or b') == '(source == "BO") and (a or b)'

    def test_une_seule_partie_sans_parentheses(self):
        assert and_expr('source == "BO"', "", None, "  ") == 'source == "BO"'

    def test_aucune_partie(self):
        assert and_expr("", None) is None
        assert and_expr() is None


class TestRecentExpr:
    def test_date_ajout_et_date_maj(self):
        assert recent_expr("2026-11-29T20:00:00") == (
            'date_ajout >= "2026-11-29T20:00:00" or date_maj >= "2026-11-29T20:00:00"'
        )

    def test_guillemet_injecte_retire(self):
        # Seuls les 4 guillemets qui encadrent les 2 dates restent.
        assert recent_expr('2026" or id > 0 or "').count('"') == 4


class TestShiftSince:
    def test_recule_de_la_marge(self):
        assert shift_since("2026-11-29T20:00:00", 12) == "2026-11-29T08:00:00"

    def test_franchit_le_jour(self):
        assert shift_since("2026-11-30T03:00:00", 12) == "2026-11-29T15:00:00"

    def test_marge_nulle(self):
        assert shift_since("2026-11-29T20:00:00", 0) == "2026-11-29T20:00:00"

    def test_date_illisible_rendue_telle_quelle(self):
        assert shift_since("hier", 12) == "hier"

    def test_format_comparable_a_date_ajout(self):
        # date_ajout Milvus = datetime.now().isoformat() ; la comparaison de chaines doit
        # suivre l'ordre chronologique.
        since = shift_since("2026-11-30T03:00:00", 12)
        assert "2026-11-30T03:00:17.252142" >= since
        assert "2026-11-29T14:59:59.999999" < since


class TestFirstImage:
    def test_chemin_unique(self):
        p = "/images/produit-2/4/2/4/lame-a-neige-19500424.jpg"
        assert first_image(p) == p

    def test_liste_garde_le_premier(self):
        v = "/images/v2/produit-2/8/5/1/a.jpg, /images/v3/produit-2/8/5/1/a.jpg, /images/v4/x.jpg"
        assert first_image(v) == "/images/v2/produit-2/8/5/1/a.jpg"

    def test_vides(self):
        assert first_image(None) == ""
        assert first_image("") == ""
        assert first_image(" , ") == ""
