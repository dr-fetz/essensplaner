"""Tests für Version 2: KI-Anpassung, Angebote, „Was habe ich da?“."""
import json
import os
import tempfile
from datetime import date

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from fastapi.testclient import TestClient  # noqa: E402

from app import llm, logic, offers  # noqa: E402
from app.db import get_db  # noqa: E402
from app.main import app  # noqa: E402

TODAY = date(2026, 12, 18)


def client():
    return TestClient(app)


def test_level_label():
    assert logic.LEVEL_LABELS["mag_nicht"] == "Mag keiner"


def test_adapted_recipe_replaces_original(monkeypatch):
    """Bug aus v1: Die KI-Anpassung legte eine Kopie an, das Original mit Tabu-Zutaten blieb in der Liste."""
    with client() as c:
        r = c.post("/rezepte", data={"name": "Spaghetti mit Tomatensauce", "description": "Schnell.",
                                      "ingredients": "300 g Spaghetti\n1 EL Zucker\n400 g Tomaten",
                                      "steps": "Kochen", "tags": "Schnell", "servings": 3, "in_rotation": "1"})
        assert "Achtung, noch enthalten" in r.text
        with get_db() as db:
            rid = db.execute("SELECT id FROM recipes WHERE name = 'Spaghetti mit Tomatensauce'").fetchone()["id"]
            count_before = db.execute("SELECT COUNT(*) FROM recipes").fetchone()[0]

        fixed = {"name": "Spaghetti mit Tomatensauce", "ingredients": ["300 g Dinkelspaghetti", "1 EL Honig",
                 "400 g Tomaten"], "steps": ["Kochen"], "category": "Nudeln", "thermal": "neutral"}
        monkeypatch.setattr(llm, "BASE_URL", "http://fake")
        monkeypatch.setattr(llm, "_chat", lambda s, u: json.dumps(fixed))
        form = c.post(f"/rezepte/{rid}/anpassen")
        assert f'action="/rezepte/{rid}"' in form.text          # speichert ins bestehende Rezept
        assert "Noch enthalten" not in form.text

        # Formular wie im Browser abschicken
        saved = c.post(f"/rezepte/{rid}", data={"name": "Spaghetti mit Tomatensauce", "description": "Schnell.",
                                                 "ingredients": "\n".join(fixed["ingredients"]), "steps": "Kochen",
                                                 "category": "Nudeln", "thermal": "neutral", "tags": "Schnell",
                                                 "servings": 3, "in_rotation": "1"})
        assert "Achtung" not in saved.text
        with get_db() as db:
            assert db.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == count_before
            row = db.execute("SELECT * FROM recipes WHERE id = ?", (rid,)).fetchone()
            hits = logic.check_recipe(row, logic.load_exclusions(db))
        assert "Dinkelspaghetti" in row["ingredients"] and not hits   # Name „Spaghetti“ sperrt nicht mehr
        listing = c.get("/rezepte?f=warnungen").text
        assert "Spaghetti mit Tomatensauce" not in listing


SAMPLE = {
    "result": {
        "pageContext": {"marketId": "60637"},
        "data": {
            "sanityMarketOffers": {"nodes": [
                {"_id": "a", "title": "Fenchel", "subtitle": "1 kg", "price": "3,50", "validfrom": "2026-12-16",
                 "validto": "2026-12-22", "hidden": False, "marketIdList": {"marketIds": ["60637"]},
                 "articleGroup": {"productGroup": {"title": "Obst & Gemüse"}}},
                {"_id": "b", "title": "Rot- oder Weißkohl", "subtitle": "je 1 kg", "price": "2,49",
                 "validfrom": "2026-12-16", "validto": "2026-12-22", "articleGroup": {"productGroup": {"title": "Obst & Gemüse"}}},
                {"_id": "c", "title": "Abgelaufen", "price": "1", "validfrom": "2026-12-01", "validto": "2026-12-10"},
                {"_id": "d", "title": "Anderer Markt", "price": "1", "validfrom": "2026-12-16", "validto": "2026-12-22",
                 "marketIdList": {"marketIds": ["111"]}},
            ]},
            "noLimitOffers": {"nodes": [
                {"_id": "a", "title": "Fenchel", "price": "3,50", "validfrom": "2026-12-16", "validto": "2026-12-22"},
                {"_id": "e", "title": "Italienische Hartweizen-Nudeln", "subtitle": "500 g", "price": "",
                 "priceApp": "1,11", "validfrom": "2026-12-16", "validto": "2026-12-22"},
                {"_id": "f", "title": "Rote Linsen", "price": "2,99", "validfrom": "2026-12-16", "validto": "2026-12-22"},
                {"_id": "g", "title": "Wild-Preiselbeeren", "price": "2,99", "validfrom": "2026-12-16", "validto": "2026-12-22"},
            ]},
        },
    }
}


def test_offer_parsing():
    parsed = offers.parse(SAMPLE, TODAY)
    titles = [o["title"] for o in parsed]
    assert titles.count("Fenchel") == 1
    assert "Abgelaufen" not in titles and "Anderer Markt" not in titles
    nudeln = next(o for o in parsed if "Nudeln" in o["title"])
    assert nudeln["price"] == "1,11" and nudeln["app_only"]
    assert offers.keywords("Rot- oder Weißkohl") == {"rotkohl", "weißkohl"}
    assert offers.keywords("Dinkel-Roggen-Vollkornbrot") == {"vollkornbrot"}
    assert offers.parse({"unerwartet": True}) == []


def test_offer_matching():
    parsed = offers.parse(SAMPLE, TODAY)
    with client():
        with get_db() as db:
            ex = logic.load_exclusions(db)
            recipes = db.execute("SELECT * FROM recipes").fetchall()
    usable = offers.usable_offers(parsed, ex)
    assert not any("Nudeln" in o["title"] for o in usable)       # Hartweizen ist Tabu
    pats = offers.offer_patterns(usable)
    found = lambda line: [o["title"] for o in offers.offers_for_lines([line], pats)]
    assert found("1 Fenchelknolle") == ["Fenchel"]
    assert found("500 g Rotkohl") == ["Rot- oder Weißkohl"]
    assert found("250 g rote Linsen") == ["Rote Linsen"]
    assert found("2 EL Preiselbeeren") == ["Wild-Preiselbeeren"]
    assert found("1 Tasse Reis") == []
    matches = offers.match_recipes(usable, recipes, ex)
    assert any(m.offer["title"] == "Rote Linsen" for m in matches)


def test_offer_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(offers, "CACHE_FILE", tmp_path / "angebote.json")
    with client() as c:
        assert c.get("/angebote").status_code == 200        # ohne Daten
        offers._write_cache({"market": offers.MARKET, "fetched_at": "2026-12-18T08:00:00",
                             "offers": offers.parse(SAMPLE, TODAY), "error": None})
        monkeypatch.setattr(offers, "current", lambda today=None: offers._read_cache())
        page = c.get("/angebote").text
        assert "Rote Linsen" in page and "biomarkt.de" in page
        assert "Rotes Linsen-Dal" in page
        assert "offer-teaser" in c.get("/").text


def test_offer_refresh_failure_keeps_old_data(monkeypatch, tmp_path):
    import httpx
    monkeypatch.setattr(offers, "CACHE_FILE", tmp_path / "angebote.json")
    offers._write_cache({"market": offers.MARKET, "fetched_at": "2026-12-01T08:00:00",
                         "offers": [{"title": "Alt", "valid_to": "2099-01-01"}], "error": None})

    def boom(*a, **k):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(offers.httpx, "get", boom)
    state = offers.refresh(force=True)
    assert state["offers"][0]["title"] == "Alt" and state["error"]


def test_pantry():
    assert logic.parse_pantry("Kürbis, rote Linsen, Kokosmilch") == ["kürbis", "rote linsen", "kokosmilch"]
    assert logic.parse_pantry("kürbis linsen ingwer") == ["kürbis", "linsen", "ingwer"]
    assert logic.ingredient_name("250 g rote Linsen") == "rote Linsen"
    assert logic.is_pantry_staple("1 EL Rapsöl") and logic.is_pantry_staple("Salz")
    assert not logic.is_pantry_staple("400 g Hokkaido-Kürbis")
    with client() as c:
        with get_db() as db:
            ex = logic.load_exclusions(db)
            recipes = db.execute("SELECT * FROM recipes").fetchall()
        m = logic.match_pantry(recipes, ["kürbis", "rote linsen", "kokosmilch", "ingwer"], ex)
        assert m[0].recipe["name"] == "Rotes Linsen-Dal mit Kürbis"
        assert "Salz" not in m[0].missing and "Rapsöl" not in m[0].missing
        page = c.get("/vorrat", params={"z": "Kürbis Linsen"}).text
        assert "Rotes Linsen-Dal" in page and "Fehlt" in page
        assert c.get("/vorrat").status_code == 200
