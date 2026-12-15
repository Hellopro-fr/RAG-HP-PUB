"""Jetons d'en-tete : /admin et /ingest derriere X-Admin-Token, /sync derriere X-Sync-Token,
et aucun secret avec une valeur par defaut dans les settings."""
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import security
from app.core.credentials import Settings, settings
from app.router import admin as admin_router
from app.router.api_router import api_router

ROUTES_PUBLIQUES = {("GET", "/admin/compute-idf/status")}


def _dependances(route):
    return {d.call for d in route.dependant.dependencies}


class TestJetonValide:
    def test_cas(self):
        assert security.jeton_valide("abc", "abc")
        assert not security.jeton_valide("abd", "abc")
        assert not security.jeton_valide(None, "abc")
        assert not security.jeton_valide("", "abc")
        assert not security.jeton_valide("", "")

    def test_jeton_sync(self):
        security.check_sync_token(settings.SYNC_TOKEN)
        for faux in (None, "", "faux", settings.ADMIN_TOKEN):
            with pytest.raises(HTTPException) as e:
                security.check_sync_token(faux)
            assert e.value.status_code == 403


class TestToutesLesRoutesProtegees:
    def test_admin_et_ingest(self):
        vues = 0
        for route in api_router.routes:
            if not isinstance(route, APIRoute):
                continue
            if not route.path.startswith(("/admin", "/ingest")):
                continue
            for methode in route.methods:
                vues += 1
                protegee = security.require_admin_token in _dependances(route)
                if (methode, route.path) in ROUTES_PUBLIQUES:
                    assert not protegee, route.path
                else:
                    assert protegee, f"{methode} {route.path} sans X-Admin-Token"
        assert vues >= 12


class FakeCollections:
    def retrieve(self):
        return [{"name": "produits_prod"}]


class FakeTypesense:
    class client:
        collections = FakeCollections()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(admin_router, "typesense_client", FakeTypesense())
    app = FastAPI()
    app.include_router(api_router)
    return TestClient(app)


class TestPourDeVrai:
    def test_sans_jeton_403(self, client):
        assert client.get("/admin/collections").status_code == 403
        assert client.get("/admin/collections", headers={"X-Admin-Token": "faux"}).status_code == 403
        assert client.delete("/admin/collections/produits_prod?confirm=true").status_code == 403
        assert client.put("/admin/synonyms/batch", json={"synonyms": []}).status_code == 403
        assert client.post("/ingest/category", json={"categorie": "x"}).status_code == 403

    def test_jeton_sync_refuse_sur_admin(self, client):
        r = client.get("/admin/collections", headers={"X-Admin-Token": settings.SYNC_TOKEN})
        assert r.status_code == 403

    def test_avec_jeton(self, client):
        r = client.get("/admin/collections", headers={"X-Admin-Token": settings.ADMIN_TOKEN})
        assert r.status_code == 200 and r.json() == [{"name": "produits_prod"}]

    def test_statut_idf_public(self, client):
        assert client.get("/admin/compute-idf/status").status_code == 200


class TestSettingsSansDefaut:
    OK = {"ZILLIZ_URI": "x", "ZILLIZ_USER": "x", "ZILLIZ_PASSWORD": "x",
          "TYPESENSE_API_KEY": "x", "ADMIN_TOKEN": "a" * 16, "SYNC_TOKEN": "s" * 16}

    def _settings(self, monkeypatch, **valeurs):
        for cle in self.OK:
            monkeypatch.delenv(cle, raising=False)
        return Settings(_env_file=None, **valeurs)

    def test_complet(self, monkeypatch):
        assert self._settings(monkeypatch, **self.OK).SYNC_TOKEN == "s" * 16

    @pytest.mark.parametrize("cle", ["TYPESENSE_API_KEY", "ADMIN_TOKEN", "SYNC_TOKEN"])
    def test_secret_absent_refuse(self, monkeypatch, cle):
        valeurs = {k: v for k, v in self.OK.items() if k != cle}
        with pytest.raises(ValidationError):
            self._settings(monkeypatch, **valeurs)

    @pytest.mark.parametrize("cle", ["ADMIN_TOKEN", "SYNC_TOKEN"])
    def test_jeton_trop_court_refuse(self, monkeypatch, cle):
        with pytest.raises(ValidationError):
            self._settings(monkeypatch, **{**self.OK, cle: "court"})
