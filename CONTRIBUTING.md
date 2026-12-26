# Mitmachen

Danke für dein Interesse an HausMeter. Fehlerberichte, Ideen und Pull Requests
sind willkommen.

## Fehler und Ideen

Nutze die Vorlagen unter
[Issues](https://github.com/Christians-Shop/ha-hausmeter-connect/issues/new/choose).
Bei Fehlern helfen die Diagnosedaten und das Debug-Protokoll (siehe README,
„Fehler melden“).

## Entwicklungsumgebung

Python 3.14 und [uv](https://docs.astral.sh/uv/):

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
```

Vor jedem Pull Request:

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy --strict custom_components
.venv/bin/pytest -q --cov=custom_components.hausmeter_connect --cov-report=term-missing
```

hassfest lokal:

```bash
docker run --rm -v "$PWD":/github/workspace ghcr.io/home-assistant/hassfest
```

## Tests

Die Tests laufen gegen eine nachgestellte Cloud (`tests/cloud.py`): einen echten
HTTP-Server für die Kopplung und einen kleinen MQTT-Broker, beide auf
127.0.0.1. Die Abdeckung soll über 95 % bleiben. Echte Seriennummern, Zugangsdaten
und Zählernummern gehören nicht ins Repository.

`tests/fixtures/messages.json` hält fest, wie die Nachrichten an HausMeter
aussehen. Änderungen daran sind Änderungen an der Schnittstelle.

## Regeln für Änderungen

- Texte für Nutzer auf Deutsch in du-Anrede, Bezeichner im Code auf Englisch.
- Übersetzungen in `translations/de.json` und `en.json` pflegen, beide mit
  denselben Schlüsseln.
- Wie Installations-ID, Geräte- und Sensorschlüssel entstehen, nie ändern: Daran
  hängt der Verlauf in HausMeter.
- `protocol.py`, `pairing.py`, `buffer.py` und `cloud.py` hängen nicht an Home
  Assistant.
- Werte nie schätzen, wiederholen oder durch null ersetzen.
- Ein Pull Request je Thema, klein halten.

## Verhalten

Wir gehen freundlich und respektvoll miteinander um, nach dem
[Contributor Covenant](https://www.contributor-covenant.org/de/version/2/1/code_of_conduct/).
Verstöße bitte vertraulich an den Verantwortlichen melden (siehe SECURITY.md).

Mit einem Beitrag stimmst du zu, dass er unter der Lizenz des Projekts
(Apache-2.0) steht.
