# Sicherheit

## Lücke melden

Bitte melde Sicherheitslücken **nicht** als öffentliches Issue, sondern
vertraulich über
[„Report a vulnerability“](https://github.com/Christians-Shop/ha-hausmeter-connect/security/advisories/new)
in diesem Repository. Beschreibe, was betroffen ist und wie es sich nachstellen
lässt. Du bekommst innerhalb von sieben Tagen eine Rückmeldung.
Alternativ per E-Mail an security@christians-shop.de.

Betrifft die Lücke HausMeter selbst und nicht diese Integration, melde sie
trotzdem hier; wir geben sie weiter.

## Unterstützte Versionen

Sicherheitskorrekturen gibt es für die jeweils neueste Version.

## Was die Integration speichert und überträgt

Home Assistant speichert im Eintrag die Zugangsdaten, die HausMeter bei der
Kopplung ausgibt. Sie gelten nur für diese Installation und erlauben keine
Anmeldung an deinem Konto. Bei einem Ausfall liegen Messwerte zusätzlich in
`.storage/hausmeter_connect.db`. Beides ist Teil deiner Home-Assistant-Backups.

Übertragen wird nur verschlüsselt (TLS) mit geprüftem Zertifikat, und nur Werte
von Geräten, die du in Home Assistant gewählt und in HausMeter zugelassen hast.
Namen, Hersteller, Modell und Seriennummer gewählter Geräte gehen schon mit der
Auswahl an HausMeter, damit du sie dort erkennst und zulassen kannst.
