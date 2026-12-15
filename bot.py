import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------- TIMEZONES ----------------
UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))

# ---------------- CONFIG (VIA GITHUB SECRETS / ENV) ----------------
TWELVEDATA_API_KEY = os.environ["TWELVEDATA_API_KEY"].strip()
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
GIST_ID = os.environ["GIST_ID"].strip()
GIST_TOKEN = os.environ["GIST_TOKEN"].strip()

ACCOUNT_USD = float(os.getenv("ACCOUNT_USD", "50.0"))          # $50 = 5,000 USC
RISK_PCT = float(os.getenv("RISK_PCT", "2.0"))                 # 2% daily max SL
REWARD_PCT = float(os.getenv("REWARD_PCT", "5.0"))             # 5% single-trade TP
RR_RATIO = REWARD_PCT / RISK_PCT                               # 2.5
BE_RR = RR_RATIO / 2.0                                         # 1.25 (+2.5%)

# On Vantage MT5 Cent (USC), 1.00 Cent lot typically equals 1 oz (100 USC per $1 move).
# Verify "Contract Size" under XAUUSD Properties in MT5 Android before live trading.
CONTRACT_OZ_PER_LOT = float(os.getenv("CONTRACT_OZ_PER_LOT", "1.0"))
MIN_LOT = 0.01

MIN_SL_DIST = 3.50     # Minimum gold price SL ($3.50) to avoid M15 noise
MAX_SL_DIST = 8.00     # Skip setups requiring wider than $8.00 structural SL
MIN_M15_ATR = 1.20     # Skip dead-flat choppy sessions
MAX_SPIKE_MULT = 2.20  # Block news-whipsaw candles

GIST_FILENAME = "xauusd_state.json"
TEST_MODE = os.getenv("TEST_MODE", "false").lower() == "true"
FORCE_SCAN = os.getenv("FORCE_SCAN", "false").lower() == "true"


# ---------------- HTTP HELPERS ----------------
def http_json(url, method="GET", headers=None, payload=None):
    req_headers = {"User-Agent": "xauusd-alert-bot/1.0"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} on {url.split('?')[0]}: {body[:300]}") from None


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    http_json(
        url,
        method="POST",
        payload={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


# ---------------- PRIVATE GIST STATE ----------------
def default_state(today_ist):
    return {
        "date_ist": today_ist,
        "daily_sl_hit": False,
        "wins_today": 0,
        "be_scratches_today": 0,
        "eod_reminded": False,
        "last_signal_bar_utc": "",
        "active_trade": None,
    }


def load_state(today_ist):
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    gist = http_json(url, headers=headers)
    files = gist.get("files", {})
    if GIST_FILENAME not in files or not files[GIST_FILENAME].get("content"):
        return default_state(today_ist), True

    try:
        state = json.loads(files[GIST_FILENAME]["content"])
    except json.JSONDecodeError:
        return default_state(today_ist), True

    if state.get("date_ist") != today_ist:
        return default_state(today_ist), True

    return state, False


def save_state(state):
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    payload = {
        "files": {
            GIST_FILENAME: {
                "content": json.dumps(state, indent=2)
            }
        }
    }
    http_json(url, method="PATCH", headers=headers, payload=payload)


# ---------------- MARKET DATA (TWELVEDATA) ----------------
INTERVAL_MINUTES = {"5min": 5, "15min": 15, "1h": 60, "4h": 240}


def parse_dt_utc(dt_str):
    fmt = "%Y-%m-%d %H:%M:%S" if " " in dt_str else "%Y-%m-%d"
    return datetime.strptime(dt_str, fmt).replace(tzinfo=UTC)


def fetch_candles(interval, outputsize, now_utc, include_forming=False):
    params = urllib.parse.urlencode(
        {
            "symbol": "XAU/USD",
            "interval": interval,
            "outputsize": outputsize,
            "timezone": "UTC",
            "order": "ASC",
            "apikey": TWELVEDATA_API_KEY,
        }
    )
    url = f"https://api.twelvedata.com/time_series?{params}"
    data = http_json(url)
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"TwelveData error ({interval}): {data.get('message', data)}")

    mins = INTERVAL_MINUTES[interval]
    bars = []
    for row in data["values"]:
        dt = parse_dt_utc(row["datetime"])
        if not include_forming and (dt + timedelta(minutes=mins)) > now_utc:
            continue
        bars.append(
            {
                "dt": dt,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume") or 0.0),
            }
        )
    bars.sort(key=lambda b: b["dt"])
    return bars


# ---------------- INDICATORS ----------------
def calc_ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    out = [None] * (period - 1)
    ema = sum(values[:period]) / period
    out.append(ema)
    for v in values[period:]:
        ema = (v - ema) * k + ema
        out.append(ema)
    return out


def calc_atr(bars, period=14):
    if len(bars) <= period:
        return 0.0
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def calc_intraday_fair_value(bars):
    """Uses intraday VWAP if spot feed includes volume; otherwise TWAP."""
    cur_date = bars[-1]["dt"].date()
    day_bars = [b for b in bars if b["dt"].date() == cur_date]
    if not day_bars:
        day_bars = bars[-16:]
    total_vol = sum(b["volume"] for b in day_bars)
    if total_vol > 0:
        num = sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"] for b in day_bars)
        return num / total_vol, "VWAP"
    twap = sum((b["high"] + b["low"] + b["close"]) / 3.0 for b in day_bars) / len(day_bars)
    return twap, "TWAP"


# ---------------- H4 SUPPORT & RESISTANCE FILTER ----------------
def cluster_levels(levels, tolerance):
    if not levels:
        return []
    levels = sorted(levels)
    clusters = [[levels[0]]]
    for lvl in levels[1:]:
        if abs(lvl - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(lvl)
        else:
            clusters.append([lvl])
    return [sum(c) / len(c) for c in clusters]


def check_h4_reversal_safety(direction, entry, sl, tp_dist, h4_bars):
    recent = h4_bars[-50:]
    h4_atr = calc_atr(recent, 14)
    zone_pad = 0.30 * h4_atr

    res_raw, sup_raw = [], []
    for i in range(2, len(recent) - 2):
        h = recent[i]["high"]
        l = recent[i]["low"]
        if (
            h > recent[i - 1]["high"]
            and h >= recent[i - 2]["high"]
            and h > recent[i + 1]["high"]
            and h >= recent[i + 2]["high"]
        ):
            res_raw.append(h)
        if (
            l < recent[i - 1]["low"]
            and l <= recent[i - 2]["low"]
            and l < recent[i + 1]["low"]
            and l <= recent[i + 2]["low"]
        ):
            sup_raw.append(l)

    # Include recent 20-bar H4 extremes
    last_20 = recent[-20:]
    res_raw.append(max(b["high"] for b in last_20))
    sup_raw.append(min(b["low"] for b in last_20))

    res_zones = cluster_levels(res_raw, 0.25 * h4_atr)
    sup_zones = cluster_levels(sup_raw, 0.25 * h4_atr)

    above_res = [r for r in res_zones if r >= entry - zone_pad]
    below_sup = [s for s in sup_zones if s <= entry + zone_pad]
    nearest_res = min(above_res) if above_res else None
    nearest_sup = max(below_sup) if below_sup else None

    min_clearance = max(4.0, 0.80 * tp_dist)

    if direction == "BUY":
        if nearest_res is not None and (nearest_res - entry) < min_clearance:
            return False, f"H4 resistance at {nearest_res:.2f} too close", nearest_sup, nearest_res, False
        for b in recent[-2:]:
            rng = b["high"] - b["low"]
            if rng <= 0:
                continue
            upper_wick = b["high"] - max(b["open"], b["close"])
            near_res = nearest_res is not None and b["high"] >= (nearest_res - zone_pad)
            if upper_wick >= 0.45 * rng and (near_res or b["close"] < b["open"]):
                return False, "Active H4 upper-wick rejection", nearest_sup, nearest_res, False
        sl_protected = nearest_sup is not None and (entry - nearest_sup) <= (entry - sl) + zone_pad
        return True, "Clear path below H4 resistance", nearest_sup, nearest_res, sl_protected

    # SELL
    if nearest_sup is not None and (entry - nearest_sup) < min_clearance:
        return False, f"H4 support at {nearest_sup:.2f} too close", nearest_sup, nearest_res, False
    for b in recent[-2:]:
        rng = b["high"] - b["low"]
        if rng <= 0:
            continue
        lower_wick = min(b["open"], b["close"]) - b["low"]
        near_sup = nearest_sup is not None and b["low"] <= (nearest_sup + zone_pad)
        if lower_wick >= 0.45 * rng and (near_sup or b["close"] > b["open"]):
            return False, "Active H4 lower-wick rejection", nearest_sup, nearest_res, False
    sl_protected = nearest_res is not None and (nearest_res - entry) <= (sl - entry) + zone_pad
    return True, "Clear path above H4 support", nearest_sup, nearest_res, sl_protected


# ---------------- ACTIVE TRADE MONITORING (EVERY 5 MIN) ----------------
def monitor_active_trade(state, now_utc, now_ist):
    trade = state["active_trade"]
    opened_dt = datetime.fromisoformat(trade["opened_at_utc"])
    m5_bars = fetch_candles("5min", 60, now_utc, include_forming=True)
    relevant = [b for b in m5_bars if b["dt"] >= opened_dt]

    changed = False
    direction = trade["direction"]
    entry = trade["entry"]
    sl = trade["sl"]
    tp = trade["tp"]
    be_trigger = trade["be_trigger"]

    for bar in relevant:
        if not trade["be_alerted"]:
            sl_hit = (bar["low"] <= sl) if direction == "BUY" else (bar["high"] >= sl)
            tp_hit = (bar["high"] >= tp) if direction == "BUY" else (bar["low"] <= tp)
            be_hit = (bar["high"] >= be_trigger) if direction == "BUY" else (bar["low"] <= be_trigger)

            if sl_hit:
                state["active_trade"] = None
                state["daily_sl_hit"] = True
                send_telegram(
                    f"<b>STOP LOSS HIT — SCANNER PAUSED</b>\n"
                    f"XAUUSD {direction} hit SL at <b>{sl:.2f}</b> (-{RISK_PCT:.1f}% / -{ACCOUNT_USD * RISK_PCT:.0f} USC).\n"
                    f"Daily 2% loss limit reached. Scanning resumes tomorrow at 10:00 AM IST."
                )
                return True

            if tp_hit:
                state["active_trade"] = None
                state["wins_today"] += 1
                send_telegram(
                    f"<b>TAKE PROFIT HIT (+{REWARD_PCT:.1f}%)</b>\n"
                    f"XAUUSD {direction} reached TP at <b>{tp:.2f}</b> (+{ACCOUNT_USD * REWARD_PCT:.0f} USC).\n"
                    f"Wins today: {state['wins_today']} | Scanner stays active until 8:30 PM IST."
                )
                return True

            if be_hit:
                trade["be_alerted"] = True
                changed = True
                send_telegram(
                    f"<b>MOVE SL TO BREAKEVEN</b>\n"
                    f"XAUUSD {direction} reached +{REWARD_PCT / 2:.1f}% (1:{BE_RR:.2f} R:R at {be_trigger:.2f}).\n"
                    f"Move your MT5 SL to Entry: <b>{entry:.2f}</b> (TP remains {tp:.2f})."
                )
        else:
            be_scratch = (bar["low"] <= entry) if direction == "BUY" else (bar["high"] >= entry)
            tp_hit = (bar["high"] >= tp) if direction == "BUY" else (bar["low"] <= tp)

            if be_scratch:
                state["active_trade"] = None
                state["be_scratches_today"] += 1
                send_telegram(
                    f"<b>BREAKEVEN HIT (0% SCRATCH)</b>\n"
                    f"XAUUSD {direction} returned to entry <b>{entry:.2f}</b>.\n"
                    f"Daily 2% SL budget untouched — scanner will continue looking for setups."
                )
                return True

            if tp_hit:
                state["active_trade"] = None
                state["wins_today"] += 1
                send_telegram(
                    f"<b>TAKE PROFIT HIT (+{REWARD_PCT:.1f}%)</b>\n"
                    f"XAUUSD {direction} reached TP at <b>{tp:.2f}</b> (+{ACCOUNT_USD * REWARD_PCT:.0f} USC).\n"
                    f"Wins today: {state['wins_today']} | Scanner stays active until 8:30 PM IST."
                )
                return True

    # 8:45 PM IST close-all reminder
    if state["active_trade"] and not state["eod_reminded"]:
        if (now_ist.hour == 20 and now_ist.minute >= 45) or now_ist.hour >= 21:
            state["eod_reminded"] = True
            changed = True
            send_telegram(
                f"<b>8:45 PM IST INTRADAY CUTOFF REMINDER</b>\n"
                f"Active XAUUSD {direction} (Entry {entry:.2f} | SL {sl:.2f} | TP {tp:.2f}).\n"
                f"Close manually before 9:00 PM IST to avoid overnight exposure."
            )

    return changed


# ---------------- ENTRY SCANNER (H4 -> H1 -> M15) ----------------
def scan_for_setup(state, now_utc, now_ist):
    h4_bars = fetch_candles("4h", 60, now_utc, include_forming=False)
    h1_bars = fetch_candles("1h", 80, now_utc, include_forming=False)
    m15_bars = fetch_candles("15min", 100, now_utc, include_forming=False)

    if len(h4_bars) < 25 or len(h1_bars) < 55 or len(m15_bars) < 30:
        print("Insufficient closed candle history.")
        return False

    c = m15_bars[-1]
    prev = m15_bars[-2]
    bar_id = c["dt"].isoformat()
    if state.get("last_signal_bar_utc") == bar_id:
        print("Already signaled this M15 candle.")
        return False

    # 1. H1 Trend Filter (20 EMA vs 50 EMA)
    h1_closes = [b["close"] for b in h1_bars]
    h1_ema20 = calc_ema(h1_closes, 20)[-1]
    h1_ema50 = calc_ema(h1_closes, 50)[-1]
    h1_close = h1_closes[-1]

    if h1_close > h1_ema50 and h1_ema20 > h1_ema50:
        direction = "BUY"
    elif h1_close < h1_ema50 and h1_ema20 < h1_ema50:
        direction = "SELL"
    else:
        print("No clear H1 EMA trend alignment.")
        return False

    # 2. M15 Volatility & Whipsaw Guard
    m15_atr = calc_atr(m15_bars, 14)
    candle_rng = c["high"] - c["low"]
    if m15_atr < MIN_M15_ATR:
        print(f"Skipped: M15 ATR too low ({m15_atr:.2f}).")
        return False
    if candle_rng <= 0 or candle_rng > MAX_SPIKE_MULT * m15_atr:
        print(f"Skipped: M15 whipsaw candle ({candle_rng:.2f} vs ATR {m15_atr:.2f}).")
        return False

    # 3. M15 Pullback (20 EMA / Fair Value) + Rejection/Engulfing + RSI(14)
    m15_closes = [b["close"] for b in m15_bars]
    m15_ema20 = calc_ema(m15_closes, 20)[-1]
    fair_val, fv_label = calc_intraday_fair_value(m15_bars)
    rsi = calc_rsi(m15_closes, 14)

    body = abs(c["close"] - c["open"])
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]

    if direction == "BUY":
        pulled_back = (
            min(c["low"], prev["low"]) <= max(m15_ema20, fair_val) + 0.35 * m15_atr
            and c["close"] > m15_ema20
        )
        rejection = (
            c["close"] > c["open"]
            and lower_wick >= 0.40 * candle_rng
            and (c["high"] - c["close"]) <= 0.45 * candle_rng
        )
        engulfing = (
            c["close"] > c["open"]
            and prev["close"] < prev["open"]
            and c["close"] >= prev["open"]
            and c["open"] <= prev["close"]
            and body >= 0.45 * candle_rng
        )
        rsi_ok = 40.0 <= rsi <= 62.0
    else:
        pulled_back = (
            max(c["high"], prev["high"]) >= min(m15_ema20, fair_val) - 0.35 * m15_atr
            and c["close"] < m15_ema20
        )
        rejection = (
            c["close"] < c["open"]
            and upper_wick >= 0.40 * candle_rng
            and (c["close"] - c["low"]) <= 0.45 * candle_rng
        )
        engulfing = (
            c["close"] < c["open"]
            and prev["close"] > prev["open"]
            and c["close"] <= prev["open"]
            and c["open"] >= prev["close"]
            and body >= 0.45 * candle_rng
        )
        rsi_ok = 38.0 <= rsi <= 60.0

    if not (pulled_back and (rejection or engulfing) and rsi_ok):
        print(f"No M15 trigger ({direction} | pullback={pulled_back}, candle={rejection or engulfing}, rsi={rsi:.1f}).")
        return False

    trigger_type = "Rejection" if rejection else "Engulfing"

    # 4. Structural SL & Practical TP (1:2.5 R:R)
    entry = c["close"]
    if direction == "BUY":
        swing_low = min(b["low"] for b in m15_bars[-6:])
        sl_dist = entry - (swing_low - 0.50 * m15_atr)
    else:
        swing_high = max(b["high"] for b in m15_bars[-6:])
        sl_dist = (swing_high + 0.50 * m15_atr) - entry

    if sl_dist > MAX_SL_DIST:
        print(f"Skipped: Structural SL too wide (${sl_dist:.2f} > ${MAX_SL_DIST:.2f}).")
        return False
    sl_dist = max(sl_dist, MIN_SL_DIST)
    tp_dist = round(sl_dist * RR_RATIO, 2)
    be_dist = round(sl_dist * BE_RR, 2)

    if direction == "BUY":
        sl = round(entry - sl_dist, 2)
        tp = round(entry + tp_dist, 2)
        be_trigger = round(entry + be_dist, 2)
    else:
        sl = round(entry + sl_dist, 2)
        tp = round(entry - tp_dist, 2)
        be_trigger = round(entry - be_dist, 2)

    # 5. H4 Support & Resistance Reversal-to-SL Check
    h4_ok, h4_note, near_sup, near_res, sl_protected = check_h4_reversal_safety(
        direction, entry, sl, tp_dist, h4_bars
    )
    if not h4_ok:
        print(f"Blocked by H4 S&R filter: {h4_note}")
        return False

    # 6. Vantage Cent Lot Size (Rounded DOWN so risk never exceeds 2%)
    max_risk_usd = ACCOUNT_USD * (RISK_PCT / 100.0)
    raw_lots = max_risk_usd / (sl_dist * CONTRACT_OZ_PER_LOT)
    lots = math.floor(raw_lots * 100.0) / 100.0
    if lots < MIN_LOT:
        print(f"Skipped: Calculated lot {raw_lots:.4f} below minimum {MIN_LOT}.")
        return False

    actual_risk_usc = lots * sl_dist * CONTRACT_OZ_PER_LOT * 100.0
    actual_reward_usc = lots * tp_dist * CONTRACT_OZ_PER_LOT * 100.0

    # Save active trade & notify Telegram
    opened_at_utc = (c["dt"] + timedelta(minutes=15)).isoformat()
    state["last_signal_bar_utc"] = bar_id
    state["active_trade"] = {
        "direction": direction,
        "entry": round(entry, 2),
        "sl": sl,
        "tp": tp,
        "be_trigger": be_trigger,
        "sl_dist": round(sl_dist, 2),
        "lots": lots,
        "be_alerted": False,
        "opened_at_utc": opened_at_utc,
    }

    sup_str = f"{near_sup:.2f}" if near_sup else "N/A"
    res_str = f"{near_res:.2f}" if near_res else "N/A"
    prot_str = "Yes (H4 zone behind SL)" if sl_protected else "Standard M15 swing"

    msg = (
        f"<b>XAUUSD {direction} SETUP (Vantage Cent)</b>\n"
        f"Time: {now_ist.strftime('%I:%M %p IST')} | Trigger: M15 {trigger_type} ({fv_label})\n\n"
        f"<b>Entry (approx):</b> {entry:.2f}\n"
        f"<b>Stop Loss:</b> {sl:.2f} (${sl_dist:.2f})\n"
        f"<b>Take Profit:</b> {tp:.2f} (${tp_dist:.2f})\n"
        f"<b>Breakeven Alert At:</b> {be_trigger:.2f}\n\n"
        f"<b>Cent Lot Size:</b> <b>{lots:.2f}</b>\n"
        f"<b>Est. Risk / Reward:</b> -{actual_risk_usc:.0f} USC / +{actual_reward_usc:.0f} USC (1:{RR_RATIO:.1f})\n\n"
        f"<b>H4 S&amp;R Check:</b> {h4_note}\n"
        f"Nearest H4 Sup: {sup_str} | Res: {res_str}\n"
        f"SL Backing: {prot_str}\n\n"
        f"<i>Check live Vantage spread in MT5 Android before executing.</i>"
    )
    send_telegram(msg)
    print(f"Signal sent: {direction} @ {entry:.2f}, SL {sl:.2f}, TP {tp:.2f}, Lots {lots:.2f}")
    return True


# ---------------- MAIN ----------------
def main():
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(IST)
    today_ist = now_ist.strftime("%Y-%m-%d")

    if TEST_MODE:
        state, _ = load_state(today_ist)
        m5 = fetch_candles("5min", 3, now_utc, include_forming=True)
        latest_px = m5[-1]["close"] if m5 else 0.0
        send_telegram(
            f"<b>XAUUSD Bot Connection Test OK</b>\n"
            f"Time: {now_ist.strftime('%Y-%m-%d %I:%M %p IST')}\n"
            f"Spot XAU/USD: <b>{latest_px:.2f}</b>\n"
            f"Private Gist: Connected (Daily SL Hit: {state['daily_sl_hit']})\n"
            f"Account Config: ${ACCOUNT_USD:.0f} ({ACCOUNT_USD * 100:.0f} USC) | Risk {RISK_PCT}% | TP {REWARD_PCT}%"
        )
        print("Test message sent successfully.")
        return

    # Skip weekends (Sat=5, Sun=6)
    if now_ist.weekday() >= 5 and not FORCE_SCAN:
        print("Weekend — skipping.")
        return

    # Active hours: 10:00 AM to 9:00 PM IST
    mins_ist = now_ist.hour * 60 + now_ist.minute
    if not (600 <= mins_ist <= 1265) and not FORCE_SCAN:
        print(f"Outside 10:00 AM - 9:00 PM IST ({now_ist.strftime('%H:%M IST')}).")
        return

    state, state_changed = load_state(today_ist)

    # Monitor active trade every 5 minutes
    if state.get("active_trade"):
        if monitor_active_trade(state, now_utc, now_ist):
            state_changed = True
        if state_changed:
            save_state(state)
        return

    # Respect strict daily 2% SL lockout
    if state.get("daily_sl_hit"):
        print("Daily 2% SL already hit today — paused until tomorrow.")
        if state_changed:
            save_state(state)
        return

    # Stop scanning for new entries after 8:30 PM IST (20:30 = 1230 mins)
    if mins_ist >= 1230 and not FORCE_SCAN:
        print("Past 8:30 PM IST new-entry cutoff.")
        if state_changed:
            save_state(state)
        return

    # Scan full H4 -> H1 -> M15 setup right after each M15 candle close
    if (now_ist.minute % 15 <= 4) or FORCE_SCAN:
        if scan_for_setup(state, now_utc, now_ist):
            state_changed = True
    else:
        print(f"No active trade; waiting for next M15 close ({now_ist.strftime('%H:%M IST')}).")

    if state_changed:
        save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Bot error: {exc}", file=sys.stderr)
        sys.exit(1)
