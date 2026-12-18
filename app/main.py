"""Essensplaner – FastAPI-App."""
import asyncio
import json
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import llm, logic, offers
from .db import get_db, init_db

BASE = Path(__file__).resolve().parent
CATEGORIES = ["Suppe", "Eintopf", "Curry", "Pfanne", "Ofen", "Reis", "Nudeln", "Ei", "Hauptgericht"]

async def _offer_loop():
    """Holt die Angebote beim Start und danach alle paar Stunden (neu geladen wird höchstens zweimal am Tag)."""
    while True:
        with suppress(Exception):
            await asyncio.to_thread(offers.refresh)
        await asyncio.sleep(3 * 3600)


@asynccontextmanager
async def lifespan(_app):
    init_db()
    task = asyncio.create_task(_offer_loop()) if offers.enabled() and not _testing() else None
    yield
    if task:
        task.cancel()


def _testing() -> bool:
    import sys
    return "pytest" in sys.modules


app = FastAPI(title="Essensplaner", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
templates.env.globals.update(
    LEVEL_LABELS=logic.LEVEL_LABELS, SEASONS=logic.SEASONS, THERMALS=logic.THERMALS,
    CATEGORIES=CATEGORIES, llm_enabled=llm.enabled, split_list=logic.split_list,
    offers_enabled=offers.enabled, offers_url=offers.page_url,
)


def redirect(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("msg", request.query_params.get("msg"))
    return templates.TemplateResponse(request, name, ctx)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"


# ------------------------------------------------------------------ PWA

@app.get("/sw.js")
def service_worker():
    return FileResponse(BASE / "static" / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(BASE / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/health")
def health():
    return {"ok": True, "ki": llm.enabled()}


# ------------------------------------------------------------------ Plan

@app.get("/", response_class=HTMLResponse)
def plan(request: Request):
    today = date.today()
    with get_db() as db:
        logic.fill_plan(db, today)
        exclusions = logic.load_exclusions(db)
        last = db.execute("SELECT MAX(day) AS d FROM plan_entries").fetchone()["d"]
        end = max(today + timedelta(days=logic.PLAN_DAYS - 1), date.fromisoformat(last) if last else today)
        end = min(end, today + timedelta(days=13))
        rows = db.execute(
            "SELECT p.*, r.name, r.category, r.thermal, r.favorite, r.ingredients, r.minutes "
            "FROM plan_entries p LEFT JOIN recipes r ON r.id = p.recipe_id "
            "WHERE p.day BETWEEN ? AND ? ORDER BY p.day", (today.isoformat(), end.isoformat())
        ).fetchall()
        all_recipes = db.execute("SELECT * FROM recipes").fetchall()
    offer_state = offers.current(today)
    usable = offers.usable_offers(offer_state.get("offers", []), exclusions)
    patterns = offers.offer_patterns(usable)
    days = []
    for row in rows:
        d = date.fromisoformat(row["day"])
        hits = logic.check_recipe(row, exclusions) if row["recipe_id"] else []
        on_offer = offers.offers_for_lines(row["ingredients"].splitlines(), patterns) if row["recipe_id"] else []
        days.append({"e": row, "date": d, "label": logic.day_label(d, today), "hits": hits, "offers": on_offer})
    offer_matches = offers.match_recipes(usable, all_recipes, exclusions)
    return render(request, "plan.html", days=days, season=logic.season_of(today), today=today,
                  offer_matches=offer_matches)


def _entry_action(entry_id: int, fn) -> RedirectResponse:
    with get_db() as db:
        fn(db, entry_id)
    return redirect(f"/#e{entry_id}")


@app.post("/plan/{entry_id}/gekocht")
def plan_cooked(entry_id: int):
    return _entry_action(entry_id, logic.mark_cooked)


@app.post("/plan/{entry_id}/nicht-gekocht")
def plan_uncooked(entry_id: int):
    return _entry_action(entry_id, logic.unmark_cooked)


@app.post("/plan/{entry_id}/aussetzen")
def plan_pause(entry_id: int, kind: str = Form("reste")):
    kind = kind if kind in ("reste", "frei") else "reste"
    return _entry_action(entry_id, lambda db, i: logic.shift_from(db, i, kind))


@app.post("/plan/{entry_id}/hoch")
def plan_up(entry_id: int):
    return _entry_action(entry_id, lambda db, i: logic.swap_with_neighbor(db, i, -1))


@app.post("/plan/{entry_id}/runter")
def plan_down(entry_id: int):
    return _entry_action(entry_id, lambda db, i: logic.swap_with_neighbor(db, i, 1))


@app.post("/plan/{entry_id}/neu")
def plan_reroll(entry_id: int):
    def reroll(db, i):
        e = db.execute("SELECT * FROM plan_entries WHERE id = ?", (i,)).fetchone()
        if not e:
            return
        d = date.fromisoformat(e["day"])
        exclude = logic.recent_recipe_ids(db, d) | ({e["recipe_id"]} if e["recipe_id"] else set())
        rid = logic.pick_recipe(db, d, date.today(), exclude)
        db.execute("UPDATE plan_entries SET kind = 'rezept', recipe_id = ?, status = 'geplant' WHERE id = ?", (rid, i))
    return _entry_action(entry_id, reroll)


@app.post("/plan/{entry_id}/entfernen")
def plan_remove(entry_id: int):
    """Entfernt den Tag und zieht alle späteren Tage um einen Tag nach vorn."""
    with get_db() as db:
        e = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
        if e:
            db.execute("DELETE FROM plan_entries WHERE id = ?", (entry_id,))
            later = db.execute("SELECT id, day FROM plan_entries WHERE day > ? ORDER BY day", (e["day"],)).fetchall()
            for row in later:
                prev = (date.fromisoformat(row["day"]) - timedelta(days=1)).isoformat()
                db.execute("UPDATE plan_entries SET day = ? WHERE id = ?", (prev, row["id"]))
    return redirect("/")


@app.get("/plan/{entry_id}/waehlen", response_class=HTMLResponse)
def plan_pick(request: Request, entry_id: int, q: str = ""):
    with get_db() as db:
        e = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
        if not e:
            return redirect("/")
        exclusions = logic.load_exclusions(db)
        recipes = _search_recipes(db, q, "")
    items = [{"r": r, "hits": logic.check_recipe(r, exclusions)} for r in recipes]
    d = date.fromisoformat(e["day"])
    return render(request, "pick.html", entry=e, items=items, q=q,
                  label=logic.day_label(d, date.today()), date=d)


@app.post("/plan/{entry_id}/rezept")
def plan_set_recipe(entry_id: int, recipe_id: int = Form(...)):
    with get_db() as db:
        db.execute("UPDATE plan_entries SET kind = 'rezept', recipe_id = ?, status = 'geplant' WHERE id = ?",
                   (recipe_id, entry_id))
    return redirect(f"/#e{entry_id}")


@app.post("/plan/neu-mischen")
def plan_reshuffle():
    today = date.today().isoformat()
    with get_db() as db:
        db.execute("DELETE FROM plan_entries WHERE day >= ? AND kind = 'rezept' AND status = 'geplant'", (today,))
        logic.fill_plan(db)
    return redirect("/", "Plan neu zusammengestellt.")


# ------------------------------------------------------------------ Rezepte

def _search_recipes(db, q: str, f: str):
    sql, args = "SELECT * FROM recipes WHERE 1=1", []
    if q:
        sql += " AND (name LIKE ? OR ingredients LIKE ? OR tags LIKE ?)"
        args += [f"%{q}%"] * 3
    if f == "favoriten":
        sql += " AND favorite = 1"
    elif f in [c.lower() for c in CATEGORIES]:
        sql += " AND lower(category) = ?"
        args.append(f)
    elif f in logic.THERMALS:
        sql += " AND thermal = ?"
        args.append(f)
    sql += " ORDER BY favorite DESC, name COLLATE NOCASE"
    return db.execute(sql, args).fetchall()


@app.get("/rezepte", response_class=HTMLResponse)
def recipes(request: Request, q: str = "", f: str = ""):
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
        rows = _search_recipes(db, q, f if f != "warnungen" else "")
    items = [{"r": r, "hits": logic.check_recipe(r, exclusions)} for r in rows]
    if f == "warnungen":
        items = [i for i in items if i["hits"]]
    tpl = "_recipe_list.html" if is_htmx(request) else "recipes.html"
    return render(request, tpl, items=items, q=q, f=f)


def _form_ctx(r: dict | None = None, action: str = "/rezepte", title: str = "Neues Rezept"):
    r = r or {}
    def joined(v):
        return "\n".join(v) if isinstance(v, list) else (v or "")
    return {
        "action": action, "title": title,
        "r": {
            "id": r.get("id"), "name": r.get("name", ""), "description": r.get("description", ""),
            "ingredients": joined(r.get("ingredients")), "steps": joined(r.get("steps")),
            "category": r.get("category", "Hauptgericht"), "thermal": r.get("thermal", "neutral"),
            "seasons": r.get("seasons") if isinstance(r.get("seasons"), list) else logic.split_list(r.get("seasons", "")),
            "tags": ", ".join(r["tags"]) if isinstance(r.get("tags"), list) else r.get("tags", ""),
            "servings": r.get("servings", 3), "minutes": r.get("minutes") or "",
            "in_rotation": r.get("in_rotation", 1),
        },
    }


@app.get("/rezepte/neu", response_class=HTMLResponse)
def recipe_new(request: Request):
    return render(request, "recipe_form.html", **_form_ctx())


def _recipe_values(name, description, ingredients, steps, category, thermal, seasons, tags, servings, minutes, in_rotation):
    clean = lambda t: "\n".join(l.strip() for l in t.replace("\r", "").splitlines() if l.strip())
    return (
        name.strip(), description.strip(), clean(ingredients), clean(steps), category.strip() or "Hauptgericht",
        thermal if thermal in logic.THERMALS else "neutral",
        ",".join(s for s in seasons if s in logic.SEASONS), tags.strip(),
        max(1, servings), minutes if minutes and minutes > 0 else None, 1 if in_rotation else 0,
    )


@app.post("/rezepte")
def recipe_create(
    name: str = Form(...), description: str = Form(""), ingredients: str = Form(""), steps: str = Form(""),
    category: str = Form("Hauptgericht"), thermal: str = Form("neutral"), seasons: list[str] = Form([]),
    tags: str = Form(""), servings: int = Form(3), minutes: int | None = Form(None), in_rotation: str = Form(""),
):
    vals = _recipe_values(name, description, ingredients, steps, category, thermal, seasons, tags, servings, minutes, in_rotation)
    with get_db() as db:
        cur = db.execute(
            """INSERT INTO recipes (name, description, ingredients, steps, category, thermal, seasons, tags,
               servings, minutes, in_rotation) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", vals)
        rid = cur.lastrowid
        hits = logic.check_text(vals[2].splitlines(), logic.load_exclusions(db))
    return redirect(f"/rezepte/{rid}", _saved_msg("Rezept gespeichert.", hits))


def _saved_msg(msg: str, hits) -> str:
    blocking = [h.name for h in hits if h.level != "warnung"]
    if blocking:
        msg += " Achtung, noch enthalten: " + ", ".join(blocking) + "."
    return msg


def _get_recipe(db, rid: int):
    return db.execute("SELECT * FROM recipes WHERE id = ?", (rid,)).fetchone()


@app.get("/rezepte/{rid}", response_class=HTMLResponse)
def recipe_detail(request: Request, rid: int):
    today = date.today()
    with get_db() as db:
        r = _get_recipe(db, rid)
        if not r:
            return redirect("/rezepte", "Rezept nicht gefunden.")
        hits = logic.check_recipe(r, logic.load_exclusions(db))
    plan_days = [(today + timedelta(days=i), logic.day_label(today + timedelta(days=i), today)) for i in range(7)]
    return render(request, "recipe.html", r=r, hits=hits, plan_days=plan_days)


@app.get("/rezepte/{rid}/bearbeiten", response_class=HTMLResponse)
def recipe_edit(request: Request, rid: int):
    with get_db() as db:
        r = _get_recipe(db, rid)
    if not r:
        return redirect("/rezepte")
    return render(request, "recipe_form.html", **_form_ctx(dict(r), f"/rezepte/{rid}", "Rezept bearbeiten"))


@app.post("/rezepte/{rid}")
def recipe_update(
    rid: int, name: str = Form(...), description: str = Form(""), ingredients: str = Form(""), steps: str = Form(""),
    category: str = Form("Hauptgericht"), thermal: str = Form("neutral"), seasons: list[str] = Form([]),
    tags: str = Form(""), servings: int = Form(3), minutes: int | None = Form(None), in_rotation: str = Form(""),
):
    vals = _recipe_values(name, description, ingredients, steps, category, thermal, seasons, tags, servings, minutes, in_rotation)
    with get_db() as db:
        db.execute("""UPDATE recipes SET name=?, description=?, ingredients=?, steps=?, category=?, thermal=?,
                      seasons=?, tags=?, servings=?, minutes=?, in_rotation=? WHERE id=?""", (*vals, rid))
        hits = logic.check_text(vals[2].splitlines(), logic.load_exclusions(db))
    return redirect(f"/rezepte/{rid}", _saved_msg("Änderungen gespeichert.", hits))


@app.post("/rezepte/{rid}/loeschen")
def recipe_delete(rid: int):
    with get_db() as db:
        db.execute("DELETE FROM plan_entries WHERE recipe_id = ? AND status = 'geplant'", (rid,))
        db.execute("DELETE FROM recipes WHERE id = ?", (rid,))
    return redirect("/rezepte", "Rezept gelöscht.")


@app.post("/rezepte/{rid}/favorit")
def recipe_favorite(request: Request, rid: int):
    with get_db() as db:
        db.execute("UPDATE recipes SET favorite = 1 - favorite WHERE id = ?", (rid,))
        r = _get_recipe(db, rid)
    if is_htmx(request) and r:
        return render(request, "_fav.html", r=r)
    return redirect(request.headers.get("referer") or f"/rezepte/{rid}")


@app.post("/rezepte/{rid}/einplanen")
def recipe_schedule(rid: int, day: str = Form(...)):
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return redirect(f"/rezepte/{rid}")
    with get_db() as db:
        e = db.execute("SELECT * FROM plan_entries WHERE day = ?", (d.isoformat(),)).fetchone()
        if e and e["status"] == "gekocht":
            return redirect(f"/rezepte/{rid}", "An diesem Tag wurde schon gekocht. Bitte anderen Tag wählen.")
        if e:
            db.execute("UPDATE plan_entries SET kind='rezept', recipe_id=?, status='geplant' WHERE id=?", (rid, e["id"]))
        else:
            db.execute("INSERT OR REPLACE INTO plan_entries (day, kind, recipe_id) VALUES (?, 'rezept', ?)",
                       (d.isoformat(), rid))
    return redirect("/", "Eingeplant.")


# ------------------------------------------------------------------ Einkaufsliste

def _shopping_items(db):
    rows = db.execute("SELECT * FROM shopping_items ORDER BY checked, id").fetchall()
    patterns = offers.offer_patterns(offers.usable_offers(offers.current().get("offers", []), logic.load_exclusions(db)))
    return [{**dict(r), "offers": offers.offers_for_lines([r["text"]], patterns)} for r in rows]


@app.get("/einkauf", response_class=HTMLResponse)
def shopping(request: Request):
    with get_db() as db:
        items = _shopping_items(db)
    tpl = "_shopping_list.html" if is_htmx(request) else "shopping.html"
    return render(request, tpl, items=items)


@app.post("/einkauf")
def shopping_add(text: str = Form(...)):
    with get_db() as db:
        for line in text.replace(",", "\n").splitlines():
            if line.strip():
                db.execute("INSERT INTO shopping_items (text, source) VALUES (?, '')", (line.strip(),))
    return redirect("/einkauf")


@app.post("/einkauf/{item_id}/abhaken")
def shopping_toggle(request: Request, item_id: int):
    with get_db() as db:
        db.execute("UPDATE shopping_items SET checked = 1 - checked WHERE id = ?", (item_id,))
        items = _shopping_items(db)
    if is_htmx(request):
        return render(request, "_shopping_list.html", items=items)
    return redirect("/einkauf")


@app.post("/einkauf/aus-plan")
def shopping_from_plan(days: int = Form(3)):
    days = min(max(days, 1), 14)
    with get_db() as db:
        n = logic.shopping_from_plan(db, date.today(), days)
    return redirect("/einkauf", f"{n} Zutaten übernommen." if n else "Keine neuen Zutaten im gewählten Zeitraum.")


@app.post("/einkauf/erledigte-loeschen")
def shopping_clear_done():
    with get_db() as db:
        db.execute("DELETE FROM shopping_items WHERE checked = 1")
    return redirect("/einkauf")


@app.post("/einkauf/alle-loeschen")
def shopping_clear_all():
    with get_db() as db:
        db.execute("DELETE FROM shopping_items")
    return redirect("/einkauf", "Liste geleert.")


# ------------------------------------------------------------------ Ausschlussliste

@app.get("/ausschluss", response_class=HTMLResponse)
def exclusions_page(request: Request):
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
        recipes_all = db.execute("SELECT * FROM recipes").fetchall()
    affected = {}
    for ex in exclusions:
        affected[ex["id"]] = [r for r in recipes_all if logic.check_recipe(r, [ex])]
    return render(request, "exclusions.html", exclusions=exclusions, affected=affected)


@app.post("/ausschluss")
def exclusion_add(name: str = Form(...), level: str = Form("verboten"), keywords: str = Form(""),
                  exceptions: str = Form(""), note: str = Form("")):
    level = level if level in logic.LEVEL_LABELS else "verboten"
    keywords = keywords.strip() or name.strip().lower()
    with get_db() as db:
        db.execute("INSERT INTO exclusions (name, level, keywords, exceptions, note) VALUES (?,?,?,?,?)",
                   (name.strip(), level, keywords, exceptions.strip(), note.strip()))
    return redirect("/ausschluss", f"„{name.strip()}“ hinzugefügt.")


@app.post("/ausschluss/{ex_id}")
def exclusion_update(ex_id: int, name: str = Form(...), level: str = Form("verboten"), keywords: str = Form(""),
                     exceptions: str = Form(""), note: str = Form("")):
    level = level if level in logic.LEVEL_LABELS else "verboten"
    with get_db() as db:
        db.execute("UPDATE exclusions SET name=?, level=?, keywords=?, exceptions=?, note=? WHERE id=?",
                   (name.strip(), level, keywords.strip() or name.strip().lower(), exceptions.strip(), note.strip(), ex_id))
    return redirect("/ausschluss", "Gespeichert.")


@app.post("/ausschluss/{ex_id}/loeschen")
def exclusion_delete(ex_id: int):
    with get_db() as db:
        db.execute("DELETE FROM exclusions WHERE id = ?", (ex_id,))
    return redirect("/ausschluss", "Eintrag entfernt.")


# ------------------------------------------------------------------ Angebote

@app.get("/angebote", response_class=HTMLResponse)
def offers_page(request: Request):
    today = date.today()
    state = offers.current(today)
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
        recipes_all = db.execute("SELECT * FROM recipes").fetchall()
    usable = offers.usable_offers(state.get("offers", []), exclusions)
    matches = offers.match_recipes(usable, recipes_all, exclusions)
    matched_titles = {m.offer["title"] for m in matches}
    produce = [o for o in usable if o["group"].lower().startswith("obst") and o["title"] not in matched_titles]
    fetched = state.get("fetched_at")
    return render(request, "offers.html", matches=matches, produce=produce, state=state,
                  fetched=datetime.fromisoformat(fetched) if fetched else None, total=len(state.get("offers", [])))


@app.post("/angebote/aktualisieren")
async def offers_refresh():
    state = await asyncio.to_thread(offers.refresh, True)
    if state.get("error") and state.get("error_at", "") >= state.get("fetched_at", ""):
        return redirect("/angebote", "Die Angebote konnten gerade nicht geladen werden. Es wird der letzte Stand gezeigt.")
    return redirect("/angebote", "Angebote aktualisiert.")


# ------------------------------------------------------------------ Was habe ich da?

@app.get("/vorrat", response_class=HTMLResponse)
def pantry_page(request: Request, z: str = ""):
    terms = logic.parse_pantry(z)
    matches = []
    if terms:
        with get_db() as db:
            exclusions = logic.load_exclusions(db)
            recipes_all = db.execute("SELECT * FROM recipes").fetchall()
        matches = logic.match_pantry(recipes_all, terms, exclusions)[:30]
    return render(request, "pantry.html", z=z, terms=terms, matches=matches)


# ------------------------------------------------------------------ KI

@app.get("/ki", response_class=HTMLResponse)
def ki_page(request: Request):
    return render(request, "ki.html", season=logic.season_of(date.today()))


@app.post("/vorrat/ki", response_class=HTMLResponse)
def pantry_ki(request: Request, z: str = Form("")):
    terms = logic.parse_pantry(z)
    wish = ("Ich habe diese Zutaten da: " + ", ".join(terms) + ". Schlag Gerichte vor, die vor allem diese "
            "Zutaten verwenden und möglichst wenig Zusätzliches brauchen.") if terms else ""
    return ki_ideas(request, wish)


@app.post("/ki/ideen", response_class=HTMLResponse)
def ki_ideas(request: Request, wish: str = Form("")):
    error, ideas = None, []
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
    try:
        ideas = llm.ideas(wish, exclusions, logic.season_of(date.today()))
    except llm.LLMError as exc:
        error = str(exc)
    items = []
    for idea in ideas:
        hits = logic.check_text(idea["ingredients"], exclusions)
        items.append({"r": idea, "hits": hits, "json": json.dumps(idea, ensure_ascii=False)})
    return render(request, "ki_ideas.html", items=items, error=error, wish=wish)


@app.post("/ki/uebernehmen", response_class=HTMLResponse)
def ki_take(request: Request, data: str = Form(...)):
    try:
        r = json.loads(data)
    except json.JSONDecodeError:
        return redirect("/ki", "Vorschlag konnte nicht gelesen werden.")
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
    return render(request, "recipe_form.html", **_form_ctx(r, "/rezepte", "Vorschlag prüfen und speichern"),
                  hits=logic.check_text(r.get("ingredients") or [], exclusions))


@app.post("/ki/import", response_class=HTMLResponse)
def ki_import(request: Request, text: str = Form(""), url: str = Form("")):
    with get_db() as db:
        exclusions = logic.load_exclusions(db)
    try:
        source = llm.fetch_url_text(url.strip()) if url.strip() else text
        if not source.strip():
            return redirect("/ki", "Bitte Text einfügen oder eine Adresse angeben.")
        r = llm.recipe_from_text(source, exclusions)
    except llm.LLMError as exc:
        return render(request, "ki.html", season=logic.season_of(date.today()), error=str(exc), text=text, url=url)
    return render(request, "recipe_form.html", **_form_ctx(r, "/rezepte", "Importiertes Rezept prüfen"),
                  hits=logic.check_text(r["ingredients"], exclusions))


@app.post("/rezepte/{rid}/anpassen", response_class=HTMLResponse)
def recipe_adapt(request: Request, rid: int):
    with get_db() as db:
        r = _get_recipe(db, rid)
        exclusions = logic.load_exclusions(db)
    if not r:
        return redirect("/rezepte")
    hits = logic.check_recipe(r, exclusions)
    data = {"name": r["name"], "ingredients": r["ingredients"].splitlines(), "steps": r["steps"].splitlines(),
            "category": r["category"], "thermal": r["thermal"], "seasons": logic.split_list(r["seasons"])}
    try:
        new = llm.adapt_recipe(data, [f"{h.name} ({h.line})" for h in hits], exclusions)
    except llm.LLMError as exc:
        return redirect(f"/rezepte/{rid}", str(exc))
    # Die angepasste Version ersetzt das bestehende Rezept (vorher wurde eine Kopie angelegt und das
    # Original mit den Tabu-Zutaten blieb in der Liste). Felder, die die KI nicht liefert, bleiben erhalten.
    merged = dict(r)
    merged.update({k: v for k, v in new.items() if v not in ("", [], None)})
    merged["id"] = rid
    return render(request, "recipe_form.html", **_form_ctx(merged, f"/rezepte/{rid}", "Angepasste Version prüfen"),
                  hits=logic.check_text(new["ingredients"], exclusions), adapted=True)
