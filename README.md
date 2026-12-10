# Schnell-Bot (Sniper) – Testmodus

Sucht ganz neue (0–10 min) Solana-Meme-Coins über DEX Screener, prüft sie mit RugCheck und handelt **nur zum Schein**.
Steuerung über Telegram. Kein Private Key, kein echtes Geld.

## Einrichtung auf Railway

1. **Telegram-Bot anlegen:** In Telegram `@BotFather` öffnen → `/newbot` → Namen vergeben → Token kopieren.
2. **GitHub:** Neues privates Repository anlegen und alle Dateien aus diesem Ordner hochladen.
3. **Railway:** railway.com → *New Project* → *Deploy from GitHub repo* → Repository wählen.
4. **Variablen** (im Service unter *Variables*):
   - `TELEGRAM_TOKEN` = Token vom BotFather
5. Deployen, dann dem Bot in Telegram `/start` schreiben. Er antwortet mit deiner Chat-ID.
6. Variable `TELEGRAM_CHAT_ID` = diese Zahl eintragen. Railway startet neu, und der Bot legt los.
7. *Optional, empfohlen:* Im Service ein **Volume** mit dem Pfad `/data` anlegen und die Variable `DATA_DIR=/data` setzen.
   Sonst gehen Testtrades und Einstellungen bei jedem Neustart verloren.

## Befehle

| Befehl | Funktion |
|---|---|
| /status | Guthaben, Ergebnis, Trefferquote |
| /positionen | offene Test-Positionen |
| /verlauf | letzte 10 Trades |
| /einstellungen | alle Regeln |
| /set name wert | Regel ändern, z. B. `/set stop_loss_pct 20` |
| /verkaufen SYMBOL | Position manuell schließen |
| /pause, /weiter | Suche stoppen/starten |
| /reset ja | Testkonto zurücksetzen |

## Hinweise

- DEX Screener zeigt über die kostenlose Schnittstelle nur neue Token **mit Profil oder Boost**.
  Für diese Profile haben die Entwickler bezahlt. Das filtert viel Müll heraus, du bist aber nicht der Allererste.
- Simulierte Kosten: 3 % Slippage und 1 % Gebühren pro Seite. Beides ist über /set änderbar.
- Echtes Trading (Jupiter + Bot-Wallet) ist bewusst noch nicht eingebaut. Es kommt erst, wenn der Test gut aussieht.
