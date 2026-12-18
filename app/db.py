"""SQLite-Zugriff und Schema."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = DATA_DIR / "essensplaner.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    ingredients TEXT NOT NULL DEFAULT '',   -- eine Zutat pro Zeile
    steps TEXT NOT NULL DEFAULT '',         -- ein Schritt pro Zeile
    category TEXT NOT NULL DEFAULT 'Hauptgericht',
    thermal TEXT NOT NULL DEFAULT 'neutral', -- warm / neutral / kühl (TCM)
    seasons TEXT NOT NULL DEFAULT '',        -- kommagetrennt, leer = ganzjährig
    tags TEXT NOT NULL DEFAULT '',
    servings INTEGER NOT NULL DEFAULT 3,
    minutes INTEGER,
    favorite INTEGER NOT NULL DEFAULT 0,
    in_rotation INTEGER NOT NULL DEFAULT 1,
    times_cooked INTEGER NOT NULL DEFAULT 0,
    last_cooked TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'verboten',  -- verboten / warnung / mag_nicht
    keywords TEXT NOT NULL DEFAULT '',       -- kommagetrennt
    exceptions TEXT NOT NULL DEFAULT '',     -- kommagetrennt: Zeilen mit diesen Wörtern zählen nicht
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS plan_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL UNIQUE,                -- ISO-Datum
    kind TEXT NOT NULL DEFAULT 'rezept',     -- rezept / reste / frei
    recipe_id INTEGER REFERENCES recipes(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'geplant',  -- geplant / gekocht
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS shopping_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    checked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def get_db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    from .seed import EXCLUSIONS, RECIPES

    with get_db() as db:
        db.executescript(SCHEMA)
        if db.execute("SELECT COUNT(*) FROM exclusions").fetchone()[0] == 0:
            for ex in EXCLUSIONS:
                db.execute(
                    "INSERT INTO exclusions (name, level, keywords, exceptions, note) VALUES (?,?,?,?,?)",
                    (ex["name"], ex["level"], ex["keywords"], ex.get("exceptions", ""), ex.get("note", "")),
                )
        if db.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 0:
            for r in RECIPES:
                db.execute(
                    """INSERT INTO recipes (name, description, ingredients, steps, category, thermal,
                       seasons, tags, servings, minutes) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        r["name"], r.get("description", ""), "\n".join(r["ingredients"]),
                        "\n".join(r["steps"]), r["category"], r["thermal"],
                        ",".join(r.get("seasons", [])), ",".join(r.get("tags", [])),
                        r.get("servings", 3), r.get("minutes"),
                    ),
                )
