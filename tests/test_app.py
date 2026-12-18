import os
import tempfile
from datetime import date, timedelta

os.environ["DATA_DIR"] = tempfile.mkdtemp()

from fastapi.testclient import TestClient  # noqa: E402

from app import logic  # noqa: E402
from app.db import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import RECIPES  # noqa: E402


def client():
    return TestClient(app)


def test_seed_recipes_have_no_blocking_hits():
    with client():
        with get_db() as db:
            ex = logic.load_exclusions(db)
            rows = db.execute("SELECT * FROM recipes").fetchall()
    assert len(rows) == len(RECIPES) >= 20
    for r in rows:
        hits = logic.check_recipe(r, ex)
        assert not hits, (r["name"], [(h.name, h.line) for h in hits])


def test_exclusion_matching():
    with client():
        with get_db() as db:
            ex = logic.load_exclusions(db)
    names = lambda lines: {h.name for h in logic.check_text(lines, ex)}
    assert names(["2 EL Sojasauce"]) == {"Soja"}
    assert names(["200 g Räuchertofu"]) == {"Soja"}
    assert names(["300 g Dinkelmehl"]) == set()
    assert names(["300 g Weizenmehl"]) == {"Weißes Weizenmehl"}
    assert names(["400 g Spaghetti"]) == {"Weißes Weizenmehl"}
    assert names(["400 g Dinkelspaghetti"]) == set()
    assert names(["1 EL Zucker"]) == {"Zucker"}
    assert names(["200 g Zuckerschoten"]) == set()
    assert names(["200 ml Hafermilch", "1 EL Honig"]) == set()
    assert names(["100 ml Sahne"]) == {"Kuhmilchprodukte"}
    assert names(["1 rote Paprika", "1 TL Paprikapulver"]) == {"Paprika"}
    assert names(["1 TL Paprikapulver"]) == set()
    assert names(["300 g Brokkoli"]) == {"Brokkoli"}


def test_pages_render():
    with client() as c:
        for url in ["/", "/rezepte", "/rezepte?f=favoriten", "/rezepte?q=linsen", "/rezepte/neu", "/rezepte/1",
                    "/rezepte/1/bearbeiten", "/einkauf", "/ki", "/ausschluss", "/health", "/manifest.webmanifest", "/sw.js"]:
            r = c.get(url)
            assert r.status_code == 200, url


def test_plan_flow():
    with client() as c:
        c.get("/")
        today = date.today()
        with get_db() as db:
            rows = db.execute("SELECT * FROM plan_entries WHERE day >= ? ORDER BY day", (today.isoformat(),)).fetchall()
        assert len(rows) == 7
        first, second = rows[0], rows[1]
        # Aussetzen: heute Reste, Gericht rutscht auf morgen
        c.post(f"/plan/{first['id']}/aussetzen", data={"kind": "reste"})
        with get_db() as db:
            today_e = db.execute("SELECT * FROM plan_entries WHERE day = ?", (today.isoformat(),)).fetchone()
            moved = db.execute("SELECT * FROM plan_entries WHERE id = ?", (first["id"],)).fetchone()
        assert today_e["kind"] == "reste"
        assert moved["day"] == (today + timedelta(days=1)).isoformat()
        # Tag streichen: alles rückt wieder vor
        c.post(f"/plan/{today_e['id']}/entfernen")
        with get_db() as db:
            back = db.execute("SELECT * FROM plan_entries WHERE id = ?", (first["id"],)).fetchone()
        assert back["day"] == today.isoformat()
        # Tauschen
        c.post(f"/plan/{first['id']}/runter")
        with get_db() as db:
            a = db.execute("SELECT day FROM plan_entries WHERE id = ?", (first["id"],)).fetchone()["day"]
            b = db.execute("SELECT day FROM plan_entries WHERE id = ?", (second["id"],)).fetchone()["day"]
        assert a == (today + timedelta(days=1)).isoformat() and b == today.isoformat()
        # Gekocht
        c.post(f"/plan/{second['id']}/gekocht")
        with get_db() as db:
            r = db.execute("SELECT times_cooked, last_cooked FROM recipes WHERE id = ?", (second["recipe_id"],)).fetchone()
        assert r["times_cooked"] == 1 and r["last_cooked"] == today.isoformat()
        c.post(f"/plan/{second['id']}/nicht-gekocht")
        assert c.get("/").status_code == 200


def test_shopping_and_favorites_and_exclusions():
    with client() as c:
        c.get("/")
        c.post("/einkauf/aus-plan", data={"days": 3})
        with get_db() as db:
            n = db.execute("SELECT COUNT(*) FROM shopping_items").fetchone()[0]
            item = db.execute("SELECT id FROM shopping_items LIMIT 1").fetchone()
        assert n > 0
        r = c.post(f"/einkauf/{item['id']}/abhaken", headers={"HX-Request": "true"})
        assert "checked" in r.text
        r = c.post("/rezepte/1/favorit", headers={"HX-Request": "true"})
        assert "fav on" in r.text
        c.post("/ausschluss", data={"name": "Pilze", "level": "mag_nicht", "keywords": "champignon, pilz"})
        page = c.get("/ausschluss").text
        assert "Pilze" in page
        with get_db() as db:
            ex = logic.load_exclusions(db)
            blocked = [r for r in db.execute("SELECT * FROM recipes") if logic.is_blocked(logic.check_recipe(r, ex))]
        assert blocked  # Pilzgerichte sind jetzt gesperrt


def test_recipe_crud():
    with client() as c:
        r = c.post("/rezepte", data={"name": "Testsuppe", "ingredients": "1 EL Sojasauce\n2 Möhren",
                                      "steps": "Kochen", "thermal": "warm", "seasons": ["winter"], "servings": 3,
                                      "in_rotation": "1"})
        assert r.status_code == 200 and "Testsuppe" in r.text and "Soja" in r.text


def test_ki_without_server():
    with client() as c:
        r = c.post("/ki/ideen", data={"wish": "Kürbis"})
        assert r.status_code == 200 and "Kein KI-Server" in r.text


def test_ki_with_fake_server(monkeypatch):
    import json as _json
    from app import llm

    idea = {"name": "Kürbis-Linsen-Eintopf", "description": "Wärmend.", "ingredients": ["300 g Kürbis", "1 EL Sojasauce"],
            "steps": ["Kochen"], "category": "Eintopf", "thermal": "warm", "seasons": ["winter"], "minutes": 30, "tags": []}

    def fake_chat(system, user):
        return "<think>hmm</think>```json\n" + _json.dumps([idea], ensure_ascii=False) + "\n```"

    monkeypatch.setattr(llm, "BASE_URL", "http://fake")
    monkeypatch.setattr(llm, "_chat", fake_chat)
    with client() as c:
        r = c.post("/ki/ideen", data={"wish": "Kürbis"})
        assert "Kürbis-Linsen-Eintopf" in r.text and "lvl-verboten" in r.text
        r = c.post("/ki/uebernehmen", data={"data": _json.dumps(idea)})
        assert "300 g Kürbis" in r.text
        monkeypatch.setattr(llm, "_chat", lambda s, u: _json.dumps(idea))
        r = c.post("/ki/import", data={"text": "Ein Rezept"})
        assert "Importiertes Rezept" in r.text
        r = c.post("/rezepte/1/anpassen")
        assert r.status_code == 200
