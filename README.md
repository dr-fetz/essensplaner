# Essensplaner

Web-App für euren Essensplan: eigene Rezepte sammeln, Favoriten markieren, einen flexiblen Wochenplan erzeugen und daraus die Einkaufsliste übernehmen. Läuft auf dem Homeserver, ohne Anmeldung, und lässt sich auf Android und iPhone als Icon auf den Startbildschirm legen.

## Funktionen

- **Wochenplan:** ein warmes Hauptgericht pro Tag, immer für 3 Portionen. Favoriten kommen öfter dran, lange nicht Gekochtes wieder nach vorn, dazu passend zur Jahreszeit und mit leichtem TCM-Einschlag (im Winter mehr wärmende Gerichte).
- **Flexibel:** „Heute Reste“ oder „Heute aussetzen“ schiebt das Gericht und alle folgenden Tage um einen Tag nach hinten. Tage lassen sich tauschen, streichen oder mit einem anderen Gericht belegen.
- **Rezepte:** 22 vegetarische Startrezepte, alle passend zur Ausschlussliste. Eigene Rezepte anlegen, bearbeiten, mit Tags, Saison und TCM-Wirkung (warm, neutral, kühl) versehen. Herz-Symbol = Favorit.
- **Ausschlussliste:** in der App frei bearbeitbar. Drei Stufen: „Tabu“ und „Mag keiner“ kommen nie in den automatischen Plan, „Nur zur Not“ zeigt nur einen Hinweis. Ausnahmen verhindern Fehlalarme, zum Beispiel ist „Dinkelmehl“ trotz „mehl“ in Ordnung.
- **Einkaufsliste:** übernimmt die Zutaten der nächsten 2 bis 7 Tage, ihr hakt gemeinsam ab. Die Liste aktualisiert sich alle 15 Sekunden auf beiden Handys.
- **Was habe ich da?** Vorhandene Zutaten eingeben (mit Komma oder Leerzeichen), die App zeigt die passenden Rezepte, die besten zuerst, und was jeweils noch fehlt. Salz, Öl, Gewürze, Brühe, Zwiebeln und Knoblauch zählen als vorhanden. Mit KI gibt es zusätzlich neue Ideen aus genau diesen Zutaten.
- **denn's-Angebote:** Die App holt etwa zweimal am Tag die Wochenangebote eures Markts und gleicht sie ohne KI mit euren Rezepten ab. Im Wochenplan steht ein Angebots-Hinweis an passenden Gerichten, unter „Ideen“ › „Angebote“ seht ihr alle Treffer und den Link zur Angebotsseite. Was gegen die Ausschlussliste verstößt, wird ausgeblendet. Ist die Seite nicht erreichbar, bleibt der letzte Stand stehen.
- **KI (optional):** Gerichte vorschlagen lassen („Was koche ich mit Kürbis und Linsen?“), Rezepte aus einem Link oder Text übernehmen, unpassende Rezepte umschreiben lassen. Jeder KI-Vorschlag wird zusätzlich gegen die Ausschlussliste geprüft.

## Installation auf dem Linux-Homeserver

Voraussetzung: Docker mit Compose-Plugin (`docker compose version` sollte eine Version zeigen).

```bash
# 1. Ordner auf den Server kopieren (z. B. per scp) und hineinwechseln
cd essensplaner

# 2. Konfiguration anlegen
cp .env.example .env

# 3. Bauen und starten
docker compose up -d --build
```

Danach ist die App im Heim-WLAN unter `http://<IP-des-Servers>:8080` erreichbar. Die IP findest du auf dem Server mit `hostname -I`.

Die Daten liegen in `./data/essensplaner.db`. Für ein Backup reicht es, diese Datei zu kopieren.

**Aktualisieren:** im Ordner `git pull` ausführen (oder neue Dateien drüberkopieren und den Ordner `data` behalten), danach `docker compose up -d --build`. Die Daten bleiben erhalten.

**Anderer denn's-Markt:** in `.env` die Zeile `DENNS_MARKT=` anpassen. Der Wert ist der Teil der Angebots-Adresse zwischen `biomarkt.de/` und `/angebote`.

**Anderer Port:** in `docker-compose.yml` die Zeile `"8080:8000"` anpassen, zum Beispiel `"9000:8000"`.

## Auf dem Handy als App ablegen

- **iPhone (Safari):** Seite öffnen, Teilen-Symbol, „Zum Home-Bildschirm“.
- **Android (Chrome):** Seite öffnen, Menü mit den drei Punkten, „Zum Startbildschirm hinzufügen“.

Die App öffnet sich dann im Vollbild ohne Browserleiste. Hinweis: Ohne HTTPS gibt es keinen Offline-Modus, die App braucht also das Heim-WLAN. Für den Alltag spielt das keine Rolle.

## KI-Server anbinden (Qwen)

In `.env` eintragen und neu starten (`docker compose up -d`):

```env
LLM_BASE_URL=http://192.168.1.50:11434/v1   # Ollama-Beispiel, Adresse anpassen
LLM_MODEL=qwen3                             # Modellname wie auf dem Server
```

Die Adresse muss auf `/v1` enden (OpenAI-kompatible API). Den Modellnamen zeigt bei Ollama der Befehl `ollama list`. Läuft der KI-Server auf demselben Rechner wie Docker, funktioniert `localhost` im Container nicht. Nimm dann die LAN-IP des Servers.

Ohne Eintrag läuft die App ganz normal, nur der Bereich „Ideen“ ist dann gesperrt.

## Entwicklung ohne Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload          # http://localhost:8000
pytest                                 # Tests
```

Technik: Python 3.13, FastAPI, SQLite, Jinja2-Templates mit htmx (lokal eingebunden, kein CDN nötig).
