# Wordfinder

Wordfinder durchsucht dauerhaft öffentliche Internetquellen nach deinen Suchbegriffen und meldet
Auffälligkeiten. Alles wird in der Weboberfläche eingestellt: Begriffe, Quellen, Abstand und
Benachrichtigung lassen sich im laufenden Betrieb ändern.

**Suchlauf:** eigene Begriffe, Quellen, Abstand (15 Minuten bis wöchentlich) und Benachrichtigung
(nur Oberfläche, E-Mail sofort oder einmal täglich).

**Quellen:**

| Art | Was sie leistet |
| --- | --- |
| Nachrichtensuche (GDELT) | Weltweite Nachrichten im Volltext, je Quelle eine Sprache, kostenlos, ohne Anmeldung. Voreingestellt: Deutsch und Englisch. |
| RSS-/Atom-Feed | Alles, was eine Seite als Feed anbietet. Mit `{query}` in der Adresse auch Suchergebnisse. |
| Webseite | Meldet neuen, geänderten und entfernten Text einer Seite. |

**Auffälligkeiten:** ungewöhnlich viele Treffer gegenüber dem eigenen Durchschnitt, Änderungen an
beobachteten Seiten und Quellen, die mehrfach nicht antworten.

**Grenzen:** Das gesamte Internet lässt sich nicht durchsuchen, nur die eingetragenen Quellen.
Inhalte hinter Anmeldungen und Seiten, die ihren Text erst per JavaScript laden, werden nicht gelesen.

## Installation auf einem Linux-Server

Voraussetzung: Docker mit Compose-Plugin. Läuft auf amd64 und arm64 und braucht rund 60 MB RAM im
Leerlauf (Grenze: 384 MB).

```sh
git clone https://github.com/kmehnertnaue/Wordfinder.git
cd Wordfinder
cp .env.example .env && chmod 600 .env
nano .env                       # Passwort setzen, WF_BIND auf die IP des Servers, evtl. SMTP
docker compose up -d --build --wait
```

Danach `http://<WF_BIND>:8080` öffnen, anmelden und den ersten Suchlauf anlegen. Unter „Suchläufe“
lässt sich eine Test-E-Mail senden.

Die Verbindung ist unverschlüsseltes HTTP und nur für das eigene Netz gedacht. Für Zugriff aus dem
Internet gehört ein Reverse Proxy mit HTTPS (z. B. Caddy) oder ein VPN davor; `WF_BIND` bleibt dann
auf `127.0.0.1`, und `WF_TRUSTED_PROXIES` nennt die Adresse, von der der Proxy im Container ankommt.

## Betrieb

```sh
git pull && docker compose up -d --build --wait     # aktualisieren
docker compose logs -f                              # Protokoll
docker compose exec wordfinder python -m sqlite3 /data/wordfinder.db "VACUUM INTO '/data/backup.db'"
docker compose cp wordfinder:/data/backup.db .      # Sicherung herausholen
docker compose exec wordfinder rm /data/backup.db
```

Alle Daten liegen im Volume `wordfinder_data`; `docker compose down -v` löscht sie. Alle Einstellungen
aus `.env` sind in [.env.example](.env.example) beschrieben. Statt `WF_ADMIN_PASSWORD` und
`WF_SMTP_PASSWORD` sind auch Dateien möglich (`WF_ADMIN_PASSWORD_FILE`, `WF_SMTP_PASSWORD_FILE`).

## Gut zu wissen

- Der erste Abruf einer Quelle liefert vorhandene Einträge. Sie sind als „Bestand“ markiert, lösen
  keine E-Mail aus und zählen nicht als Häufung.
- Häufungen werden nach etwa vier Tagen Laufzeit erkannt. Das Ändern von Begriffen oder Quellen
  startet den Vergleich neu.
- Suchdienste kennen kein `*`. Aus `Geotextil*` wird dort die Suche nach `Geotextil`.
- GDELT blickt 72 Stunden zurück und wird deshalb mindestens täglich abgefragt. „A + B“ verlangt
  dort beide Begriffe im selben Satz, und die Begriffe müssen in der Sprache der Quelle stehen.
- `robots.txt`, `Crawl-delay` und `Retry-After` werden beachtet; zwischen zwei Abrufen desselben
  Servers liegen mindestens 2 Sekunden, bei GDELT 10.
- GDELT ist kostenlos und weist Anfragen zeitweise ab. Wordfinder versucht es dann mit wachsendem
  Abstand erneut; als Auffälligkeit erscheint erst ein Ausfall von rund zehn Stunden.
- Interne Netzwerkadressen sind als Ziel gesperrt, auch über Weiterleitungen oder DNS-Tricks. Mit
  `WF_OUTBOUND_PROXY` muss auch der Proxy interne Ziele sperren, denn er löst die Namen selbst auf.
- Die Nutzungsbedingungen einer Quelle prüft das Programm nicht. Google News etwa erlaubt seine
  Feeds nur für private Zwecke; die Brave-Such-API verbietet das Speichern von Ergebnissen.

## Entwicklung

```sh
uv sync
uv run pytest
WF_ADMIN_PASSWORD=nur-zum-entwickeln uv run python -m wordfinder
```
