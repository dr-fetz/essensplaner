"""Fachlogik: Ausschluss-Prüfung, Planer, Einkaufsliste."""
import random
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

LEVEL_LABELS = {"verboten": "Tabu", "warnung": "Nur zur Not", "mag_nicht": "Mag sie nicht"}
SEASONS = ["frühling", "sommer", "herbst", "winter"]
THERMALS = ["warm", "neutral", "kühl"]
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
PLAN_DAYS = 7


def split_list(value: str) -> list[str]:
    return [v.strip().lower() for v in (value or "").split(",") if v.strip()]


# ---------------------------------------------------------------- Ausschlüsse

@dataclass
class Hit:
    name: str
    level: str
    word: str
    line: str

    @property
    def label(self) -> str:
        return LEVEL_LABELS.get(self.level, self.level)


def load_exclusions(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM exclusions ORDER BY CASE level "
                      "WHEN 'verboten' THEN 0 WHEN 'warnung' THEN 1 ELSE 2 END, name").fetchall()


def check_text(lines: list[str], exclusions) -> list[Hit]:
    """Prüft Textzeilen gegen die Ausschlussliste. Pro Ausschluss höchstens ein Treffer."""
    hits: list[Hit] = []
    for ex in exclusions:
        keywords = split_list(ex["keywords"])
        exceptions = split_list(ex["exceptions"])
        for line in lines:
            low = line.lower()
            if not low.strip() or any(e in low for e in exceptions):
                continue
            word = next((k for k in keywords if k in low), None)
            if word:
                hits.append(Hit(ex["name"], ex["level"], word, line.strip()))
                break
    return hits


def recipe_lines(recipe) -> list[str]:
    return [recipe["name"]] + (recipe["ingredients"] or "").splitlines()


def check_recipe(recipe, exclusions) -> list[Hit]:
    return check_text(recipe_lines(recipe), exclusions)


def is_blocked(hits: list[Hit]) -> bool:
    return any(h.level in ("verboten", "mag_nicht") for h in hits)


# ---------------------------------------------------------------- Saison & TCM

def season_of(d: date) -> str:
    return {12: "winter", 1: "winter", 2: "winter", 3: "frühling", 4: "frühling", 5: "frühling",
            6: "sommer", 7: "sommer", 8: "sommer"}.get(d.month, "herbst")


def score_recipe(recipe, today: date, season: str, prev_category: str | None) -> float:
    score = 1.0
    if recipe["favorite"]:
        score += 2.0
    if recipe["last_cooked"]:
        days = (today - date.fromisoformat(recipe["last_cooked"])).days
        score += min(max(days, 0), 42) / 14  # lange nicht gekocht -> bis +3
    else:
        score += 1.5
    seasons = split_list(recipe["seasons"])
    if not seasons:
        score += 0.4
    elif season in seasons:
        score += 1.0
    else:
        score -= 0.8
    cold_time = season in ("herbst", "winter")
    thermal = recipe["thermal"]
    if cold_time:
        score += {"warm": 0.8, "neutral": 0.3, "kühl": -0.7}.get(thermal, 0)
    elif season == "sommer":
        score += {"warm": -0.3, "neutral": 0.2, "kühl": 0.5}.get(thermal, 0)
    if prev_category and recipe["category"] == prev_category:
        score -= 0.8
    return max(score, 0.1)


# ---------------------------------------------------------------- Plan

def day_label(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Heute"
    if delta == 1:
        return "Morgen"
    return WEEKDAYS[d.weekday()]


def candidate_recipes(db: sqlite3.Connection, exclusions) -> list[sqlite3.Row]:
    rows = db.execute("SELECT * FROM recipes WHERE in_rotation = 1").fetchall()
    return [r for r in rows if not is_blocked(check_recipe(r, exclusions))]


def pick_recipe(db, day: date, today: date, exclude_ids: set[int], rng=random) -> int | None:
    exclusions = load_exclusions(db)
    candidates = [r for r in candidate_recipes(db, exclusions) if r["id"] not in exclude_ids]
    if not candidates:
        candidates = candidate_recipes(db, exclusions)
    if not candidates:
        return None
    prev = db.execute(
        "SELECT r.category FROM plan_entries p JOIN recipes r ON r.id = p.recipe_id "
        "WHERE p.day < ? AND p.kind = 'rezept' ORDER BY p.day DESC LIMIT 1", (day.isoformat(),)
    ).fetchone()
    season = season_of(day)
    weights = [score_recipe(r, today, season, prev["category"] if prev else None) for r in candidates]
    return rng.choices(candidates, weights=weights, k=1)[0]["id"]


def recent_recipe_ids(db, around: date, window: int = 7) -> set[int]:
    lo = (around - timedelta(days=window)).isoformat()
    hi = (around + timedelta(days=window)).isoformat()
    rows = db.execute("SELECT recipe_id FROM plan_entries WHERE recipe_id IS NOT NULL AND day BETWEEN ? AND ?",
                      (lo, hi)).fetchall()
    return {r["recipe_id"] for r in rows}


def fill_plan(db, today: date | None = None, days: int = PLAN_DAYS, rng=random) -> int:
    """Füllt leere Tage ab heute auf. Bestehende Einträge bleiben unverändert."""
    today = today or date.today()
    added = 0
    for i in range(days):
        d = today + timedelta(days=i)
        if db.execute("SELECT 1 FROM plan_entries WHERE day = ?", (d.isoformat(),)).fetchone():
            continue
        rid = pick_recipe(db, d, today, recent_recipe_ids(db, d), rng)
        if rid is None:
            return added
        db.execute("INSERT INTO plan_entries (day, kind, recipe_id) VALUES (?, 'rezept', ?)", (d.isoformat(), rid))
        added += 1
    return added


def shift_from(db, entry_id: int, kind: str = "reste") -> None:
    """Schiebt den Eintrag und alle späteren um einen Tag nach hinten und setzt einen Reste-/Frei-Tag ein."""
    entry = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        return
    later = db.execute("SELECT id, day FROM plan_entries WHERE day >= ? ORDER BY day DESC",
                       (entry["day"],)).fetchall()
    for row in later:  # rückwärts, damit UNIQUE(day) nicht kollidiert
        new_day = (date.fromisoformat(row["day"]) + timedelta(days=1)).isoformat()
        db.execute("UPDATE plan_entries SET day = ? WHERE id = ?", (new_day, row["id"]))
    db.execute("INSERT INTO plan_entries (day, kind) VALUES (?, ?)", (entry["day"], kind))


def swap_with_neighbor(db, entry_id: int, direction: int) -> None:
    entry = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        return
    target_day = (date.fromisoformat(entry["day"]) + timedelta(days=direction)).isoformat()
    other = db.execute("SELECT * FROM plan_entries WHERE day = ?", (target_day,)).fetchone()
    if other:
        db.execute("UPDATE plan_entries SET day = '__tmp__' WHERE id = ?", (other["id"],))
        db.execute("UPDATE plan_entries SET day = ? WHERE id = ?", (target_day, entry["id"]))
        db.execute("UPDATE plan_entries SET day = ? WHERE id = ?", (entry["day"], other["id"]))
    else:
        db.execute("UPDATE plan_entries SET day = ? WHERE id = ?", (target_day, entry["id"]))


def mark_cooked(db, entry_id: int, today: date | None = None) -> None:
    today = today or date.today()
    entry = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry or entry["status"] == "gekocht":
        return
    db.execute("UPDATE plan_entries SET status = 'gekocht' WHERE id = ?", (entry_id,))
    if entry["recipe_id"]:
        db.execute("UPDATE recipes SET times_cooked = times_cooked + 1, last_cooked = ? WHERE id = ?",
                   (min(date.fromisoformat(entry["day"]), today).isoformat(), entry["recipe_id"]))


def unmark_cooked(db, entry_id: int) -> None:
    entry = db.execute("SELECT * FROM plan_entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry or entry["status"] != "gekocht":
        return
    db.execute("UPDATE plan_entries SET status = 'geplant' WHERE id = ?", (entry_id,))
    if entry["recipe_id"]:
        db.execute("UPDATE recipes SET times_cooked = MAX(times_cooked - 1, 0) WHERE id = ?", (entry["recipe_id"],))
        last = db.execute("SELECT MAX(day) AS d FROM plan_entries WHERE recipe_id = ? AND status = 'gekocht'",
                          (entry["recipe_id"],)).fetchone()["d"]
        db.execute("UPDATE recipes SET last_cooked = ? WHERE id = ?", (last, entry["recipe_id"]))


# ---------------------------------------------------------------- Einkaufsliste

STAPLE_RE = re.compile(r"^(salz|pfeffer|salz und pfeffer|wasser|muskat)$", re.I)


def is_staple(line: str) -> bool:
    return bool(STAPLE_RE.match(line.strip()))


def shopping_from_plan(db, start: date, days: int) -> int:
    end = start + timedelta(days=days - 1)
    rows = db.execute(
        "SELECT r.name, r.ingredients FROM plan_entries p JOIN recipes r ON r.id = p.recipe_id "
        "WHERE p.kind = 'rezept' AND p.status = 'geplant' AND p.day BETWEEN ? AND ? ORDER BY p.day",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    existing = {r["text"].lower() for r in db.execute("SELECT text FROM shopping_items WHERE checked = 0")}
    added = 0
    for r in rows:
        for line in r["ingredients"].splitlines():
            line = line.strip()
            if not line or is_staple(line) or line.lower() in existing:
                continue
            db.execute("INSERT INTO shopping_items (text, source) VALUES (?, ?)", (line, r["name"]))
            existing.add(line.lower())
            added += 1
    return added
