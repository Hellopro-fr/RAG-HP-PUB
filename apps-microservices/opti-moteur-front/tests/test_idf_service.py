"""Delai du calcul IDF (scripts/compute_idf.py lance en subprocess)."""
import subprocess

from app.services import idf_service


def test_delai_par_defaut_une_heure(monkeypatch):
    vu = {}

    def faux_run(cmd, **kw):
        vu.update(kw)
        return subprocess.CompletedProcess(cmd, 0, stdout="fini", stderr="")

    monkeypatch.setattr(idf_service.subprocess, "run", faux_run)
    r = idf_service.regenerate_idf_sync("produits_test")
    assert r["status"] == "ok"
    assert vu["timeout"] == idf_service.IDF_TIMEOUT_S
    # 1,3 M docs a ~1 300 docs/s = ~17 min : 900 s ne suffisait plus.
    assert idf_service.IDF_TIMEOUT_S >= 3600


def test_delai_depasse_renvoie_erreur_lisible(monkeypatch):
    def faux_run(cmd, **kw):
        # TimeoutExpired porte des bytes, meme avec text=True.
        raise subprocess.TimeoutExpired(cmd, kw["timeout"],
                                        output=b"Streamed 10 docs\n",
                                        stderr=b"Processed 10 docs\nProcessed 20 docs\n")

    monkeypatch.setattr(idf_service.subprocess, "run", faux_run)
    r = idf_service.regenerate_idf_sync("produits_test", timeout_s=5)
    assert r["status"] == "error"
    assert r["returncode"] == -1
    assert r["stderr_tail"] == "[TIMEOUT after 5s]\nProcessed 10 docs\nProcessed 20 docs\n"
    assert r["stdout_tail"] == "Streamed 10 docs\n"


def test_delai_depasse_sans_sortie(monkeypatch):
    def faux_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(idf_service.subprocess, "run", faux_run)
    r = idf_service.regenerate_idf_sync("produits_test", timeout_s=5)
    assert r["stderr_tail"] == "[TIMEOUT after 5s]\n"
    assert r["stdout_tail"] == ""
