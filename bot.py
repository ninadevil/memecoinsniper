"""
Schnell-Bot (Sniper) – TESTMODUS (Paper Trading)
Kauft nur ganz neue Coins (0–10 min), nimmt bei +15 % den Einsatz raus, Rest = Moonbag.

- Findet neue Solana-Token über DEX Screener
- Prüft Markt-Kriterien (Liquidität, Alter, Volumen, Käufe/Verkäufe, FDV)
- Prüft Sicherheit über RugCheck (Mint/Freeze-Rechte, Warnungen, Top-Holder, LP-Lock)
- "Kauft" und "verkauft" nur zum Schein, mit simuliertem Slippage und Gebühren
- Steuerung und Meldungen über Telegram

Es wird KEIN echtes Geld bewegt und KEIN Private Key benötigt.
"""

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import websockets
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
log = logging.getLogger("memebot")

TZ = ZoneInfo("Europe/Berlin")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
STATE_FILE = DATA_DIR / "state.json"

DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz/v1"
PUMPPORTAL_WS = "wss://pumpportal.fun/api/data"
SOL_MINT = "So11111111111111111111111111111111111111112"

RECHECK_SECONDS = 2          # junge Token alle 2 Sekunden neu prüfen
MAX_PAIR_BATCHES_PER_SCAN = 6  # max. 6 DEX-Screener-Abfragen (=180 Token) pro Durchlauf – Limit 300/min
RUGCHECK_RECHECK_SECONDS = 15  # RugCheck pro Coin höchstens alle 15 s fragen
DEX_FEEDS = ("/token-profiles/latest/v1", "/token-boosts/latest/v1", "/community-takeovers/latest/v1")
WATCH_MAX_SECONDS = 30 * 60 # spätestens nach 30 min von der Beobachtungsliste nehmen
REJECT_MEMORY_SECONDS = 24 * 3600

SETTINGS_VERSION = 7  # bei Änderung der Standardwerte hochzählen -> alte gespeicherte Werte werden verworfen

DEFAULT_SETTINGS = {
    # Konto / Risiko
    "trade_size_sol": 1.0,
    "start_balance_sol": 50.0,
    "max_open_positions": 50,
    "max_trades_per_day": 50,
    # Gewinnmitnahme
    # 1 Gewinner gleicht 2 Verlierer aus (inkl. Gebühren/Slippage), Rest = Moonbag:
    "tp_price_pct": 50.0,  # Kurs +50 % über Kaufkurs ...
    "tp_sell_x": 1.25,     # ... dann 1,25x Einsatz entnehmen (Einsatz + ~25 % Gewinn), Rest = Moonbag
    "tp4_moon_x": 5.0,     # Moonbag macht nochmal 5x ...
    "tp4_sell_pct": 90.0,  # ... dann 90 % davon verkaufen, Rest nur noch manuell
    # Schutz (nur vor der Gewinnmitnahme)
    "stop_loss_pct": 5.0,      # Kurs 5 % unter Kaufkurs -> alles verkaufen
    "be_activate_pct": 30.0,   # war der Kurs einmal +30 % ...
    "be_stop_pct": 5.0,        # ... dann spätestens bei Kaufkurs +5 % verkaufen
    "max_hold_min": 0,         # 0 = aus
    # Markt-Filter
    "min_liquidity_usd": 5000.0,
    "min_fdv_usd": 0.0,
    "max_fdv_usd": 0.0,        # 0 = keine Grenze
    "min_age_min": 0,
    "max_age_min": 20,
    "min_volume_h1_usd": 0.0,
    "min_buys_h1": 0,
    "min_buy_sell_ratio": 1.0,  # Käufe müssen immer > Verkäufe sein
    # Quellen
    "use_pumpfun": 1,          # 1 = neue pump.fun-Coins live über PumpPortal, 0 = aus
    "use_dexscreener": 1,      # 1 = neue Coins mit Profil/Boost von DEX Screener
    # Sicherheits-Filter
    "block_danger_risks": 1,   # 1 = Coins mit RugCheck-Gefahren-Warnung ablehnen, 0 = egal
    "min_holders": 25,
    "max_top10_pct": 35.0,
    "min_lp_locked_pct": 50.0,
    # Täglicher Hinweis auf offene Trades (Stunde, deutsche Zeit)
    "daily_report_hour": 9,
    # Simulation
    "slippage_pct": 3.0,
    "fee_pct": 1.0,
    # Takt
    "scan_interval_s": 2,
    "monitor_interval_s": 5,
}

SETTING_LABELS = {
    "trade_size_sol": "Einsatz pro Trade (SOL)",
    "start_balance_sol": "Startguthaben Test (SOL)",
    "max_open_positions": "Max. aktive Positionen (ohne Moonbags)",
    "max_trades_per_day": "Max. Käufe pro Tag",
    "tp_price_pct": "Gewinnmitnahme ab Kurs-Plus (%)",
    "tp_sell_x": "Gewinnmitnahme: entnehmen (x Einsatz)",
    "tp4_moon_x": "Moonbag-Verkauf bei (x)",
    "tp4_sell_pct": "Moonbag-Verkauf: davon (%)",
    "stop_loss_pct": "Stop-Loss: Kurs unter Kaufkurs (%, 0 = aus)",
    "be_activate_pct": "Absicherung aktiv ab Kurs-Plus (%, 0 = aus)",
    "be_stop_pct": "Absicherung verkauft bei Kaufkurs + (%)",
    "max_hold_min": "Max. Haltedauer vor Gewinnmitnahme (min, 0 = aus)",
    "min_liquidity_usd": "Min. Liquidität ($)",
    "min_fdv_usd": "Min. Marktwert/FDV ($)",
    "max_fdv_usd": "Max. Marktwert/FDV ($, 0 = aus)",
    "min_age_min": "Min. Alter (min)",
    "max_age_min": "Max. Alter (min)",
    "min_volume_h1_usd": "Min. Volumen 1h ($)",
    "min_buys_h1": "Min. Käufe 1h",
    "min_buy_sell_ratio": "Min. Verhältnis Käufe/Verkäufe",
    "use_pumpfun": "Quelle pump.fun live (1 = an, 0 = aus)",
    "use_dexscreener": "Quelle DEX Screener (1 = an, 0 = aus)",
    "block_danger_risks": "RugCheck-Gefahren ablehnen (1 = ja, 0 = nein)",
    "min_holders": "Min. Anzahl Holder",
    "max_top10_pct": "Max. Anteil Top-10-Halter (%, 100 = egal)",
    "min_lp_locked_pct": "Min. gesperrte Liquidität (%)",
    "daily_report_hour": "Täglicher Hinweis um (Uhr)",
    "slippage_pct": "Simulierter Slippage (%)",
    "fee_pct": "Simulierte Gebühren (%)",
    "scan_interval_s": "Suche alle (s)",
    "monitor_interval_s": "Kurs-Check alle (s)",
}


# --------------------------------------------------------------------------- Zustand

class State:
    def __init__(self, path: Path):
        self.path = path
        self.settings = dict(DEFAULT_SETTINGS)
        self.paused = False
        self.balance_sol = None
        self.positions = {}
        self.history = []
        self.day = {"date": "", "buys": 0}
        self.watchlist = {}
        self.rejected = {}
        self.bought = {}        # mint -> Kaufzeit; jeder Coin wird nur einmal gekauft
        self.last_report = ""
        self.stats = new_stats()
        self.load()

    def load(self):
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                if data.get("settings_version") == SETTINGS_VERSION:
                    self.settings.update({k: v for k, v in data.get("settings", {}).items() if k in DEFAULT_SETTINGS})
                else:
                    log.info("Neue Standard-Einstellungen (Version %s) – Testkonto wird neu gestartet", SETTINGS_VERSION)
                    data = {}
                self.paused = data.get("paused", False)
                self.balance_sol = data.get("balance_sol")
                self.positions = data.get("positions", {})
                self.history = data.get("history", [])
                self.day = data.get("day", self.day)
                self.watchlist = data.get("watchlist", {})
                self.rejected = data.get("rejected", {})
                self.bought = data.get("bought", {})
                self.last_report = data.get("last_report", "")
                self.stats = data.get("stats") or new_stats()
            except Exception:
                log.exception("Zustand konnte nicht geladen werden – starte neu")
        if self.balance_sol is None:
            self.balance_sol = float(self.settings["start_balance_sol"])

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "settings_version": SETTINGS_VERSION, "settings": self.settings, "paused": self.paused, "balance_sol": self.balance_sol,
            "positions": self.positions, "history": self.history[-500:], "day": self.day,
            "watchlist": self.watchlist, "rejected": self.rejected,
            "bought": self.bought, "last_report": self.last_report, "stats": self.stats,
        }))
        tmp.replace(self.path)

    def buys_today(self) -> int:
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        if self.day.get("date") != today:
            self.day = {"date": today, "buys": 0}
        return self.day["buys"]

    def reset(self):
        self.balance_sol = float(self.settings["start_balance_sol"])
        self.positions, self.history, self.watchlist, self.rejected, self.bought = {}, [], {}, {}, {}
        self.day = {"date": "", "buys": 0}
        self.stats = new_stats()


# --------------------------------------------------------------------------- Datenquellen

async def get_json(client: httpx.AsyncClient, url: str):
    r = await client.get(url, timeout=15)
    r.raise_for_status()
    return r.json()


async def fetch_new_solana_tokens(client, paths=DEX_FEEDS) -> list[str]:
    """Neueste Token mit Profil/Boost/Community-Takeover auf DEX Screener (nur Solana)."""
    mints = {}
    for path in paths:
        try:
            data = await get_json(client, DEX + path)
        except Exception as e:
            log.debug("DEX Screener %s: %s", path, e)
            continue
        if isinstance(data, dict):
            data = [data]
        for item in data or []:
            if isinstance(item, dict) and item.get("chainId") == "solana" and item.get("tokenAddress"):
                mints[item["tokenAddress"]] = True
    return list(mints)


def _liq(p) -> float:
    return float((p.get("liquidity") or {}).get("usd") or 0)


async def fetch_best_pairs(client, mints: list[str]) -> dict:
    """Für jeden Token das Paar mit der höchsten Liquidität."""
    result = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            pairs = await get_json(client, f"{DEX}/tokens/v1/solana/{','.join(chunk)}")
        except Exception as e:
            log.warning("DEX Screener Paare: %s", e)
            continue
        for p in pairs or []:
            mint = (p.get("baseToken") or {}).get("address")
            if mint not in chunk:
                continue
            if mint not in result or _liq(p) > _liq(result[mint]):
                result[mint] = p
    return result


def check_market(p: dict, s: dict, now_ms: float):
    """Gibt (ok, grund, später_nochmal_prüfen) zurück."""
    created = p.get("pairCreatedAt")
    if not created:
        return False, "kein Startzeitpunkt", False
    age = (now_ms - created) / 60000
    if age > s["max_age_min"]:
        return False, f"zu alt ({age:.0f} min)", False
    fdv = float(p.get("fdv") or p.get("marketCap") or 0)
    if s["max_fdv_usd"] and fdv and fdv > s["max_fdv_usd"]:
        return False, f"Marktwert zu hoch (${fdv:,.0f})", False
    if s["min_fdv_usd"] and fdv < s["min_fdv_usd"]:
        return False, f"Marktwert zu niedrig (${fdv:,.0f})", True
    if age < s["min_age_min"]:
        return False, f"zu jung ({age:.0f} min)", True
    liq = _liq(p)
    if liq < s["min_liquidity_usd"]:
        return False, f"Liquidität zu niedrig (${liq:,.0f})", True
    vol = float((p.get("volume") or {}).get("h1") or 0)
    if vol < s["min_volume_h1_usd"]:
        return False, f"Volumen 1h zu niedrig (${vol:,.0f})", True
    tx = (p.get("txns") or {}).get("h1") or {}
    buys, sells = int(tx.get("buys") or 0), int(tx.get("sells") or 0)
    if buys < s["min_buys_h1"]:
        return False, f"zu wenige Käufe ({buys})", True
    ratio = buys / max(sells, 1)
    if buys <= sells or ratio < s["min_buy_sell_ratio"]:
        return False, f"Kauf/Verkauf-Verhältnis {ratio:.2f}", True
    if not float(p.get("priceUsd") or 0):
        return False, "kein Kurs", True
    return True, (f"Alter {age:.0f} min · MC ${fdv:,.0f} · Liq ${liq:,.0f} · "
                  f"Vol1h ${vol:,.0f} · {buys}/{sells} K/V"), False


async def rugcheck(client, mint: str, dex_id: str, s: dict):
    """Gibt (ok, grund, später_nochmal_prüfen) zurück."""
    try:
        r = await get_json(client, f"{RUGCHECK}/tokens/{mint}/report")
    except Exception as e:
        return False, f"RugCheck nicht erreichbar ({e.__class__.__name__})", True
    if r.get("rugged"):
        return False, "bei RugCheck als Rug markiert", False
    if r.get("mintAuthority"):
        return False, "Entwickler kann neue Coins erzeugen (Mint-Rechte)", False
    if r.get("freezeAuthority"):
        return False, "Entwickler kann Konten einfrieren (Freeze-Rechte)", False
    dangers = [x.get("name", "?") for x in r.get("risks") or [] if str(x.get("level", "")).lower() == "danger"]
    if dangers and s.get("block_danger_risks", 1):
        return False, "RugCheck-Gefahr: " + ", ".join(dangers[:3]), False
    known = r.get("knownAccounts") or {}
    holders = [h for h in r.get("topHolders") or []
               if h.get("address") not in known and h.get("owner") not in known]
    top10 = sum(float(h.get("pct") or 0) for h in holders[:10])
    if top10 > s["max_top10_pct"]:
        return False, f"Top-10-Halter besitzen {top10:.0f} %", True
    total_holders = r.get("totalHolders")
    if isinstance(total_holders, (int, float)):
        if total_holders < s["min_holders"]:
            return False, f"nur {int(total_holders)} Holder", True
        holder_info = f"{int(total_holders)} Holder"
    else:
        holder_info = "Holder-Zahl unbekannt"
    lp_info = "Bonding Curve"
    if dex_id != "pumpfun" and s["min_lp_locked_pct"] > 0:
        locked = max([float((m.get("lp") or {}).get("lpLockedPct") or 0) for m in r.get("markets") or []], default=0)
        if locked < s["min_lp_locked_pct"]:
            return False, f"nur {locked:.0f} % der Liquidität gesperrt", False
        lp_info = f"LP {locked:.0f} % gesperrt"
    return True, f"{holder_info} · Top-10 {top10:.0f} % · {lp_info}", False


STAT_CATEGORIES = [
    ("zu alt", "zu alt"), ("zu jung", "zu jung"), ("Marktwert zu hoch", "Marktwert zu hoch"),
    ("Marktwert zu niedrig", "Marktwert zu niedrig"), ("Liquidität zu niedrig", "Liquidität zu niedrig"),
    ("Volumen", "Volumen zu niedrig"), ("wenige Käufe", "zu wenige Käufe"),
    ("Verhältnis", "nicht mehr Käufe als Verkäufe"), ("kein Kurs", "kein Kurs"),
    ("Startzeitpunkt", "kein Startzeitpunkt"), ("Rug markiert", "RugCheck: als Rug markiert"),
    ("Mint-Rechte", "RugCheck: Mint-Rechte"), ("Freeze-Rechte", "RugCheck: Freeze-Rechte"),
    ("RugCheck-Gefahr", "RugCheck: Gefahren-Warnung"), ("Top-10", "RugCheck: Top-10 zu hoch"),
    ("Holder", "RugCheck: zu wenige Holder"), ("gesperrt", "RugCheck: Liquidität nicht gesperrt"),
    ("nicht erreichbar", "RugCheck nicht erreichbar"),
]


def categorize(reason: str) -> str:
    for key, cat in STAT_CATEGORIES:
        if key in reason:
            return cat
    return re.split(r"[\d(]", reason)[0].strip() or "sonstiges"


def new_stats() -> dict:
    return {"since": time.time(), "found": {}, "bought": 0, "rejected": {}, "expired": {}}


def bump(d: dict, key: str, n: int = 1):
    d[key] = d.get(key, 0) + n


# --------------------------------------------------------------------------- Handels-Logik (Schein)

class Engine:
    def __init__(self, state: State, client: httpx.AsyncClient, notify):
        self.state = state
        self.client = client
        self.notify = notify
        self.lock = asyncio.Lock()
        self._sol_usd = 0.0
        self._sol_ts = 0.0
        self.last_scan = 0.0
        self.last_monitor = 0.0
        self.last_error_note = 0.0
        self.feed_idx = 0
        self.pump_connected = False

    @property
    def s(self):
        return self.state.settings

    async def sol_usd(self) -> float:
        if time.time() - self._sol_ts > 60 or not self._sol_usd:
            pairs = await fetch_best_pairs(self.client, [SOL_MINT])
            price = float((pairs.get(SOL_MINT) or {}).get("priceUsd") or 0)
            if price:
                self._sol_usd, self._sol_ts = price, time.time()
        if not self._sol_usd:
            raise RuntimeError("SOL-Kurs nicht abrufbar")
        return self._sol_usd

    def add_candidate(self, mint: str, source: str):
        st = self.state
        if mint in st.bought or mint in st.rejected or mint in st.watchlist:
            return
        st.watchlist[mint] = {"first_seen": time.time(), "last_check": 0, "src": source}
        bump(st.stats["found"], source)

    def can_buy(self) -> str | None:
        # Moonbags (Einsatz schon zurück) zählen nicht zum Limit
        active = sum(1 for p in self.state.positions.values() if p.get("stage", 0) == 0)
        if active >= self.s["max_open_positions"]:
            return "max. offene Positionen erreicht"
        if self.state.buys_today() >= self.s["max_trades_per_day"]:
            return "Tageslimit erreicht"
        if self.state.balance_sol < self.s["trade_size_sol"]:
            return "Testguthaben zu niedrig"
        return None

    def position_value(self, pos: dict, price_usd: float, sol_usd: float) -> float:
        slip, fee = self.s["slippage_pct"] / 100, self.s["fee_pct"] / 100
        return pos["tokens"] * price_usd * (1 - slip) * (1 - fee) / sol_usd

    async def tick(self):
        if self.lock.locked():
            return
        async with self.lock:
            now = time.time()
            try:
                if now - self.last_monitor >= self.s["monitor_interval_s"]:
                    self.last_monitor = now
                    await self.monitor()
                await self.daily_report()
                if not self.state.paused and now - self.last_scan >= self.s["scan_interval_s"]:
                    self.last_scan = now
                    await self.scan()
            except Exception as e:
                log.exception("Fehler im Durchlauf")
                if now - self.last_error_note > 1800:
                    self.last_error_note = now
                    await self.notify(f"⚠️ Fehler im Bot: {html.escape(str(e))}")
            finally:
                self.state.save()

    async def scan(self):
        st, now = self.state, time.time()
        st.rejected = {m: t for m, t in st.rejected.items() if now - t < REJECT_MEMORY_SECONDS}
        if self.s.get("use_dexscreener", 1):
            self.feed_idx = (self.feed_idx + 1) % len(DEX_FEEDS)  # pro Durchlauf ein Feed -> je Feed alle 6 s
            for m in await fetch_new_solana_tokens(self.client, (DEX_FEEDS[self.feed_idx],)):
                self.add_candidate(m, "dex")
        for m in [m for m, w in st.watchlist.items() if now - w["first_seen"] > WATCH_MAX_SECONDS]:
            bump(st.stats["expired"], st.watchlist.pop(m).get("why", "nie geprüft"))

        due = [m for m, w in st.watchlist.items() if now - w["last_check"] >= RECHECK_SECONDS]
        if not due:
            return
        due.sort(key=lambda m: -st.watchlist[m]["first_seen"])  # neueste zuerst
        due = due[:30 * MAX_PAIR_BATCHES_PER_SCAN]
        pairs = await fetch_best_pairs(self.client, due)
        now_ms = time.time() * 1000
        due.sort(key=lambda m: -((pairs.get(m) or {}).get("pairCreatedAt") or 0))  # neueste zuerst
        for m in due:
            w = st.watchlist.get(m)
            if w is None:
                continue
            if m in st.bought:
                st.watchlist.pop(m, None)
                continue
            w["last_check"] = now
            p = pairs.get(m)
            if not p:
                w["why"] = "noch nicht auf DEX Screener"
                if now - w["first_seen"] > 300:
                    st.watchlist.pop(m, None)
                    bump(st.stats["expired"], w["why"])
                continue
            ok, reason, retry = check_market(p, self.s, now_ms)
            if not ok:
                w["why"] = categorize(reason)
                if not retry:
                    st.watchlist.pop(m, None)
                    st.rejected[m] = now
                    bump(st.stats["rejected"], w["why"])
                continue
            if self.can_buy():
                w["why"] = "Limit erreicht (" + self.can_buy() + ")"
                continue  # bleibt auf der Liste, vielleicht später
            w["why"] = "wartet auf RugCheck"
            if now - w.get("rc_ts", 0) < RUGCHECK_RECHECK_SECONDS:
                continue
            w["rc_ts"] = now
            ok2, reason2, retry2 = await rugcheck(self.client, m, p.get("dexId", ""), self.s)
            if not ok2:
                log.info("Abgelehnt %s: %s", (p.get("baseToken") or {}).get("symbol"), reason2)
                w["why"] = categorize(reason2)
                if not retry2:
                    st.watchlist.pop(m, None)
                    st.rejected[m] = now
                    bump(st.stats["rejected"], w["why"])
                continue
            st.watchlist.pop(m, None)
            await self.buy(m, p, f"{reason}\n{reason2}")

    async def buy(self, mint: str, p: dict, why: str):
        s, st = self.s, self.state
        price = float(p["priceUsd"])
        sol_usd = await self.sol_usd()
        size = float(s["trade_size_sol"])
        entry = price * (1 + s["slippage_pct"] / 100)
        tokens = size * (1 - s["fee_pct"] / 100) * sol_usd / entry
        base = p.get("baseToken") or {}
        st.balance_sol -= size
        st.bought[mint] = time.time()
        st.stats["bought"] = st.stats.get("bought", 0) + 1
        st.buys_today()
        st.day["buys"] += 1
        st.positions[mint] = {
            "mint": mint, "symbol": base.get("symbol", "?"), "name": base.get("name", ""),
            "url": p.get("url", f"https://dexscreener.com/solana/{mint}"), "dex": p.get("dexId", ""),
            "entry_price": price, "tokens": tokens, "cost_sol": size, "opened": time.time(),
            "stage": 0, "taken_sol": 0.0, "last_value": size * (1 - s["fee_pct"] / 100),
            "peak_pct": 0.0, "last_pct": 0.0, "misses": 0,
        }
        sym = html.escape(base.get("symbol", "?"))
        await self.notify(
            f"🟢 <b>TEST-KAUF {sym}</b>\n"
            f"{html.escape(base.get('name', ''))}\n"
            f"Einsatz: {size:g} SOL · Kurs ${price:.10g}\n"
            f"{html.escape(why)}\n"
            f"<a href=\"{html.escape(st.positions[mint]['url'])}\">DEX Screener</a> · "
            f"<code>{mint}</code>"
        )

    async def daily_report(self):
        st = self.state
        now = datetime.now(TZ)
        today = now.strftime("%Y-%m-%d")
        if st.last_report == today or now.hour < int(self.s["daily_report_hour"]):
            return
        st.last_report = today
        if not st.positions:
            return
        manual = [p for p in st.positions.values() if p.get("stage", 0) == 4]
        running = [p for p in st.positions.values() if p.get("stage", 0) < 4]
        lines = [f"☀️ <b>Täglicher Hinweis – {len(st.positions)} Trades laufen noch</b>"]
        if manual:
            lines.append("\n🖐 <b>Bitte manuell schließen</b> (Bot verkauft hier nichts mehr):")
            for p in manual:
                lines.append(f"• {html.escape(p['symbol'])} – Rest ≈ {p.get('last_value', 0):.3f} SOL · "
                             f"entnommen {p.get('taken_sol', 0):.2f} SOL · <code>/verkaufen {html.escape(p['symbol'])}</code>")
        if running:
            lines.append("\n▶️ <b>Laufen automatisch weiter:</b>")
            for p in running:
                days = (time.time() - p["opened"]) / 86400
                lines.append(f"• {html.escape(p['symbol'])} – {'Moonbag' if p.get('stage', 0) == 3 else 'aktiv'} · "
                             f"Rest ≈ {p.get('last_value', 0):.3f} SOL · seit {days:.1f} Tagen")
        lines.append("\nOffene Trades schließt du jederzeit mit /verkaufen SYMBOL.")
        await self.notify("\n".join(lines)[:4000])

    async def monitor(self):
        st, s = self.state, self.s
        if not st.positions:
            return
        pairs = await fetch_best_pairs(self.client, list(st.positions))
        sol_usd = await self.sol_usd()
        for m, pos in list(st.positions.items()):
            p = pairs.get(m)
            if not p:
                pos["misses"] = pos.get("misses", 0) + 1
                if pos["misses"] >= 8:
                    await self.close(m, 0.0, "Kurs nicht mehr abrufbar – Rest als wertlos gewertet")
                continue
            pos["misses"] = 0
            price = float(p.get("priceUsd") or 0)
            if price <= 0 or _liq(p) < 1000:
                await self.close(m, 0.0, "Liquidität abgezogen (Rug) – Rest wertlos")
                continue
            value = self.position_value(pos, price, sol_usd)
            pos["last_value"] = value
            pos["last_pct"] = ((value + pos["taken_sol"]) / pos["cost_sol"] - 1) * 100
            pos["peak_pct"] = max(pos.get("peak_pct", 0.0), pos["last_pct"])

            # Vor der Gewinnmitnahme: Stop-Loss und Absicherungs-Stopp
            if pos["stage"] == 0:
                held_min = (time.time() - pos["opened"]) / 60
                change = (price / pos["entry_price"] - 1) * 100
                pos["peak_price_pct"] = max(pos.get("peak_price_pct", 0.0), change)
                if s["be_activate_pct"] > 0 and pos["peak_price_pct"] >= s["be_activate_pct"] \
                        and change <= s["be_stop_pct"]:
                    await self.close(m, value, f"🛡 Absicherungs-Stopp (war +{pos['peak_price_pct']:.0f} %, "
                                               f"jetzt {change:+.0f} % zum Kaufkurs)")
                    continue
                drop = -change
                if s["stop_loss_pct"] > 0 and drop >= s["stop_loss_pct"]:
                    await self.close(m, value, f"🛑 Stop-Loss (Kurs −{drop:.0f} % unter Kaufkurs)")
                    continue
                if s["max_hold_min"] > 0 and held_min >= s["max_hold_min"]:
                    await self.close(m, value, "⏱ Max. Haltedauer")
                    continue

            # Gewinnmitnahme: Kurs +15 % -> Einsatz raus, Rest = Moonbag (Stufe 3)
            if pos["stage"] == 0 and price >= pos["entry_price"] * (1 + s["tp_price_pct"] / 100):
                take = min(s["tp_sell_x"] * pos["cost_sol"], value)
                await self.take_profit(m, pos, take, value, 3)
                value -= take
                pos["moon_base"] = value
                if value <= 1e-9:
                    st.positions.pop(m, None)
                    continue
            # Moonbag macht nochmal 5x -> 90 % verkaufen, Rest manuell (Stufe 4)
            if pos["stage"] == 3 and pos.get("moon_base", 0) > 0 and s["tp4_sell_pct"] > 0 \
                    and value >= pos["moon_base"] * s["tp4_moon_x"]:
                take = value * min(s["tp4_sell_pct"], 100) / 100
                await self.take_profit(m, pos, take, value, 4)
                value -= take
            pos["last_value"] = value

    async def take_profit(self, mint: str, pos: dict, take_sol: float, value: float, stage: int):
        st = self.state
        pos["tokens"] *= (1 - take_sol / value)
        pos["taken_sol"] += take_sol
        pos["stage"] = stage
        st.balance_sol += take_sol
        st.history.append({
            "kind": "teil", "symbol": pos["symbol"], "mint": mint, "stage": stage,
            "amount_sol": take_sol, "closed": time.time(),
        })
        rest = value - take_sol
        extra = ""
        if stage == 3:
            extra = (f"\n🌙 Rest ist jetzt die Moonbag. Bei nochmal {self.s['tp4_moon_x']:g}x "
                     f"verkaufe ich {self.s['tp4_sell_pct']:g} % davon.")
        elif stage == 4:
            extra = "\n🖐 Der Rest bleibt unberührt – den verkaufst du selbst (/verkaufen SYMBOL)."
        await self.notify(
            f"💰 <b>TEST: {'Gewinnmitnahme' if stage == 3 else 'Moonbag-Verkauf'} – {html.escape(pos['symbol'])}</b>\n"
            f"{take_sol:.3f} SOL entnommen · Rest ≈ {rest:.3f} SOL\n"
            f"Bisher entnommen: {pos['taken_sol']:.3f} SOL (Einsatz {pos['cost_sol']:g}, "
            f"Gewinn gesichert {pos['taken_sol'] - pos['cost_sol']:+.3f} SOL){extra}\n"
            f"Testguthaben: {st.balance_sol:.4f} SOL"
        )

    async def close(self, mint: str, proceeds_sol: float, reason: str):
        st = self.state
        pos = st.positions.pop(mint, None)
        if not pos:
            return
        st.balance_sol += proceeds_sol
        total = pos.get("taken_sol", 0.0) + proceeds_sol
        pnl_sol = total - pos["cost_sol"]
        pnl_pct = (total / pos["cost_sol"] - 1) * 100
        st.history.append({
            "kind": "zu", "symbol": pos["symbol"], "mint": mint, "pnl_sol": pnl_sol, "pnl_pct": pnl_pct,
            "stage": pos.get("stage", 0), "reason": reason, "opened": pos["opened"], "closed": time.time(),
        })
        icon = "✅" if pnl_sol >= 0 else "❌"
        await self.notify(
            f"{icon} <b>TEST: Position geschlossen – {html.escape(pos['symbol'])}</b>\n"
            f"{html.escape(reason)}\n"
            f"Gesamtergebnis: {pnl_pct:+.1f} % ({pnl_sol:+.4f} SOL)\n"
            f"Testguthaben: {st.balance_sol:.4f} SOL"
        )

    async def manual_sell(self, query: str) -> str:
        q = query.strip().lower()
        match = [m for m, p in self.state.positions.items() if m.lower() == q or p["symbol"].lower() == q]
        if not match:
            return "Keine offene Position mit diesem Namen."
        m = match[0]
        pairs = await fetch_best_pairs(self.client, [m])
        price = float((pairs.get(m) or {}).get("priceUsd") or 0)
        value = self.position_value(self.state.positions[m], price, await self.sol_usd()) if price else 0.0
        await self.close(m, value, "✋ Manuell verkauft")
        self.state.save()
        return "Erledigt."


# --------------------------------------------------------------------------- Telegram

def authorized(update: Update) -> bool:
    return bool(ALLOWED_CHAT_ID) and str(update.effective_chat.id) == ALLOWED_CHAT_ID


def guard(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            if not ALLOWED_CHAT_ID:
                await update.message.reply_text(
                    f"Deine Chat-ID ist: {update.effective_chat.id}\n"
                    "Trag sie bei Railway als Variable TELEGRAM_CHAT_ID ein, dann startet der Bot.")
            return
        await fn(update, ctx)
    return wrapper


HELP = (
    "⚡ <b>Schnell-Bot – TESTMODUS</b>\n"
    "Es wird nur zum Schein gehandelt, kein echtes Geld.\n\n"
    "/status – Guthaben, Ergebnis, offene Positionen\n"
    "/positionen – offene Test-Positionen\n"
    "/verlauf – letzte 10 abgeschlossene Trades\n"
    "/einstellungen – alle Regeln anzeigen\n"
    "/set name wert – Regel ändern, z. B. <code>/set stop_loss_pct 50</code>\n"
    "/verkaufen SYMBOL – Position manuell schließen\n"
    "/statistik – wie viele Coins gefunden, gekauft, woran sie scheitern\n"
    "/pause – keine neuen Käufe mehr\n"
    "/weiter – Suche wieder starten\n"
    "/reset ja – Testkonto zurücksetzen"
)


def eng(ctx) -> Engine:
    return ctx.application.bot_data["engine"]


@guard
async def cmd_start(update, ctx):
    await update.message.reply_html(HELP)


@guard
async def cmd_status(update, ctx):
    e = eng(ctx)
    st = e.state
    active = [p for p in st.positions.values() if p.get("stage", 0) == 0]
    moon = [p for p in st.positions.values() if 0 < p.get("stage", 0) < 4]
    manual = [p for p in st.positions.values() if p.get("stage", 0) == 4]
    open_val = sum(p.get("last_value", 0) for p in st.positions.values())
    total = st.balance_sol + open_val
    start = float(st.settings["start_balance_sol"])
    closed = [h for h in st.history if h.get("kind") == "zu"]
    winners = {h["mint"] for h in st.history if h.get("kind") == "teil"}
    losers = [h for h in closed if h.get("stage", 0) == 0 and h["pnl_sol"] < 0]
    decided = len(winners) + len(losers)
    rate = f"{len(winners) / decided * 100:.0f} %" if decided else "–"
    await update.message.reply_html(
        f"📊 <b>Status</b> {'⏸ pausiert' if st.paused else '▶️ läuft'}\n"
        f"Freies Guthaben: {st.balance_sol:.4f} SOL\n"
        f"Offen: {len(active)} aktiv · {len(moon)} Moonbags · {len(manual)} manuell schließen\n"
        f"Wert offener Trades ≈ {open_val:.4f} SOL\n"
        f"Gesamt ≈ {total:.4f} SOL ({(total / start - 1) * 100:+.1f} % seit Start)\n"
        f"Coins mit Gewinnmitnahme: {len(winners)} · Verluste: {len(losers)} · Quote {rate}\n"
        f"Käufe heute: {st.buys_today()}/{st.settings['max_trades_per_day']}\n"
        f"Beobachtungsliste: {len(st.watchlist)} Token · je einmal gekauft: {len(st.bought)}\n"
        f"Quellen seit Start: pump.fun {st.stats['found'].get('pump', 0)} "
        f"({'🟢 verbunden' if e.pump_connected else '🔴 getrennt'}) · DEX Screener {st.stats['found'].get('dex', 0)}"
    )


@guard
async def cmd_positions(update, ctx):
    st = eng(ctx).state
    if not st.positions:
        await update.message.reply_text("Keine offenen Test-Positionen.")
        return
    lines = []
    for p in sorted(st.positions.values(), key=lambda x: x.get("stage", 0))[-40:]:
        mins = (time.time() - p["opened"]) / 60
        tag = {0: "•", 3: "🌙", 4: "🖐"}.get(p.get("stage", 0), "•")
        lines.append(f"{tag} <a href=\"{html.escape(p['url'])}\">{html.escape(p['symbol'])}</a> "
                     f"Rest ≈ {p.get('last_value', 0):.3f} SOL · entnommen {p.get('taken_sol', 0):.2f} · "
                     f"gesamt {p.get('last_pct', 0):+.0f} % · {mins / 60:.1f} h")
    await update.message.reply_html("\n".join(lines), disable_web_page_preview=True)


@guard
async def cmd_history(update, ctx):
    st = eng(ctx).state
    if not st.history:
        await update.message.reply_text("Noch keine Verkäufe.")
        return
    lines = []
    for h in st.history[-15:]:
        if h.get("kind") == "teil":
            lines.append(f"💰 {html.escape(h['symbol'])} {'Gewinnmitnahme' if h['stage'] == 3 else 'Moonbag'}: "
                         f"{h['amount_sol']:.3f} SOL entnommen")
        else:
            lines.append(f"{'✅' if h['pnl_sol'] >= 0 else '❌'} {html.escape(h['symbol'])} geschlossen "
                         f"{h['pnl_pct']:+.1f} % ({h['pnl_sol']:+.4f} SOL) – {html.escape(h['reason'])}")
    await update.message.reply_html("\n".join(lines))


def _top(d: dict, n: int = 8) -> list[str]:
    items = sorted(d.items(), key=lambda kv: -kv[1])
    lines = [f"  • {html.escape(k)}: {v}" for k, v in items[:n]]
    if len(items) > n:
        lines.append(f"  • weitere: {sum(v for _, v in items[n:])}")
    return lines or ["  –"]


@guard
async def cmd_stats(update, ctx):
    st = eng(ctx).state
    if ctx.args[:1] == ["reset"]:
        st.stats = new_stats()
        st.save()
        await update.message.reply_text("Statistik zurückgesetzt – zählt ab jetzt neu.")
        return
    S = st.stats
    hours = max((time.time() - S["since"]) / 3600, 1 / 60)
    since = datetime.fromtimestamp(S["since"], TZ).strftime("%d.%m. %H:%M")
    found = S.get("found", {})
    total = sum(found.values())
    names = {"pump": "pump.fun", "dex": "DEX Screener"}
    src = " · ".join(f"{names.get(k, k)} {v}" for k, v in found.items())
    waiting = {}
    for w in st.watchlist.values():
        bump(waiting, w.get("why", "noch nicht geprüft"))
    bought = S.get("bought", 0)
    lines = [
        f"📈 <b>Statistik seit {since}</b> ({hours:.1f} h)",
        f"Neu gefunden: <b>{total}</b>" + (f" ({src})" if src else "")
        + (f" · ≈ {total / hours * 24:.0f} pro Tag" if hours >= 1 else ""),
        f"Gekauft: <b>{bought}</b>" + (f" · ≈ {bought / hours * 24:.1f} pro Tag" if hours >= 1
                                       else " · Hochrechnung pro Tag ab 1 h Laufzeit"),
        "",
        f"❌ <b>Endgültig aussortiert: {sum(S.get('rejected', {}).values())}</b>",
        *_top(S.get("rejected", {})),
        "",
        f"⌛ <b>Abgelaufen, nie alle Filter geschafft: {sum(S.get('expired', {}).values())}</b> (letzter Grund)",
        *_top(S.get("expired", {})),
        "",
        f"👀 <b>Gerade auf der Beobachtungsliste: {len(st.watchlist)}</b> (woran sie gerade scheitern)",
        *_top(waiting),
        "",
        "Neu zählen: /statistik reset",
    ]
    await update.message.reply_html("\n".join(lines)[:4000])


@guard
async def cmd_settings(update, ctx):
    s = eng(ctx).state.settings
    lines = [f"{SETTING_LABELS[k]}: <b>{s[k]:g}</b>\n   <code>{k}</code>" for k in DEFAULT_SETTINGS]
    await update.message.reply_html("⚙️ <b>Einstellungen</b>\n" + "\n".join(lines))


@guard
async def cmd_set(update, ctx):
    e = eng(ctx)
    if len(ctx.args) != 2 or ctx.args[0] not in DEFAULT_SETTINGS:
        await update.message.reply_text("So geht's: /set name wert\nNamen siehst du unter /einstellungen.")
        return
    key, raw = ctx.args
    try:
        val = float(raw.replace(",", "."))
        if isinstance(DEFAULT_SETTINGS[key], int):
            val = int(val)
        if val < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Bitte eine positive Zahl angeben.")
        return
    e.state.settings[key] = val
    e.state.save()
    note = " (gilt nach /reset ja)" if key == "start_balance_sol" else ""
    await update.message.reply_text(f"{SETTING_LABELS[key]} = {val:g}{note}")


@guard
async def cmd_sell(update, ctx):
    if not ctx.args:
        await update.message.reply_text("So geht's: /verkaufen SYMBOL")
        return
    await update.message.reply_text(await eng(ctx).manual_sell(" ".join(ctx.args)))


@guard
async def cmd_pause(update, ctx):
    e = eng(ctx)
    e.state.paused = True
    e.state.save()
    await update.message.reply_text("⏸ Pausiert. Offene Positionen werden weiter überwacht.")


@guard
async def cmd_resume(update, ctx):
    e = eng(ctx)
    e.state.paused = False
    e.state.save()
    await update.message.reply_text("▶️ Suche läuft wieder.")


@guard
async def cmd_reset(update, ctx):
    if ctx.args[:1] != ["ja"]:
        await update.message.reply_text("Löscht alle Test-Trades. Zum Bestätigen: /reset ja")
        return
    e = eng(ctx)
    e.state.reset()
    e.state.save()
    await update.message.reply_text(f"Testkonto zurückgesetzt: {e.state.balance_sol:g} SOL.")


async def pumpfun_listener(engine: "Engine"):
    """Hält eine Verbindung zu PumpPortal und meldet jeden neu erstellten pump.fun-Coin."""
    delay = 5
    while True:
        if not engine.s.get("use_pumpfun", 1) or not ALLOWED_CHAT_ID:
            engine.pump_connected = False
            await asyncio.sleep(10)
            continue
        try:
            async with websockets.connect(PUMPPORTAL_WS, ping_interval=20, ping_timeout=20,
                                          max_size=2**20) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                engine.pump_connected = True
                delay = 5
                log.info("PumpPortal verbunden")
                async for raw in ws:
                    if not engine.s.get("use_pumpfun", 1):
                        break
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        continue
                    mint = data.get("mint") if isinstance(data, dict) else None
                    if mint and data.get("txType", "create") == "create":
                        engine.add_candidate(mint, "pump")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("PumpPortal getrennt: %s – neuer Versuch in %s s", e, delay)
        engine.pump_connected = False
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)


async def tick_job(ctx: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_CHAT_ID:
        await eng(ctx).tick()


async def post_init(app: Application):
    client = httpx.AsyncClient(headers={"User-Agent": "sniperbot-paper/1.0", "Accept": "application/json"})

    async def notify(text: str):
        if not ALLOWED_CHAT_ID:
            return
        try:
            await app.bot.send_message(ALLOWED_CHAT_ID, text, parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True)
        except Exception:
            log.exception("Telegram-Nachricht fehlgeschlagen")

    app.bot_data["client"] = client
    app.bot_data["engine"] = Engine(State(STATE_FILE), client, notify)
    app.job_queue.run_repeating(tick_job, interval=1, first=5)
    app.bot_data["pump_task"] = asyncio.create_task(pumpfun_listener(app.bot_data["engine"]))
    if ALLOWED_CHAT_ID:
        await notify("⚡ Schnell-Bot gestartet (TESTMODUS). /start zeigt alle Befehle.")
    else:
        log.warning("TELEGRAM_CHAT_ID fehlt – schreib dem Bot /start, um deine Chat-ID zu erfahren.")


async def post_shutdown(app: Application):
    task = app.bot_data.get("pump_task")
    if task:
        task.cancel()
    client = app.bot_data.get("client")
    if client:
        await client.aclose()


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("TELEGRAM_TOKEN fehlt (Variable bei Railway eintragen).")
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for name, fn in [("start", cmd_start), ("hilfe", cmd_start), ("status", cmd_status),
                     ("positionen", cmd_positions), ("verlauf", cmd_history),
                     ("einstellungen", cmd_settings), ("set", cmd_set), ("verkaufen", cmd_sell),
                     ("statistik", cmd_stats), ("pause", cmd_pause), ("weiter", cmd_resume), ("reset", cmd_reset)]:
        app.add_handler(CommandHandler(name, fn))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
