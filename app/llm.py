"""Anbindung an einen lokalen LLM-Server mit OpenAI-kompatibler API (z. B. Qwen über Ollama/vLLM)."""
import json
import os
import re
from html.parser import HTMLParser

import httpx

BASE_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
MODEL = os.environ.get("LLM_MODEL", "qwen3")
API_KEY = os.environ.get("LLM_API_KEY", "")
TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "180"))


class LLMError(Exception):
    pass


def enabled() -> bool:
    return bool(BASE_URL)


RECIPE_SCHEMA = (
    '{"name": str, "description": str (1 Satz), "ingredients": [str, je Zeile Menge + Zutat], '
    '"steps": [str], "category": eine von "Suppe","Eintopf","Curry","Pfanne","Ofen","Reis","Nudeln",'
    '"Ei","Hauptgericht", "thermal": eine von "warm","neutral","kühl" (TCM-Wirkung), '
    '"seasons": Liste aus "frühling","sommer","herbst","winter" (leer = ganzjährig), '
    '"minutes": int, "tags": [str]}'
)


def diet_rules(exclusions) -> str:
    lines = ["Vegetarische Küche für 3 Portionen, deutschsprachig, alltagstauglich."]
    for ex in exclusions:
        kind = {"verboten": "NIEMALS verwenden", "warnung": "möglichst vermeiden",
                "mag_nicht": "nicht verwenden (mag keiner)"}.get(ex["level"], "vermeiden")
        extra = f" (erlaubt: {ex['exceptions']})" if ex["exceptions"] else ""
        note = f" Hinweis: {ex['note']}" if ex["note"] else ""
        lines.append(f"- {ex['name']}: {kind}. Stichworte: {ex['keywords']}{extra}.{note}")
    lines.append("Bevorzugt warme, gekochte Gerichte (Suppen, Eintöpfe, Currys) im Sinne der TCM, "
                 "aber nicht dogmatisch. Pflanzenmilch statt Kuhmilch, Dinkel statt Weizen.")
    return "\n".join(lines)


def _chat(system: str, user: str) -> str:
    if not enabled():
        raise LLMError("Kein KI-Server konfiguriert (LLM_BASE_URL fehlt).")
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.6,
    }
    try:
        resp = httpx.post(f"{BASE_URL}/chat/completions", json=payload, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"] or ""
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise LLMError(f"KI-Server nicht erreichbar oder Antwort fehlerhaft: {exc}") from exc
    return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()


def _parse_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError("Die KI hat kein gültiges JSON geliefert. Bitte nochmal versuchen.")


def _normalize(r: dict) -> dict:
    def as_list(v):
        if isinstance(v, str):
            return [s.strip() for s in v.splitlines() if s.strip()]
        return [str(s).strip() for s in (v or []) if str(s).strip()]

    thermal = str(r.get("thermal", "neutral")).lower()
    try:
        minutes = int(r.get("minutes")) if r.get("minutes") else None
    except (TypeError, ValueError):
        minutes = None
    return {
        "name": str(r.get("name", "")).strip() or "Neues Rezept",
        "description": str(r.get("description", "")).strip(),
        "ingredients": as_list(r.get("ingredients")),
        "steps": as_list(r.get("steps")),
        "category": str(r.get("category", "Hauptgericht")).strip() or "Hauptgericht",
        "thermal": thermal if thermal in ("warm", "neutral", "kühl") else "neutral",
        "seasons": [s for s in as_list(r.get("seasons")) if s.lower() in ("frühling", "sommer", "herbst", "winter")],
        "minutes": minutes,
        "tags": as_list(r.get("tags")),
    }


def recipe_from_text(text: str, exclusions) -> dict:
    system = ("Du extrahierst Rezepte in strukturiertes JSON. Antworte NUR mit JSON nach diesem Schema: "
              + RECIPE_SCHEMA + "\nRechne Mengen auf 3 Portionen um. Übernimm die Zutaten wie im Original, "
              "auch wenn sie gegen Regeln verstoßen; die App warnt selbst.")
    return _normalize(_parse_json(_chat(system, text[:12000])))


def ideas(wish: str, exclusions, season: str, count: int = 3) -> list[dict]:
    system = (f"Du bist ein Kochassistent. Regeln:\n{diet_rules(exclusions)}\nAktuelle Jahreszeit: {season}.\n"
              f"Antworte NUR mit einer JSON-Liste von {count} Rezepten, jedes nach diesem Schema: {RECIPE_SCHEMA}")
    data = _parse_json(_chat(system, wish or "Schlag mir passende Gerichte vor."))
    if isinstance(data, dict):
        data = data.get("recipes") or data.get("rezepte") or [data]
    return [_normalize(r) for r in data if isinstance(r, dict)][:count]


def adapt_recipe(recipe: dict, problems: list[str], exclusions) -> dict:
    system = (f"Du passt Rezepte an. Regeln:\n{diet_rules(exclusions)}\n"
              f"Antworte NUR mit dem angepassten Rezept als JSON nach diesem Schema: {RECIPE_SCHEMA}")
    user = ("Ersetze die problematischen Zutaten durch passende Alternativen und passe die Schritte an. "
            "Wenn der Name eine ersetzte Zutat nennt, passe auch den Namen an.\n"
            f"Probleme: {', '.join(problems)}\nRezept:\n{json.dumps(recipe, ensure_ascii=False)}")
    return _normalize(_parse_json(_chat(system, user)))


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer", "header", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "footer", "header", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def fetch_url_text(url: str) -> str:
    if not re.match(r"^https?://", url):
        raise LLMError("Bitte eine Adresse mit http:// oder https:// angeben.")
    try:
        resp = httpx.get(url, timeout=20, follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (Essensplaner)"})
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise LLMError(f"Seite konnte nicht geladen werden: {exc}") from exc
    # JSON-LD-Rezepte (schema.org/Recipe) sind am zuverlässigsten
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', resp.text, re.S | re.I):
        if '"Recipe"' in block or "'Recipe'" in block:
            return block[:12000]
    parser = _TextExtractor()
    parser.feed(resp.text)
    return "\n".join(parser.parts)[:12000]
