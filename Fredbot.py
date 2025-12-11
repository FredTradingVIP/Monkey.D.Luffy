"""
Fredbot.py - verbeterde versie
- parseert XAUUSD Buy/Sell signalen (Entry optional), SL, TP1-TP10
- veiligere MT5-aanroepen + foutafhandeling
- DEMO_MODE True -> geen echte orders (aanbevolen voor testen)
"""

import re
import json
import logging
from telethon import TelegramClient, events
import MetaTrader5 as mt5
import time
import threading
import subprocess
import os

# ----------------- CONFIG -----------------
API_ID = 21155523          
API_HASH = "76fbd3c619204cf3376cfc7321f14698"
PHONE_NUMBER = "+31616303733"

CHANNEL_NAME = "Test"
DEMO_MODE = False   # False = echte trades

MT5_LOGIN = 10488972
MT5_PASSWORD = "DecChuo-5"
MT5_SERVER = "FundingPips Corp (2)"

# <-- BELANGRIJK: vul jouw eigen pad in -->
MT5_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"
# -------------------------------------------

# How many times to retry MT5 initialize/login before giving up, and delay between tries (seconds)
MT5_INIT_RETRIES = 3
MT5_INIT_DELAY = 2.0
# If True, try to start the MT5 terminal automatically when initialize() fails
AUTO_START_MT5 = False
# Seconds to wait after starting terminal before retrying initialize()
MT5_AUTO_START_WAIT = 10

# --------------- LOGGING -------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# ---------------- REGEX ---------------------
SIGNAL_PATTERN = re.compile(r"(?P<symbol>[A-Za-z0-9]{3,10})\s+(?P<side>Buy|Sell)\b", re.IGNORECASE)
ENTRY_PATTERN   = re.compile(r"Enter[: ]\s*(?P<entry>[0-9\.,]+)", re.IGNORECASE)
SL_PATTERN      = re.compile(r"\bSL[: ]\s*(?P<sl>[0-9\.,]+)", re.IGNORECASE)
TP_PATTERN      = re.compile(r"\bTP(?P<n>\d+)\s*[: ]\s*(?P<tp>[0-9\.,]+)", re.IGNORECASE)

# --------------- MT5 INIT -------------------
def mt5_init(retries: int = None, delay: float = None) -> bool:
    """Initialize MetaTrader5 with retry logic.

    Returns True on success, False on permanent failure.
    """
    if retries is None:
        retries = MT5_INIT_RETRIES
    if delay is None:
        delay = MT5_INIT_DELAY

    attempt = 0
    while attempt < retries:
        attempt += 1
        logging.info("🔄 MT5: initialize/login attempt %d of %d", attempt, retries)
        try:
            # Ensure any previous MT5 connection is closed so `path` is respected
            try:
                mt5.shutdown()
            except Exception:
                pass

            ok_init = mt5.initialize(path=MT5_PATH)
        except Exception as e:
            logging.exception("❌ Exception during mt5.initialize(): %s", e)
            ok_init = False

        if not ok_init:
            logging.error("❌ MT5 initialize() failed (attempt %d): %s", attempt, mt5.last_error())
            # If configured, try to auto-start the terminal on the first failure
            if AUTO_START_MT5 and attempt == 1:
                try:
                    if os.path.isfile(MT5_PATH):
                        logging.info("⚙️ Start MT5 terminal automatically: %s", MT5_PATH)
                        subprocess.Popen([MT5_PATH], cwd=os.path.dirname(MT5_PATH))
                        logging.info("⏱ Wacht %s seconden voor terminal opstart...", MT5_AUTO_START_WAIT)
                        time.sleep(MT5_AUTO_START_WAIT)
                    else:
                        logging.warning("⚠ MT5_PATH bestaat niet: %s", MT5_PATH)
                except Exception as e:
                    logging.exception("❌ Fout bij automatisch starten van MT5: %s", e)

            if attempt < retries:
                logging.info("🔁 Wacht %s seconden voordat opnieuw geprobeerd wordt...", delay)
                time.sleep(delay)
            continue

        logging.info("🔄 MT5: attempting login() ...")
        try:
            ok_login = mt5.login(MT5_LOGIN, MT5_PASSWORD, MT5_SERVER)
        except Exception as e:
            logging.exception("❌ Exception during mt5.login(): %s", e)
            ok_login = False

        if not ok_login:
            logging.error("❌ MT5 login failed (attempt %d): %s", attempt, mt5.last_error())
            try:
                mt5.shutdown()
            except Exception:
                pass

            if attempt < retries:
                logging.info("🔁 Wacht %s seconden voordat opnieuw geprobeerd wordt...", delay)
                time.sleep(delay)
            continue

        logging.info("✅ MT5 initialized + logged in")
        return True

    logging.error("❌ MT5 init failed after %d attempts, aborting", retries)
    return False


# Globals to track last signal and its magic id
last_signal = None
last_magic = None
# Track last signal/magic per symbol (so we can re-enter specific symbols like XAUUSD)
last_signals_by_symbol = {}
last_magic_by_symbol = {}
# Active watcher stop-events per symbol (used when scheduling TP->SL->entry watchers)
active_watchers = {}


def generate_magic():
    """Generate a (reasonably) unique magic id for a signal."""
    # milliseconds timestamp truncated to fit in 32-bit signed int
    return int(time.time() * 1000) % 2147483647


def should_wait_for_tp(lower_text, tp_index):
    """Return True if the message text indicates we should wait for the TP to be hit
    before acting (supports phrases like 'at tp1', 'if tp1 hit', 'when tp1 hit', 'once tp1 hit').
    """
    if not tp_index:
        return False
    # common markers indicating 'wait until' semantics
    if re.search(r"\b(at|bij|op)\b", lower_text):
        return True
    if re.search(r"\b(?:if|when|once|as soon as)\b.*tp", lower_text):
        return True
    # direct 'tp1 hit' patterns
    if re.search(r"tp\s*" + str(tp_index) + r"\b.*\bhit\b", lower_text):
        return True
    if re.search(r"\bif\s*tp" + str(tp_index) + r"\b", lower_text):
        return True
    return False

# ---------- PARSER -------------------------
def parse_signal(text):
    txt = text.replace("\r", "\n")
    m = SIGNAL_PATTERN.search(txt)
    if not m:
        return None

    symbol = m.group("symbol").upper()
    side = m.group("side").upper()

    entry_m = ENTRY_PATTERN.search(txt)
    sl_m = SL_PATTERN.search(txt)

    tp_matches = list(TP_PATTERN.finditer(txt))
    tps = []

    if tp_matches:
        pairs = []
        for mm in tp_matches:
            idx = int(mm.group("n"))
            val = mm.group("tp").replace(",", "")
            pairs.append((idx, float(val)))

        pairs.sort(key=lambda x: x[0])
        tps = [p[1] for p in pairs]

    signal = {
        "symbol": symbol,
        "side": side,
        "entry": float(entry_m.group("entry").replace(",", "")) if entry_m else None,
        "sl": float(sl_m.group("sl").replace(",", "")) if sl_m else None,
        "tps": tps
    }
    return signal

# ---------- ORDER PLACEMENT -----------------
def place_order(sig, magic=None):
    symbol = sig["symbol"]
    side = sig["side"]
    volume = 0.01  

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort order")
        return

    # Ensure symbol available
    info = mt5.symbol_info(symbol)
    if info is None or not info.visible:
        mt5.symbol_select(symbol, True)

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        logging.error("❌ Geen tick info voor %s", symbol)

        return

    price = tick.ask if side == "BUY" else tick.bid
    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL

    base_request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "deviation": 40,
        "magic": magic if magic is not None else 1001,
        "comment": "TelegramBot",
        "type_filling": mt5.ORDER_FILLING_FOK
    }

    # If SL present, keep it in every order
    if sig.get("sl"):
        base_request["sl"] = sig["sl"]

    tps = sig.get("tps") or []

    # If no TP specified, place a single order without TP
    if not tps:
        logging.info("📤 Order request (no TP): %s", base_request)
        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → order NIET geplaatst.")
            return

        result = mt5.order_send(base_request)
        if result is None:
            logging.error("❌ order_send returned None")
        elif result.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ Order mislukt: %s", result)
        else:
            logging.info("✅ Order geplaatst: %s", result)
        return

    # Place one market order per TP (same SL)
    for tp in tps:
        req = base_request.copy()
        req["tp"] = float(tp)

        logging.info("📤 Order request for TP %s: %s", tp, req)

        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → order NIET geplaatst for TP %s.", tp)
            continue

        result = mt5.order_send(req)

        if result is None:
            logging.error("❌ order_send returned None for TP %s", tp)
        elif result.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ Order mislukt for TP %s: %s", tp, result)
        else:
            logging.info("✅ Order geplaatst for TP %s: %s", tp, result)

        # korte pauze tussen opeenvolgende order-aanroepen
        time.sleep(0.5)

    


# --------------- TELEGRAM CLIENT -------------
client = TelegramClient("tg_session", API_ID, API_HASH)


def close_positions(magic_id):
    """Close all open positions that have the given magic id."""
    logging.info("🔄 Sluit posities voor magic=%s", magic_id)

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort close_positions")
        return

    positions = mt5.positions_get()
    if positions is None or len(positions) == 0:
        logging.info("ℹ Geen open posities gevonden.")
        return

    to_close = [p for p in positions if getattr(p, 'magic', None) == magic_id]

    if not to_close:
        logging.info("ℹ Geen posities gevonden met magic=%s", magic_id)
        return

    for pos in to_close:
        symbol = pos.symbol
        vol = pos.volume
        pos_type = pos.type  # 0 = buy, 1 = sell (POSITION_TYPE_BUY/SELL)

        # Determine closing order type
        if pos_type == mt5.POSITION_TYPE_BUY:
            close_type = mt5.ORDER_TYPE_SELL
        else:
            close_type = mt5.ORDER_TYPE_BUY

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            logging.error("❌ Geen tick info voor %s, sla positie over", symbol)
            continue

        price = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask

        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": vol,
            "type": close_type,
            "price": price,
            "deviation": 40,
            "position": int(pos.ticket),
            "magic": magic_id,
            "comment": "TelegramBot-close",
            "type_filling": mt5.ORDER_FILLING_FOK
        }

        logging.info("📤 Close request: %s", req)

        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → close NIET uitgevoerd for position %s.", pos.ticket)
            continue

        res = mt5.order_send(req)
        if res is None:
            logging.error("❌ order_send returned None when closing position %s", pos.ticket)
        elif res.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ Close mislukt voor position %s: %s", pos.ticket, res)
        else:
            logging.info("✅ Positie gesloten: %s", res)

        time.sleep(0.3)


def close_positions_by_magic(magic_id):
    """Wrapper kept for backward compatibility: close positions by magic."""
    return close_positions(magic_id)


def fully_close_positions():
    """Close ALL open positions, regardless of magic or signal."""
    logging.info("🔄 Fully close: sluit alle open posities")

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort fully_close_positions")
        return

    positions = mt5.positions_get()
    if positions is None or len(positions) == 0:
        logging.info("ℹ Geen open posities gevonden.")
        return

    for pos in positions:
        symbol = pos.symbol
        vol = pos.volume
        pos_type = pos.type

        if pos_type == mt5.POSITION_TYPE_BUY:
            close_type = mt5.ORDER_TYPE_SELL
        else:
            close_type = mt5.ORDER_TYPE_BUY

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            logging.error("❌ Geen tick info voor %s, sla positie over", symbol)
            continue

        price = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask

        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": vol,
            "type": close_type,
            "price": price,
            "deviation": 40,
            "position": int(pos.ticket),
            "magic": getattr(pos, 'magic', 0),
            "comment": "TelegramBot-fully-close",
            "type_filling": mt5.ORDER_FILLING_FOK
        }

        logging.info("📤 Fully-close request: %s", req)

        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → fully close NIET uitgevoerd for position %s.", pos.ticket)
            continue

        res = mt5.order_send(req)
        if res is None:
            logging.error("❌ order_send returned None when fully closing position %s", pos.ticket)
        elif res.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ Fully-close mislukt voor position %s: %s", pos.ticket, res)
        else:
            logging.info("✅ Positie fully-closed: %s", res)

        time.sleep(0.25)


def close_positions_near_entry(magic_id, near_pips=10):
    """Close positions for the given magic where current price is within near_pips of the entry price.

    near_pips is interpreted in units of symbol_info.point (e.g., 10 pips = 10 * point).
    """
    logging.info("🔄 Close near entry for magic=%s (threshold %s pips)", magic_id, near_pips)

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort close_positions_near_entry")
        return

    positions = mt5.positions_get()
    if positions is None or len(positions) == 0:
        logging.info("ℹ Geen open posities gevonden.")
        return

    to_close = [p for p in positions if getattr(p, 'magic', None) == magic_id]

    if not to_close:
        logging.info("ℹ Geen posities gevonden met magic=%s", magic_id)
        return

    for pos in to_close:
        symbol = pos.symbol
        tick = mt5.symbol_info_tick(symbol)
        info = mt5.symbol_info(symbol)
        if tick is None or info is None:
            logging.error("❌ Geen tick/info voor %s, sla positie over", symbol)
            continue

        point = info.point if hasattr(info, 'point') else 0.0001
        threshold = point * near_pips

        current_price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        entry_price = getattr(pos, 'price_open', None)
        if entry_price is None:
            logging.info("ℹ Geen entry price voor positie %s, sla over", pos.ticket)
            continue

        diff = abs(current_price - entry_price)
        logging.info("ℹ Pos %s: entry=%s current=%s diff=%s threshold=%s", pos.ticket, entry_price, current_price, diff, threshold)

        if diff <= threshold:
            # close this position
            if pos.type == mt5.POSITION_TYPE_BUY:
                close_type = mt5.ORDER_TYPE_SELL
            else:
                close_type = mt5.ORDER_TYPE_BUY

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": pos.volume,
                "type": close_type,
                "price": current_price,
                "deviation": 40,
                "position": int(pos.ticket),
                "magic": magic_id,
                "comment": "TelegramBot-close-near-entry",
                "type_filling": mt5.ORDER_FILLING_FOK
            }

            logging.info("📤 Close-near-entry request: %s", req)
            if DEMO_MODE:
                logging.info("🟦 DEMO MODE → close-near-entry NIET uitgevoerd for position %s.", pos.ticket)
                continue

            res = mt5.order_send(req)
            if res is None:
                logging.error("❌ order_send returned None when closing position %s", pos.ticket)
            elif res.retcode != mt5.TRADE_RETCODE_DONE:
                logging.error("❌ Close-near-entry mislukt voor position %s: %s", pos.ticket, res)
            else:
                logging.info("✅ Positie closed near entry: %s", res)

            time.sleep(0.25)
        else:
            logging.info("ℹ Positie %s niet binnen threshold, niet sluiten", pos.ticket)


def modify_sl_to_entry(magic_id, include_tp1=False):
    """Modify stop loss of all open positions with the given magic id to their entry price.

    If include_tp1 is False (default) positions that correspond to TP1 are skipped
    (useful when TP1 will be closed). If True, TP1 positions are also modified.
    """
    logging.info("🔧 Wijzig SL naar entry voor posities met magic=%s (include_tp1=%s)", magic_id, include_tp1)

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort modify_sl_to_entry")
        return

    positions = mt5.positions_get()
    if positions is None or len(positions) == 0:
        logging.info("ℹ Geen open posities gevonden.")
        return

    to_modify = [p for p in positions if getattr(p, 'magic', None) == magic_id]
    if not to_modify:
        logging.info("ℹ Geen posities gevonden met magic=%s om SL aan te passen", magic_id)
        return

    for pos in to_modify:
        symbol = pos.symbol
        entry_price = getattr(pos, 'price_open', None)
        # Determine whether this position corresponds to TP1
        try:
            pos_tp = float(getattr(pos, 'tp', 0) or 0)
        except Exception:
            pos_tp = 0

        # try to get stored signal for this symbol to map TP indexes
        sig_for_symbol = last_signals_by_symbol.get(symbol.upper())
        is_tp1 = False
        if sig_for_symbol:
            tps = sig_for_symbol.get('tps') or []
            if len(tps) >= 1:
                tp1_price = float(tps[0])
                info = mt5.symbol_info(symbol)
                point = info.point if info and hasattr(info, 'point') else 0.0001
                if abs(pos_tp - tp1_price) <= point * 0.5:
                    is_tp1 = True

        if is_tp1 and not include_tp1:
            logging.info("ℹ Positie %s behoort tot TP1; overslaan (include_tp1=False)", pos.ticket)
            continue

        if entry_price is None:
            logging.info("ℹ Pos %s heeft geen entry price, sla over", pos.ticket)
            continue

        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": int(pos.ticket),
            "sl": float(entry_price),
            "symbol": symbol,
        }
        # Preserve existing TP if present
        try:
            current_tp = getattr(pos, 'tp', None)
            if current_tp:
                req["tp"] = float(current_tp)
        except Exception:
            pass

        logging.info("📤 Modify SL request: %s", req)

        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → SL niet aangepast voor positie %s (would set to %s)", pos.ticket, entry_price)
            continue

        res = mt5.order_send(req)
        if res is None:
            logging.error("❌ order_send returned None when modifying SL for position %s", pos.ticket)
        elif res.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ SL modify mislukt voor position %s: %s", pos.ticket, res)
        else:
            logging.info("✅ SL aangepast naar entry voor positie %s: %s", pos.ticket, res)

        time.sleep(0.2)


def modify_sl_to_entry_for_tp(magic_id, tp_index, symbol_key="XAUUSD"):
    """Modify SL to entry for positions of given magic that correspond to a specific TP index (1-based).

    Uses the stored last signal for symbol_key to find the TP price for tp_index when available.
    Falls back to matching positions by their tp value if needed.
    """
    logging.info("🔧 Wijzig SL naar entry voor magic=%s TP%d", magic_id, tp_index)

    if not mt5_init():
        logging.error("❌ MT5 init failed, abort modify_sl_to_entry_for_tp")
        return

    # try to get TP price from last stored signal for the symbol
    tp_price = None
    sig = last_signals_by_symbol.get(symbol_key)
    if sig:
        tps = sig.get("tps") or []
        if 1 <= tp_index <= len(tps):
            tp_price = float(tps[tp_index - 1])

    positions = mt5.positions_get()
    if positions is None or len(positions) == 0:
        logging.info("ℹ Geen open posities gevonden.")
        return

    to_modify = [p for p in positions if getattr(p, 'magic', None) == magic_id]
    if not to_modify:
        logging.info("ℹ Geen posities gevonden met magic=%s om SL aan te passen", magic_id)
        return

    for pos in to_modify:
        try:
            pos_tp = float(getattr(pos, 'tp', 0) or 0)
        except Exception:
            pos_tp = 0

        matches_tp = False
        if tp_price is not None:
            # compare with small tolerance based on symbol point
            info = mt5.symbol_info(pos.symbol)
            point = info.point if info and hasattr(info, 'point') else 0.0001
            if abs(pos_tp - tp_price) <= point * 0.5:
                matches_tp = True

        else:
            # if no stored TP price, try to infer by ordering: choose the position with the smallest difference
            # between pos.tp and any tp in the stored signal for this symbol
            sig_for_symbol = last_signals_by_symbol.get(pos.symbol.upper())
            if sig_for_symbol:
                tps_list = sig_for_symbol.get('tps') or []
                for candidate in tps_list:
                    try:
                        if abs(pos_tp - float(candidate)) < 1e-8:
                            matches_tp = True
                            break
                    except Exception:
                        continue

        if not matches_tp:
            logging.info("ℹ Positie %s niet gekoppeld aan TP%d, overslaan", pos.ticket, tp_index)
            continue

        entry_price = getattr(pos, 'price_open', None)
        if entry_price is None:
            logging.info("ℹ Pos %s heeft geen entry price, sla over", pos.ticket)
            continue

        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": int(pos.ticket),
            "sl": float(entry_price),
            "symbol": pos.symbol,
        }
        # Preserve existing TP if present
        try:
            current_tp = getattr(pos, 'tp', None)
            if current_tp:
                req["tp"] = float(current_tp)
        except Exception:
            pass

        logging.info("📤 Modify SL (TP%d) request: %s", tp_index, req)

        if DEMO_MODE:
            logging.info("🟦 DEMO MODE → SL niet aangepast voor positie %s (would set to %s)", pos.ticket, entry_price)
            continue

        res = mt5.order_send(req)
        if res is None:
            logging.error("❌ order_send returned None when modifying SL for position %s", pos.ticket)
        elif res.retcode != mt5.TRADE_RETCODE_DONE:
            logging.error("❌ SL modify mislukt voor position %s: %s", pos.ticket, res)
        else:
            logging.info("✅ SL aangepast naar entry voor positie %s: %s", pos.ticket, res)

        time.sleep(0.2)


def watch_tp_and_modify(symbol, tp_price, side, magic_id, tp_index=1, poll_interval=1.0, stop_evt=None):
    """Background watcher: poll market price for symbol and when TP tp_price is reached
    for the given side, call modify_sl_to_entry(magic_id) to set SL->entry for the remaining positions.

    Parameters:
    - symbol: symbol string (e.g., 'XAUUSD')
    - tp_price: float price to wait for
    - side: 'BUY'|'SELL' indicating original side of the signal
    - magic_id: magic id to target positions
    - tp_index: which TP index this watcher is for (informational)
    - poll_interval: seconds between tick polls
    - stop_evt: threading.Event used to cancel the watcher early
    """
    logging.info("👀 Watcher gestart voor %s TP%d price=%s magic=%s", symbol, tp_index, tp_price, magic_id)
    try:
        while True:
            if isinstance(stop_evt, threading.Event) and stop_evt.is_set():
                logging.info("👋 Watcher geannuleerd voor %s", symbol)
                break

            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                time.sleep(poll_interval)
                continue

            price = tick.ask if side == 'BUY' else tick.bid

            triggered = False
            if side == 'BUY' and price >= float(tp_price):
                triggered = True
            if side == 'SELL' and price <= float(tp_price):
                triggered = True

            if triggered:
                logging.info("🔔 TP%d bereikt voor %s (price=%s). Voer SL->entry (incl. TP1) uit voor magic=%s", tp_index, symbol, price, magic_id)
                try:
                    modify_sl_to_entry(magic_id, include_tp1=True)
                except Exception as e:
                    logging.exception("❌ Fout tijdens modify_sl_to_entry in watcher: %s", e)
                break

            time.sleep(poll_interval)
    finally:
        # cleanup
        active_watchers.pop(symbol, None)
        logging.info("👀 Watcher for %s stopped", symbol)

async def handler(event):
    try:
        global last_magic, last_signal
        text = event.raw_text or ""
        logging.info("📨 Nieuw bericht ontvangen:\n%s", text)

        lower = text.lower()
        sig = parse_signal(text)

        # Check for close-commands first (specific commands handled)
        # Check for SL->entry commands (general and TP-specific). If the message contains
        # a new trading signal (sig != None) we defer SL->entry handling to the "new signal"
        # flow below so the new signal's magic is used.
        if (re.search(r"\bsl\b.*entry", lower) or "sl naar entry" in lower or "sl naar de entry" in lower or "sl to entry" in lower) and not sig:
            # try to parse a TP index if present (e.g. 'tp1', 'tp 1', 'tp:1')
            tp_match = re.search(r"tp\s*[:#\-]?\s*(\d+)", lower) or re.search(r"\btp(\d+)\b", lower)
            tp_index = None
            if tp_match:
                try:
                    tp_index = int(tp_match.group(1))
                except Exception:
                    tp_index = None

            # prefer symbol-specific last magic if available (XAUUSD)
            magic_to_use = last_magic_by_symbol.get("XAUUSD") or last_magic

            if magic_to_use is None:
                logging.info("ℹ Geen voorgaand signaal gevonden om SL naar entry aan te passen.")
                return

            if tp_index:
                # If message indicates waiting for TP hit, schedule watcher; otherwise modify immediately
                if should_wait_for_tp(lower, tp_index):
                    symbol_key = "XAUUSD"
                    sig_stored = last_signals_by_symbol.get(symbol_key)
                    side = sig_stored.get('side') if sig_stored else 'BUY'
                    tp_price = None
                    if sig_stored:
                        tps = sig_stored.get('tps') or []
                        if 1 <= tp_index <= len(tps):
                            tp_price = float(tps[tp_index - 1])

                    if tp_price is None:
                        logging.info("ℹ Geen TP%d prijs gevonden om op te wachten.", tp_index)
                        return
                    # Only start watcher for TP1 (user requested watcher only for the first TP)
                    if tp_index == 1:
                        prev = active_watchers.get(symbol_key)
                        if isinstance(prev, threading.Event):
                            prev.set()

                        stop_evt = threading.Event()
                        active_watchers[symbol_key] = stop_evt
                        th = threading.Thread(target=watch_tp_and_modify, args=(symbol_key, tp_price, side, magic_to_use, tp_index, 1.0, stop_evt), daemon=True)
                        th.start()
                        logging.info("🔔 Watcher gestart voor %s TP%d (price=%s) magic=%s", symbol_key, tp_index, tp_price, magic_to_use)
                    else:
                        logging.info("ℹ Watcher niet ondersteund voor TP%d; voer direct SL->entry voor die TP uit.", tp_index)
                        modify_sl_to_entry_for_tp(magic_to_use, tp_index, symbol_key="XAUUSD")
                else:
                    logging.info("🔔 'sl naar entry' for TP%d herkend. SL aanpassen naar entry voor magic=%s", tp_index, magic_to_use)
                    modify_sl_to_entry_for_tp(magic_to_use, tp_index, symbol_key="XAUUSD")
            else:
                logging.info("🔔 'sl naar entry' herkend. SL aanpassen naar entry voor magic=%s", magic_to_use)
                modify_sl_to_entry(magic_to_use)
            return
        if "fully close" in lower:
            logging.info("🔔 'fully close' herkend. Sluit alle open posities.")
            fully_close_positions()
            # clear last signal and wait for a new one
            last_magic = None
            last_signal = None
            return

        if "close near entry" in lower or "close near" in lower:
            if last_magic is None or last_signal is None:
                logging.info("ℹ Geen voorgaand signaal gevonden om 'close near entry' op toe te passen.")
                return

            logging.info("🔔 'close near entry' herkend. Sluit posities near entry voor magic=%s", last_magic)
            close_positions_near_entry(last_magic)
            last_magic = None
            last_signal = None
            return

        if re.search(r"\bclose\b", lower):
            if last_magic is None:
                logging.info("ℹ Geen voorgaand signaal gevonden om te sluiten.")
                return

            logging.info("🔔 'close' herkend. Sluit posities voor laatste signaal (magic=%s)", last_magic)
            close_positions_by_magic(last_magic)
            last_magic = None
            last_signal = None
            return

        if "reenter" in lower:
            # re-enter should replay the last XAUUSD signal specifically
            x_signal = last_signals_by_symbol.get("XAUUSD")
            if x_signal is None:
                logging.info("ℹ Geen voorgaand XAUUSD signaal gevonden om te re-enteren.")
                return

            logging.info("🔁 'reenter' herkend. Heruitvoeren laatst bekende XAUUSD signaal: %s", x_signal)
            # generate a new magic for the re-entered trades so they can be tracked/closed separately
            magic = generate_magic()
            last_magic = magic
            last_signal = x_signal
            last_signals_by_symbol["XAUUSD"] = x_signal
            last_magic_by_symbol["XAUUSD"] = magic
            place_order(x_signal, magic=magic)
            return

        # sig already parsed above
        if not sig:
            logging.info("ℹ Geen geldig signaal herkend.")
            return

        # New trading signal: generate a unique magic and store the signal
        magic = generate_magic()
        last_magic = magic
        last_signal = sig
        # store per-symbol so commands like 'reenter' can re-use the last XAUUSD signal
        symbol_key = sig.get("symbol", "").upper()
        if symbol_key:
            last_signals_by_symbol[symbol_key] = sig
            last_magic_by_symbol[symbol_key] = magic

        logging.info("🔍 Signaal herkend: %s (magic=%s)", sig, magic)
        place_order(sig, magic=magic)
        # Auto-start a TP1 watcher for every new signal that contains TP1
        # Skip auto-start when the same message also contains an explicit 'SL to entry' instruction
        # (to avoid starting two watchers in the same message which would cancel each other).
        try:
            if not (re.search(r"\bsl\b.*entry", lower) or "sl naar entry" in lower or "sl to entry" in lower):
                tps = sig.get('tps') or []
                if len(tps) >= 1:
                    tp1_price = float(tps[0])
                    side = sig.get('side', 'BUY')
                    symbol_key = sig.get('symbol', '').upper()

                    prev = active_watchers.get(symbol_key)
                    if isinstance(prev, threading.Event):
                        prev.set()

                    stop_evt = threading.Event()
                    active_watchers[symbol_key] = stop_evt
                    th = threading.Thread(target=watch_tp_and_modify, args=(symbol_key, tp1_price, side, magic, 1, 1.0, stop_evt), daemon=True)
                    th.start()
                    logging.info("🔔 Auto-watcher gestart voor %s TP1 (price=%s) magic=%s", symbol_key, tp1_price, magic)
        except Exception as e:
            logging.exception("❌ Fout bij starten van auto-watcher: %s", e)
        # If the same message asked to set SL to entry 'at TPx', schedule a watcher
        # Example phrase variants: 'sl to entry at tp1', 'sl naar entry bij tp1', 'sl naar entry op tp1'
        if re.search(r"\bsl\b.*entry", lower) or "sl naar entry" in lower or "sl to entry" in lower:
            tp_match = re.search(r"tp\s*[:#\-]?\s*(\d+)", lower) or re.search(r"\btp(\d+)\b", lower)
            tp_index = None
            if tp_match:
                try:
                    tp_index = int(tp_match.group(1))
                except Exception:
                    tp_index = None

            # start watcher when message indicates waiting for TP hit (supports 'if', 'when', 'at', etc.)
            if tp_index and should_wait_for_tp(lower, tp_index):
                tps = sig.get('tps') or []
                if 1 <= tp_index <= len(tps):
                    tp_price = float(tps[tp_index - 1])
                    side = sig.get('side', 'BUY')
                    symbol_key = sig.get('symbol', '').upper()
                    # Only start watcher for TP1 (user requested watcher only for the first TP)
                    if tp_index == 1:
                        # cancel any previous watcher for this symbol
                        prev = active_watchers.get(symbol_key)
                        if isinstance(prev, threading.Event):
                            prev.set()

                        stop_evt = threading.Event()
                        active_watchers[symbol_key] = stop_evt
                        th = threading.Thread(target=watch_tp_and_modify, args=(symbol_key, tp_price, side, magic, tp_index, 1.0, stop_evt), daemon=True)
                        th.start()
                        logging.info("🔔 Watcher gestart voor %s TP%d (price=%s) magic=%s", symbol_key, tp_index, tp_price, magic)
                    else:
                        logging.info("ℹ Watcher niet ondersteund voor TP%d in nieuw signaal; voer direct SL->entry voor die TP uit.", tp_index)
                        modify_sl_to_entry_for_tp(magic, tp_index, symbol_key=symbol_key)

    except Exception as e:
        logging.exception("❌ Fout in handler: %s", e)

# ------------------ MAIN ---------------------
def main():
    logging.info("🚀 Start Telethon client...")
    client.start(phone=PHONE_NUMBER)

    # Resolve the channel entity safely. Some users supply the visible title
    # instead of username/id which Telethon cannot resolve directly. Try direct
    # resolution first; if that fails list dialogs and attempt to find a match.
    loop = client.loop
    channel_entity = None
    try:
        channel_entity = loop.run_until_complete(client.get_entity(CHANNEL_NAME))
        logging.info("👂 Luisteren naar kanaal entity: %s", CHANNEL_NAME)
    except Exception as e:
        logging.warning("⚠ Kan '%s' niet direct resolven: %s. Dialogs ophalen...", CHANNEL_NAME, e)
        dialogs = loop.run_until_complete(client.get_dialogs())
        found = None
        for d in dialogs:
            ent = d.entity
            title = getattr(ent, "title", None)
            username = getattr(ent, "username", None)
            # exact title or username match (allow CHANNEL_NAME to be either)
            if title == CHANNEL_NAME or username == CHANNEL_NAME or (username and ("@" + username) == CHANNEL_NAME):
                found = ent
                break

        if found:
            channel_entity = found
            logging.info("ℹ Kanaal gevonden via dialogs: id=%s username=%s title=%s", getattr(found, 'id', None), getattr(found, 'username', None), getattr(found, 'title', None))
        else:
            logging.error("❌ Kan kanaal niet resolven. Beschikbare dialogs:")
            for d in dialogs:
                ent = d.entity
                logging.error("   id=%s username=%s title=%s", getattr(ent, 'id', None), getattr(ent, 'username', None), getattr(ent, 'title', None))
            raise SystemExit("Cannot resolve Telegram channel. Update CHANNEL_NAME to a username (e.g. @name) or numeric id.")

    # Register handler dynamically using the resolved entity to avoid resolving
    # at import time (which caused the ValueError).
    client.add_event_handler(handler, events.NewMessage(chats=channel_entity))
    logging.info("👂 Handler geregistreerd; wachten op berichten...")

    client.run_until_disconnected()

if __name__ == "__main__":
    main()