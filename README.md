<img src="https://raw.githubusercontent.com/Christians-Shop/ha-hausmeter-connect/main/custom_components/hausmeter_connect/brand/icon@2x.png" alt="HausMeter-Logo" width="112" align="right">

# HausMeter Connect für Home Assistant

[![Validate](https://img.shields.io/github/actions/workflow/status/Christians-Shop/ha-hausmeter-connect/validate.yml?branch=main&label=Validate&logo=github)](https://github.com/Christians-Shop/ha-hausmeter-connect/actions/workflows/validate.yml)
[![Tests](https://img.shields.io/github/actions/workflow/status/Christians-Shop/ha-hausmeter-connect/tests.yml?branch=main&label=Tests&logo=github)](https://github.com/Christians-Shop/ha-hausmeter-connect/actions/workflows/tests.yml)

**HausMeter Connect** bringt deine Zähler aus Home Assistant in die
[HausMeter Cloud](https://app.hausmeter.de): Stromzähler, Gaszähler,
Zwischenstecker, Wechselrichter, Wallboxen und alles andere, was Home Assistant
als Energie, Gas, Leistung, Spannung oder Strom kennt. Du wählst aus, was
HausMeter bekommt.

**Nicht verwechseln:** [HausMeter](https://github.com/Christians-Shop/ha-hausmeter)
holt die Werte der HausMeter-Leseköpfe *in* Home Assistant. HausMeter Connect
geht den umgekehrten Weg, von Home Assistant in die Cloud.

## Anwendungsfälle

- **Verbrauch langfristig festhalten**, unabhängig von der Datenbank deines Home
  Assistant.
- **Geräte neben dem Hauszähler sehen:** Was brauchen Wärmepumpe, Wallbox oder
  Büro am Gesamtverbrauch?
- **Zähler nutzen, die HausMeter nicht direkt lesen kann**, etwa über Zigbee,
  Modbus oder den Dienst eines Herstellers.

## Voraussetzungen

1. Home Assistant **2026.10** oder neuer.
2. Ein HausMeter-Konto mit einer Anlage, an der ein gekaufter HausMeter-Lesekopf
   verbunden ist. Mit einem erweiterten Konto geht es auch ohne Lesekopf.
3. An der Anlage ist noch kein anderes Home Assistant gekoppelt. Ein HausMeter
   Gateway darf daneben laufen.
4. Internetzugang, ausgehend zu `app.hausmeter.de` (HTTPS) und zum Port 8883
   (MQTT mit TLS). In deinem Router musst du nichts freigeben.

## Unterstützte Sensoren

| Geräteklasse | Zustandsklasse | Rolle in HausMeter |
|---|---|---|
| Energie | `total`, `total_increasing` | Strom: Bezug (gesamt, Tarif 1, Tarif 2), Einspeisung gesamt. Wärme: Wärmemenge. PV-Ertrag, geladen, entladen, Netzseite |
| Gas | `total`, `total_increasing` | Zählerstand eines Gaszählers, in m³, l, ft³ oder CCF |
| Leistung | `measurement` | Strom: Gesamt, Phase L1, L2, L3. Wärme: Wärmeleistung. PV, Batterie, Netzseite |
| Ladezustand (Batterie) | `measurement` | Ladezustand eines Speichers oder Wechselrichters |
| Spannung | `measurement` | Phase L1, L2, L3 |
| Strom | `measurement` | Phase L1, L2, L3 |

Einheiten rechnet die Integration selbst um. Der Sensor braucht eine **eindeutige
Kennung** (`unique_id`). Sensoren aus Integrationen haben sie, bei selbst
geschriebenen Vorlagen trägst du sie nach.

**Nicht unterstützt:** Temperatur, Wasser, Gas in kWh und Sensoren, die nur
Text liefern.

### evcc

Mit der Integration
[evcc Solar Charging](https://github.com/marq24/ha-evcc) sind Ladeleistung und
Zählerstand der Wallbox normale Sensoren und lassen sich auswählen. Lademodus und
Ladeziel lassen sich über HausMeter Connect nicht ändern.

## Installation

Einmalig über den Home-Assistant-Marketplace. Solange HausMeter Connect nicht im
Katalog steht, bindet dieser Knopf das Repository ein:

[![HausMeter Connect im Marketplace öffnen](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Christians-Shop&repository=ha-hausmeter-connect&category=integration)

Danach **Installieren** und Home Assistant neu starten.

<details>
<summary>Ohne Marketplace installieren</summary>

Den Ordner `custom_components/hausmeter_connect` aus dem neuesten Release nach
`config/custom_components/hausmeter_connect` kopieren und Home Assistant neu
starten. Updates musst du dann selbst einspielen.

</details>

## Einrichtung

[![HausMeter Connect hinzufügen](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=hausmeter_connect)

1. *Einstellungen → Geräte & Dienste → Integration hinzufügen → HausMeter
   Connect*.
2. Home Assistant zeigt einen **Code** und einen Link. Öffne den Link, melde dich
   in HausMeter an und gib die Installation für deine Anlage frei. Der Code gilt
   15 Minuten.
3. Füge in Home Assistant deine Zähler hinzu, einen nach dem anderen.
4. **Lass jeden Zähler in HausMeter zu**, unter *Zähler & Geräte*. Erst dann gehen
   Werte hinaus.
5. Nach ein bis zwei Minuten schlägt HausMeter dort den Zähler vor. Bestätige mit
   **Zähler anlegen**.

### Zähler hinzufügen und bearbeiten

Unter *Einstellungen → Geräte & Dienste → HausMeter Connect* steht jeder Zähler
einzeln. Mit **Zähler hinzufügen** kommt einer dazu, bearbeiten und entfernen
kannst du ihn jederzeit in der Liste.

1. **Gerät wählen**, oder mit einem **eigenen Namen** selbst eines anlegen. Das ist
   richtig, wenn es in Home Assistant kein passendes Gerät gibt, etwa bei selbst
   angelegten Vorlagen, oder wenn die Werte auf mehrere Geräte verteilt sind.
   Kanäle, die Home Assistant als eigenes Gerät führt, wählst du einzeln.
2. **Typ in HausMeter wählen:** Stromzähler, Wärmemengenzähler, Gaszähler,
   Wechselrichter oder Speicher. Home Assistant unterscheidet das nicht immer.
   HausMeter übernimmt den Typ, wenn du das Gerät dort zulässt.
3. **Entitäten zuordnen:** Für jeden Wert in HausMeter wählst du die passende
   Entität. Bei einem Gerät stehen dessen Sensoren zur Wahl, bei einem eigenen Namen
   alle passenden mit eindeutiger Kennung (`unique_id`). Eine Entität, die schon zu
   einem anderen Zähler gehört, lehnt der Dialog dann ab. Was leer bleibt, wird
   nicht gesendet, auch später hinzukommende Sensoren nicht. HausMeter Connect rät
   nicht; nur wenn du einen HausMeter-Lesekopf als Gerät wählst, ist die Zuordnung
   schon eingetragen. Steht bei einem Gerät die Nummer deines Zählers in einer
   Entität, kannst du sie als **Zählernummer** mitgeben.

### Gaszähler

- Wähle den Sensor mit dem **Zählerstand**. Der Dialog zeigt neben jedem Gassensor
  seinen aktuellen Wert. Richtig ist der, der mit der Anzeige am Zähler übereinstimmt.
- In **kWh** rechnet HausMeter selbst um. Einen Sensor, der Gas schon in kWh meldet,
  bietet der Dialog deshalb nicht als Gaszähler an.
- Fehlt dein Sensor, prüfe in Home Assistant Geräteklasse (`gas`), Zustandsklasse
  (`total_increasing`) und Einheit, bei selbst angelegten Vorlagen in deren
  Einstellungen.

### Wechselrichter und Speicher

- Ein **Wechselrichter** hat bis zu drei Teile: PV-Eingang, Batterie und Netzseite.
  Ordne nur zu, was dein Gerät hat. Ein Wechselrichter mit Batterie bleibt ein
  Wechselrichter.
- Ein **Speicher** ist eine Batterie, die in Home Assistant ein eigenes Gerät ist.
- **Vorzeichen:** Hersteller melden Leistung verschieden. Bei Batterie und Netzseite
  gibst du deshalb an, was ein positiver Wert bedeutet. Stehen Laden und Entladen in
  zwei Sensoren, wählst du beide. Die PV-Leistung muss bei Erzeugung positiv sein.
- Sind die Werte in Home Assistant auf mehrere Geräte verteilt, lege den Zähler mit
  einem eigenen Namen an.

> [!IMPORTANT]
> Gib einen **Zählerstand** nur bei fortlaufenden Werten an, nicht
> bei Sensoren wie „Verbrauch heute“, die auf null springen. Eine falsche Angabe
> lässt sich für schon gesendete Werte nicht mehr berichtigen.

## Funktionen

Die Integration legt ein Gerät **HausMeter Connect** mit Diagnose-Sensoren an:

- **Verbindung:** *Verbunden*, *Verbunden, HausMeter nimmt gerade nichts an* oder
  *Getrennt*.
- **Zugelassene Geräte:** wie viele deiner Zähler in HausMeter
  zugelassen sind.
- **Zuletzt gesendet** und **Gepufferte Messungen**, beide standardmäßig
  deaktiviert.

Aktionen stellt sie nicht bereit.

## Aktualisierung der Daten

- Alle **60 Sekunden** gehen die aktuellen Werte der zugelassenen Geräte hinaus.
- Ist HausMeter nicht erreichbar, puffert Home Assistant bis zu **7 Tage**, auch
  über einen Neustart, und liefert mit den echten Messzeiten nach.
- Ein Sensor ohne Wert ergibt eine **Lücke**. Es wird nichts wiederholt, geschätzt
  oder durch null ersetzt.
- Steht ein Zähler still, geht sein Stand unverändert weiter hinaus: nichts verbraucht
  ist keine Lücke.
- Ein Zählerstand von null wird nicht gesendet, ein gefallener erst, wenn er sich
  dreimal bestätigt hat.

## Beispiel: Nachricht bei längerem Ausfall

```yaml
alias: HausMeter ist nicht erreichbar
triggers:
  - trigger: state
    entity_id: sensor.hausmeter_connect_verbindung
    to: disconnected
    for:
      hours: 6
actions:
  - action: notify.send_message
    target:
      entity_id: notify.mein_handy
    data:
      title: HausMeter
      message: Seit sechs Stunden keine Verbindung. Werte werden gepuffert.
mode: single
```

## Bekannte Grenzen

- Je HausMeter-Anlage ein HausMeter Connect, daneben höchstens ein HausMeter Gateway.
- Höchstens 256 Geräte und 128 Sensoren je Gerät.
- **Doppelte Zählung:** Wähle keine Geräte, die HausMeter schon auf anderem Weg
  bekommt, zum Beispiel einen Lesekopf, der selbst mit der Cloud verbunden ist, oder
  ein Gerät, das schon das HausMeter Gateway liest.
- Entfernst du ein Gerät aus Home Assistant und fügst es wieder hinzu, kann es für
  HausMeter ein neues Gerät sein. Umbenennen ist unbedenklich.
- Löschst du einen Zähler mit eigenem Namen und legst ihn wieder an, ist er für
  HausMeter immer ein neues Gerät. Bearbeite ihn stattdessen.
- Ein aus einem Backup kopiertes zweites Home Assistant meldet sich mit derselben
  Kennung. Entferne HausMeter Connect dort.

## Fehlersuche

<details>
<summary><b>In HausMeter kommen keine Werte an</b></summary>

1. Steht **Verbindung** auf *Verbunden*?
2. Ist **Zugelassene Geräte** größer als null? Wenn nicht, lass die Geräte in
   HausMeter zu.
3. Hat der Sensor in Home Assistant gerade einen Zahlenwert größer als null?

Nach dem Zulassen kann es zwei Minuten dauern.

</details>

<details>
<summary><b>Der Wert kommt an, ist aber kein Zähler</b></summary>

Ein Wert ist nicht oder falsch zugeordnet. Bearbeite den Zähler und prüfe die
Zuordnung.
Fehlt der Sensor in dieser Liste, hat er keine passende Zustandsklasse, siehe
[Unterstützte Sensoren](#unterstützte-sensoren).

</details>

<details>
<summary><b>„HausMeter hat die Anfrage nicht angenommen“ oder keine Freigabe möglich</b></summary>

Beim Eingeben des Codes sagt HausMeter, warum sich die Installation nicht
freigeben lässt. Häufig ist an der Anlage schon ein anderes Home Assistant
gekoppelt oder noch kein Lesekopf verbunden.

Willst du dieselbe Installation neu koppeln, entferne sie zuerst in HausMeter von
der Anlage.

</details>

<details>
<summary><b>„Erneut authentifizieren“</b></summary>

HausMeter lehnt die Zugangsdaten seit über einer Stunde ab, meist weil die
Installation dort entfernt wurde. Koppeln wie bei der Einrichtung; die Auswahl
bleibt erhalten.

</details>

<details>
<summary><b>Reparaturhinweis „Für HausMeter gewählte Zähler fehlen“</b></summary>

Ein gewähltes Gerät oder ein Sensor wurde aus Home Assistant entfernt. Öffne
HausMeter Connect und bearbeite oder entferne den genannten Zähler.

</details>

### Fehler melden

Lege ein [Issue](https://github.com/Christians-Shop/ha-hausmeter-connect/issues)
an und hänge die **Diagnosedaten** an: *Geräte & Dienste → HausMeter Connect → ⋮ →
Diagnose herunterladen*. Sie enthalten weder Zugangsdaten noch Namen.

## Datenschutz

Mit der Auswahl gehen Name, Hersteller, Modell und Seriennummer des Geräts und die
Namen seiner Sensoren an HausMeter, damit du es dort erkennst. Messwerte und die
Zählernummer, falls du eine zugeordnet hast, folgen erst nach deiner Zulassung.
Nicht gewählte Geräte erfährt HausMeter nicht. Die Zugangsdaten sind Teil deiner Home-Assistant-Backups.

## Entfernen

1. *Einstellungen → Geräte & Dienste → HausMeter Connect → ⋮ → Löschen*. Dabei
   werden Zugangsdaten und Puffer gelöscht.
2. In HausMeter die Installation von der Anlage entfernen, damit dort wieder eine
   andere gekoppelt werden kann. Bereits gesendete Werte bleiben erhalten.
3. Im Marketplace HausMeter Connect deinstallieren und Home Assistant neu starten.

## Mitmachen

Fehlerberichte, Ideen und Pull Requests sind willkommen, siehe
[CONTRIBUTING.md](CONTRIBUTING.md). Sicherheitslücken bitte vertraulich melden,
siehe [SECURITY.md](SECURITY.md).

HausMeter ist eine Marke von Christians Technikshop. Der Quelltext steht unter der
[Apache-Lizenz 2.0](LICENSE).
