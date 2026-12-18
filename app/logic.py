"""Fachlogik: Ausschluss-Prüfung, Planer, Einkaufsliste."""
import random
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

LEVEL_LABELS = {"verboten": "Tabu", "warnung": "Nur zur Not", "mag_nicht": "Mag keiner"}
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
    """Geprüft werden nur die Zutaten. Der Name allein (z. B. „Spaghetti-Pfanne“ mit Dinkelspaghetti)
    soll kein Rezept sperren, sonst bleibt eine angepasste Version trotzdem markiert."""
    return (recipe["ingredients"] or "").splitlines()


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


# ---------------------------------------------------------------- Was habe ich da?

UNITS = (r"g|kg|mg|ml|l|cl|dl|el|tl|msp|prise|prisen|stück|stk|bund|dose|dosen|glas|gläser|zehe|zehen|"
         r"handvoll|becher|pck|päckchen|packung|scheibe|scheiben|cm|etwas|evtl|ca|kleine|kleiner|kleines|"
         r"große|großer|großes|mittelgroße|mittelgroßer|halbe|halber|knolle|kopf|stange|stangen|zweig|zweige|"
         r"blatt|blätter|tasse|tassen|schuss|spritzer|n\.?\s?b\.?")
_QTY_RE = re.compile(rf"^\s*(?:(?:[\d½¼¾⅓⅔.,/–-]+|ein|eine|einen|zwei|drei|vier)\s*)*(?:(?:{UNITS})\b\.?\s*)*", re.I)

# Grundzutaten, die man meist im Haus hat: zählen bei „Was habe ich da?“ nicht als fehlend
PANTRY_STAPLES = [
    "salz", "pfeffer", "wasser", "öl", "olivenöl", "rapsöl", "sonnenblumenöl", "kokosöl", "sesamöl", "ghee",
    "essig", "balsamico", "gemüsebrühe", "brühe", "muskat", "kurkuma", "kreuzkümmel", "kumin", "koriandersamen",
    "paprikapulver", "currypulver", "curry", "garam masala", "zimt", "chili", "chiliflocken", "cayenne",
    "lorbeer", "nelke", "kardamom", "piment", "senfsaat", "senfkörner", "majoran", "thymian", "oregano",
    "rosmarin", "kräuter der provence", "getrocknete kräuter", "italienische kräuter", "gewürz", "ras el hanout",
    "fenchelsamen", "kümmel", "vanille", "zwiebel", "zwiebeln", "knoblauch", "knoblauchzehe", "knoblauchzehen", "backpulver", "natron", "honig", "senf", "tomatenmark", "zitronensaft",
]


def ingredient_name(line: str) -> str:
    """„2 EL Olivenöl (nativ)“ → „Olivenöl“."""
    text = re.sub(r"\(.*?\)", "", line)
    text = _QTY_RE.sub("", text, count=1)
    text = re.sub(r",.*$", "", text)
    text = re.sub(r"\s+(als beilage|zum servieren|zum bestreuen|nach geschmack|nach belieben|zum garnieren)\b.*$", "", text, flags=re.I)
    text = text.strip(" .-")
    return text or line.strip()


def is_pantry_staple(line: str) -> bool:
    name = ingredient_name(line).lower()
    if is_staple(line) or not name:
        return True
    return any(re.search(rf"(?:^|\s|-){re.escape(s)}(?:$|\s|,)", name) or name.endswith(s) for s in PANTRY_STAPLES)


def parse_pantry(text: str) -> list[str]:
    """Zutaten mit Komma, Zeilenumbruch oder (wenn kein Komma vorkommt) Leerzeichen getrennt."""
    text = (text or "").strip().lower()
    if not text:
        return []
    parts = re.split(r"[,;\n]+", text) if re.search(r"[,;\n]", text) else text.split()
    seen, terms = set(), []
    for p in parts:
        p = re.sub(r"\s+", " ", p).strip(" .")
        if len(p) >= 2 and p not in seen and p not in ("und", "oder"):
            seen.add(p)
            terms.append(p)
    return terms


def _term_pattern(term: str) -> re.Pattern:
    words = [w for w in term.split() if len(w) >= 2]
    stems = []
    for w in words:
        for suffix in ("en", "n", "e", "s"):
            if len(w) > 4 and w.endswith(suffix):
                w = w[: -len(suffix)]
                break
        stems.append(re.escape(w))
    # alle Wörter eines Begriffs („rote linsen“) müssen vorkommen, jeweils als Wortanfang oder Wortende
    return re.compile("".join(rf"(?=.*(?:\b{s}|{s}(?:e|en|n|s|es|er)?\b))" for s in stems), re.I)


@dataclass
class PantryMatch:
    recipe: sqlite3.Row
    have: list[str]       # Zutatenzeilen, die passen
    missing: list[str]    # fehlende Zutaten (ohne Grundzutaten)
    hits: list[Hit]
    terms: int = 0        # wie viele der eingegebenen Zutaten verwendet werden

    @property
    def score(self) -> tuple:
        return (-self.terms, len(self.missing), self.recipe["name"].lower())


def match_pantry(recipes, terms: list[str], exclusions) -> list[PantryMatch]:
    patterns = [_term_pattern(t) for t in terms]
    matches = []
    for r in recipes:
        have, missing, used = [], [], set()
        for line in (r["ingredients"] or "").splitlines():
            if not line.strip():
                continue
            found = {i for i, p in enumerate(patterns) if p.search(line)}
            if found:
                used |= found
                have.append(ingredient_name(line))
            elif not is_pantry_staple(line) and "optional" not in line.lower():
                missing.append(ingredient_name(line))
        if have:
            matches.append(PantryMatch(r, have, missing, check_recipe(r, exclusions), len(used)))
    matches.sort(key=lambda m: (is_blocked(m.hits),) + m.score)
    return matches
