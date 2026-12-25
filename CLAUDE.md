# Wordfinder

Internet-Monitor als einzelner Container: FastAPI + SQLite + asyncio-Zeitplan. Zielumgebung ist ein
kleiner Linux-Server mit Docker (amd64 und arm64).

## Prüfen
- `uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest -q`
- `docker compose up -d --build --wait`

## Aufbau
- `engine.py`: `Store` = Abläufe auf der Datenbank ohne Netzwerk, `Engine` = Zeitplan und Abrufe
- `net.py`: einziger Weg nach außen für Quellen (SSRF-Schutz, robots.txt, Limits). Nie daran vorbei abrufen.
- `extract.py`: Feed, HTML und GDELT zu `Entry`; `matching.py`: Suchausdrücke; `mail.py`: Versand
- `web.py` + `templates/`: Oberfläche. Neue Routen gehören in den Router `r` (Anmeldung und CSRF).
- `db.py`: Schema über `MIGRATIONS`; nur anhängen, bestehende Einträge nie ändern.

## Regeln
- Oberfläche, Meldungen, Kommentare und Doku auf Deutsch; Bezeichner im Code auf Englisch.
- Begriffe, Quellen und Abstände bleiben zur Laufzeit änderbar, ohne neuen Build.
- Genau ein Prozess: Zeitplan, Anmeldesperre und Host-Abstände liegen im Speicher.
- Container bleibt ohne Root, schreibgeschützt und ohne Capabilities. Keine `latest`-Tags, keine
  Geheimnisse im Image oder Repository.
- Neue Quellen nur, wenn deren Nutzungsbedingungen automatisches Abrufen und Speichern erlauben.
- Die CSP verbietet Inline-Skripte und Inline-Styles.
