"""Wochenangebote eines denn's-Biomarkts abrufen und mit den Rezepten abgleichen (ohne KI).

Die Angebotsseite von biomarkt.de ist eine Gatsby-Seite. Ihre Daten liegen als JSON unter
/page-data/<markt>/angebote/page-data.json. Gelesen werden alle Objekte mit Titel und Gültigkeit,
damit kleine Umbauten am Format nicht gleich alles kaputt machen. Fällt der Abruf aus, bleibt der
letzte Stand erhalten und die App läuft normal weiter.
"""
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx

from .db import DATA_DIR

log = logging.getLogger("essensplaner.angebote")

MARKET = os.environ.get("DENNS_MARKT", "dortmund-kaiserstr-93").strip().strip("/")
BASE = "https://www.biomarkt.de"
CACHE_FILE = DATA_DIR / "angebote.json"
MAX_AGE = timedelta(hours=12)
_lock = threading.Lock()


def enabled() -> bool:
    return bool(MARKET)


def page_url() -> str:
    return f"{BASE}/{MARKET}/angebote/"


def data_url() -> str:
    return f"{BASE}/page-data/{MARKET}/angebote/page-data.json"


# ---------------------------------------------------------------- Abruf und Cache

def _iter_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _iter_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_dicts(v)


def _clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("&shy;", "").replace("\u00ad", "")).strip()


def parse(payload: dict, today: date | None = None) -> list[dict]:
    """Zieht die aktuell gültigen Angebote für den Markt aus dem page-data-JSON."""
    today = today or date.today()
    result = payload.get("result", payload) if isinstance(payload, dict) else {}
    market_id = str((result.get("pageContext") or {}).get("marketId") or "")
    seen, offers = set(), []
    for node in _iter_dicts(result.get("data", result)):
        title = _clean(node.get("title"))
        if not title or "validfrom" not in node or node.get("hidden"):
            continue
        try:
            valid_from = date.fromisoformat(str(node.get("validfrom"))[:10])
            valid_to = date.fromisoformat(str(node.get("validto"))[:10])
        except ValueError:
            continue
        if not valid_from <= today <= valid_to:
            continue
        ids = ((node.get("marketIdList") or {}).get("marketIds")) or []
        if market_id and ids and market_id not in map(str, ids):
            continue
        subtitle = _clean(node.get("subtitle"))
        key = node.get("_id") or f"{title}|{subtitle}"
        if key in seen:
            continue
        seen.add(key)
        price, app_only = _clean(node.get("price")), False
        if not price and node.get("priceApp"):
            price, app_only = _clean(node.get("priceApp")), True
        group = ((node.get("articleGroup") or {}).get("productGroup") or {}).get("title") or ""
        offers.append({
            "title": title.lstrip("* ").strip(), "subtitle": subtitle, "price": price, "app_only": app_only,
            "discount": _clean(node.get("pricebanner") or node.get("pricebannerApp")),
            "brand": _clean(node.get("brand")), "group": _clean(group),
            "valid_to": valid_to.isoformat(),
        })
    return offers


def _read_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _write_cache(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    tmp.replace(CACHE_FILE)


def refresh(force: bool = False) -> dict:
    """Lädt die Angebote neu, wenn der Stand älter als 12 Stunden oder von gestern ist."""
    if not enabled():
        return {}
    with _lock:
        cache = _read_cache()
        fetched = cache.get("fetched_at")
        if not force and fetched and cache.get("market") == MARKET:
            ts = datetime.fromisoformat(fetched)
            if datetime.now() - ts < MAX_AGE and ts.date() == date.today():
                return cache
        try:
            resp = httpx.get(data_url(), timeout=20, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0 (Essensplaner)"})
            resp.raise_for_status()
            offers = parse(resp.json())
            if not offers:
                raise ValueError("keine Angebote im erwarteten Format gefunden")
            cache = {"market": MARKET, "fetched_at": datetime.now().isoformat(timespec="seconds"),
                     "offers": offers, "error": None}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Angebote konnten nicht geladen werden: %s", exc)
            cache = {**cache, "error": f"{exc}", "error_at": datetime.now().isoformat(timespec="seconds")}
            if cache.get("market") != MARKET:
                cache["offers"] = []
            # Fehlversuch merken, damit nicht jeder Seitenaufruf erneut lädt
            cache.setdefault("fetched_at", datetime.now().isoformat(timespec="seconds"))
        _write_cache(cache)
        return cache


def current(today: date | None = None) -> dict:
    """Liefert den gespeicherten Stand, abgelaufene Angebote werden ausgeblendet."""
    today = (today or date.today()).isoformat()
    cache = _read_cache()
    offers = [o for o in cache.get("offers", []) if o.get("valid_to", "") >= today]
    return {**cache, "offers": offers}


# ---------------------------------------------------------------- Abgleich

STOPWORDS = {
    "italienische", "italienischer", "französische", "französischer", "spanische", "art", "oder", "und",
    "frische", "frischer", "vegetarische", "vegane", "veganer", "spezialitäten", "ungesüßtes", "glutenfreie",
    "backwaren", "rabatt", "ausgewählte", "produkte", "günstiger", "kasten", "koffeinhaltige", "gemüse",
    "filets", "scheiben", "bio", "regionale", "sorten", "verschiedene", "mit", "ohne", "für", "nur",
    "denns", "auf", "von", "zum", "aus", "alternative", "feinkostsaucen", "cabomar", "drink",
    "griechisches", "griechische", "selection", "ausgewähltes", "biomärkte", "skin", "food", "wilder",
}
# häufige Wortenden für „Rot- oder Weißkohl“ → rotkohl, weißkohl
HEADS = ("kohl", "wein", "brot", "suppe", "nudeln", "käse", "saft", "milch", "mehl", "linsen", "bohnen",
         "salat", "kartoffeln", "möhren", "rüben", "beeren", "äpfel", "birnen", "trauben", "zwiebeln", "pilze")


def _stem(word: str) -> str:
    for suffix in ("en", "n", "e", "s"):
        if len(word) > 5 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def keywords(title: str) -> set[str]:
    text = re.sub(r"[*%0-9„“\"'()®]+", " ", title.lower())
    tokens = [t for t in re.split(r"[\s/,]+", text) if t]
    words: set[str] = set()
    for i, tok in enumerate(tokens):
        if tok.endswith("-") and i + 1 < len(tokens):  # „Rot- oder Weißkohl“
            nxt = next((t for t in tokens[i + 1:] if t not in ("oder", "und")), "")
            head = next((h for h in HEADS if nxt.endswith(h)), None)
            if head:
                words.add(tok[:-1] + head)
            continue
        # Bei „Dinkel-Roggen-Vollkornbrot“ zählt das Grundwort am Ende, nicht „Dinkel“
        parts = [p for p in tok.split("-") if len(p) >= 4 and p not in STOPWORDS and p.rstrip(".") == p]
        if parts:
            words.add(parts[-1])
    return {_stem(w) for w in words}


def _pattern(words: set[str]) -> re.Pattern | None:
    if not words:
        return None
    alts = "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))
    # Treffer am Wortanfang („Fenchelknolle“) oder am Wortende („Basmatireis“), nicht mittendrin („Preiselbeeren“)
    return re.compile(rf"(?:\b(?:{alts})|(?:{alts})(?:e|en|n|s|es|er)?\b)", re.I)


@dataclass
class OfferMatch:
    offer: dict
    recipes: list = field(default_factory=list)


def usable_offers(offers: list[dict], exclusions) -> list[dict]:
    """Angebote, die gegen die Ausschlussliste verstoßen (Tabu/Mag keiner), fallen raus."""
    from .logic import check_text, is_blocked
    return [o for o in offers if not is_blocked(check_text([o["title"]], exclusions))]


def offer_patterns(offers: list[dict]) -> list[tuple[dict, re.Pattern]]:
    return [(o, p) for o in offers if (p := _pattern(keywords(o["title"])))]


def _relevant(lines: list[str]) -> list[str]:
    """Grundzutaten (Öl, Salz, Gewürze …) zählen nicht, sonst wäre z. B. Olivenöl überall „im Angebot“."""
    from .logic import is_pantry_staple
    return [l for l in lines if l.strip() and not is_pantry_staple(l)]


def offers_for_lines(lines: list[str], patterns) -> list[dict]:
    lines = _relevant(lines)
    found = []
    for offer, pat in patterns:
        if any(pat.search(line) for line in lines):
            found.append(offer)
    return found


def match_recipes(offers: list[dict], recipes, exclusions) -> list[OfferMatch]:
    """Welche Angebote kommen in welchen (nicht gesperrten) Rezepten vor?"""
    from .logic import check_recipe, is_blocked
    usable = [r for r in recipes if not is_blocked(check_recipe(r, exclusions))]
    result = []
    for offer, pat in offer_patterns(usable_offers(offers, exclusions)):
        hits = [r for r in usable if any(pat.search(l) for l in _relevant((r["ingredients"] or "").splitlines()))]
        if hits:
            result.append(OfferMatch(offer, hits))
    result.sort(key=lambda m: (-len(m.recipes), m.offer["title"]))
    return result
