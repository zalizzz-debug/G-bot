import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))

# ==================== EDITABLE SETTINGS ====================
CFG = {
    # Account & Risk (Vantage Cent: $50 = 5,000 USC, 1.00 Cent lot = 1 oz)
    "symbol": "XAU/USD",
    "account_usd": float(os.getenv("ACCOUNT_USD") or "50.0"),
    "risk_pct": float(os.getenv("RISK_PCT") or "2.0"),
    "reward_pct": float(os.getenv("REWARD_PCT") or "5.0"),
    "contract_oz": float(os.getenv("CONTRACT_OZ_PER_LOT") or "1.0"),
    "min_lot": 0.01,
    "max_be_scratches": 2,     # Pause new scans after N BE scratches (chop filter)

    # Session Windows (IST minutes from midnight)
    "start_ist": 10 * 60,            # 10:00 AM
    "new_entry_end": 19 * 60 + 30,   # 7:30 PM (leaves 90m before 9 PM close)
    "eod_remind": 20 * 60 + 45,      # 8:45 PM
    "stop_ist": 21 * 60 + 5,         # 9:05 PM
    "us_news_warn_ist": [(17 * 60 + 45, 18 * 60 + 15), (18 * 60 + 45, 19 * 60 + 15)],

    # H1 Trend & M15 Entry Filters
    "h1_min_sep_atr": 0.25,    # Min |EMA20 - EMA50| in H1 ATR (anti-chop)
    "h1_max_ext_atr": 2.00,    # Max |Close - EMA20| in H1 ATR (anti-chase)
    "min_m15_atr": 2.20,       # Skip dead Asian ranges ($)
    "max_spike_atr": 2.40,     # Max M15 bar range / ATR
    "pb_e20_atr": 0.35,        # Pullback tolerance to M15 EMA20
    "pb_fv_atr": 0.25,         # Pullback tolerance to VWAP/TWAP
    "max_chase_atr": 1.20,     # Max M15 close distance from EMA20

    # SL, TP & Breakeven
    "min_sl": 4.00,            # Absolute SL floor ($)
    "min_sl_atr": 1.00,        # Volatility-scaled SL floor (x M15 ATR)
    "max_sl": 18.00,           # Base max SL ($), scales to hard_max_sl
    "hard_max_sl": 28.00,      # Hard intraday SL ceiling ($)
    "be_rr": 1.50,             # R:R trigger to move SL to BE
    "be_pad": 0.30,            # Spread buffer added to BE SL ($)

    "gist_file": "xauusd_state.json",
}
RR = CFG["reward_pct"] / CFG["risk_pct"]

# ==================== SECRETS & FLAGS ====================
TD_KEY = os.environ["TWELVEDATA_API_KEY"].strip()
TG_TOKEN = "".join(os.environ["TELEGRAM_BOT_TOKEN"].split()).removeprefix("bot")
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"].strip()
GIST_ID = os.environ["GIST_ID"].strip()
GIST_TOKEN = os.environ["GIST_TOKEN"].strip()
TEST_MODE = (os.getenv("TEST_MODE") or "false").lower() == "true"
FORCE_SCAN = (os.getenv("FORCE_SCAN") or "false").lower() == "true"

MINS = {"5min": 5, "15min": 15, "1h": 60, "4h": 240}


# ==================== HTTP, TELEGRAM & GIST ====================
def http_json(url, method="GET", headers=None, payload=None):
    hdrs = {"User-Agent": "xauusd-bot/2.0", **(headers or {})}
    data = json.dumps(payload).encode() if payload is not None else None
    if data:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} on {url.split('?')[0]}: {e.read().decode(errors='replace')[:300]}") from None


def send_tg(text):
    http_json(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        method="POST",
        payload={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
    )


def gist_headers():
    return {"Authorization": f"Bearer {GIST_TOKEN}", "Accept": "application/vnd.github+json"}


def load_state(today_ist):
    files = http_json(f"https://api.github.com/gists/{GIST_ID}", headers=gist_headers()).get("files", {})
    raw = files.get(CFG["gist_file"], {}).get("content", "")
    try:
        st = json.loads(raw)
        if st.get("date_ist") == today_ist:
            st.setdefault("last_scanned_bar_utc", "")
            st.setdefault("be_scratches_today", 0)
            return st, False
    except json.JSONDecodeError:
        pass
    return {
        "date_ist": today_ist, "daily_sl_hit": False, "wins_today": 0,
        "be_scratches_today": 0, "eod_reminded": False,
        "last_signal_bar_utc": "", "last_scanned_bar_utc": "", "active_trade": None,
    }, True


def save_state(state):
    clean = {k: v for k, v in state.items() if not k.startswith("_")}
    http_json(
        f"https://api.github.com/gists/{GIST_ID}",
        method="PATCH",
        headers=gist_headers(),
        payload={"files": {CFG["gist_file"]: {"content": json.dumps(clean, indent=2)}}},
    )


# ==================== MARKET DATA & INDICATORS ====================
def fetch_candles(interval, size, now_utc, include_forming=False):
    q = urllib.parse.urlencode({
        "symbol": CFG["symbol"], "interval": interval, "outputsize": size,
        "timezone": "UTC", "order": "ASC", "apikey": TD_KEY,
    })
    data = http_json(f"https://api.twelvedata.com/time_series?{q}")
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"TwelveData ({interval}): {data.get('message', data)}")

    bars = []
    for r in data["values"]:
        fmt = "%Y-%m-%d %H:%M:%S" if " " in r["datetime"] else "%Y-%m-%d"
        dt = datetime.strptime(r["datetime"], fmt).replace(tzinfo=UTC)
        if not include_forming and dt + timedelta(minutes=MINS[interval]) > now_utc:
            continue
        bars.append({
            "dt": dt, "open": float(r["open"]), "high": float(r["high"]),
            "low": float(r["low"]), "close": float(r["close"]), "volume": float(r.get("volume") or 0.0),
        })
    return sorted(bars, key=lambda b: b["dt"])


def ema(vals, p):
    if len(vals) < p:
        return None
    k, e = 2.0 / (p + 1), sum(vals[:p]) / p
    for v in vals[p:]:
        e = (v - e) * k + e
    return e


def atr(bars, p=14):
    if len(bars) <= p:
        return 0.0
    trs = [max(b["high"] - b["low"], abs(b["high"] - bars[i]["close"]), abs(b["low"] - bars[i]["close"]))
           for i, b in enumerate(bars[1:])]
    val = sum(trs[:p]) / p
    for tr in trs[p:]:
        val = (val * (p - 1) + tr) / p
    return val


def rsi(closes, p=14):
    if len(closes) <= p:
        return 50.0
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    g, l = [max(d, 0.0) for d in diffs], [max(-d, 0.0) for d in diffs]
    ag, al = sum(g[:p]) / p, sum(l[:p]) / p
    for gv, lv in zip(g[p:], l[p:]):
        ag, al = (ag * (p - 1) + gv) / p, (al * (p - 1) + lv) / p
    return 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))


def fair_value(bars):
    day = [b for b in bars if b["dt"].date() == bars[-1]["dt"].date()] or bars[-16:]
    vol = sum(b["volume"] for b in day)
    typ = [(b["high"] + b["low"] + b["close"]) / 3.0 for b in day]
    if vol > 0:
        return sum(t * b["volume"] for t, b in zip(typ, day)) / vol, "VWAP"
    return sum(typ) / len(day), "TWAP"


# ==================== H4 S&R CONTEXT (WARNING-ONLY) ====================
def cluster(levels, tol):
    if not levels:
        return []
    groups = [[sorted(levels)[0]]]
    for lvl in sorted(levels)[1:]:
        mean_val = sum(groups[-1]) / len(groups[-1])
        if abs(lvl - mean_val) <= tol:
            groups[-1].append(lvl)
        else:
            groups.append([lvl])
    return [sum(g) / len(g) for g in groups]


def h4_context(side, entry, sl, be_dist, tp_dist, h4):
    """Warning-only H4 structure check. Never blocks trade execution."""
    if len(h4) < 55:
        return [], None, None, "M15 swing"

    rec, is_buy = h4[-50:], side == "BUY"
    h4_atr = atr(rec, 14)
    if h4_atr <= 0:
        return [], None, None, "M15 swing"

    # Unified swing highs & lows capture S/R flip zones
    pivots = [max(b["high"] for b in rec[-20:]), min(b["low"] for b in rec[-20:])]
    for i in range(2, len(rec) - 2):
        h, l = rec[i]["high"], rec[i]["low"]
        if h > rec[i - 1]["high"] and h >= rec[i - 2]["high"] and h > rec[i + 1]["high"] and h >= rec[i + 2]["high"]:
            pivots.append(h)
        if l < rec[i - 1]["low"] and l <= rec[i - 2]["low"] and l < rec[i + 1]["low"] and l <= rec[i + 2]["low"]:
            pivots.append(l)

    zones = cluster(pivots, 0.25 * h4_atr)
    near_r = min([z for z in zones if z > entry], default=None)
    near_s = max([z for z in zones if z < entry], default=None)
    target_z, shield_z = (near_r, near_s) if is_buy else (near_s, near_r)

    warnings, last = [], rec[-1]
    h4_e50 = ema([b["close"] for b in h4], 50)
    if h4_e50 and ((is_buy and last["close"] < h4_e50) or (not is_buy and last["close"] > h4_e50)):
        warnings.append(f"Counter-H4 bias (EMA50 {h4_e50:.2f})")

    if target_z is not None:
        room = abs(target_z - entry)
        if room < max(4.0, be_dist):
            warnings.append(f"HIGH: H4 zone {target_z:.2f} (${room:.2f}) blocks BE")
        elif room < 0.85 * tp_dist:
            warnings.append(f"MOD: H4 zone {target_z:.2f} (${room:.2f}) before TP")

    last_rng = last["high"] - last["low"]
    if last_rng > 0:
        opp_w = (last["high"] - max(last["open"], last["close"])) if is_buy else (min(last["open"], last["close"]) - last["low"])
        opp_bar = (last["close"] < last["open"]) if is_buy else (last["close"] > last["open"])
        if opp_w >= 0.55 * last_rng or (opp_w >= 0.45 * last_rng and opp_bar):
            warnings.append("Last H4 printed heavy rejection wick")

    pad, sl_backing = 0.25 * h4_atr, "M15 swing"
    if shield_z is not None:
        if (sl <= shield_z < entry) if is_buy else (entry < shield_z <= sl):
            sl_backing = f"H4 zone ({shield_z:.2f} shields SL)"
        elif ((sl - pad) <= shield_z < sl) if is_buy else (sl < shield_z <= (sl + pad)):
            sl_backing = "M15 swing (exposed)"
            warnings.append(f"SL ({sl:.2f}) sits just inside H4 zone {shield_z:.2f} (stop-hunt risk)")

    return warnings, near_s, near_r, sl_backing


# ==================== TRADE MONITOR (5 MIN) ====================
def monitor_trade(state, now_utc, now_ist):
    t = state["active_trade"]
    opened = datetime.fromisoformat(t["opened_at_utc"])
    be_dt = datetime.fromisoformat(t["be_alerted_at_utc"]) if t.get("be_alerted_at_utc") else None
    bars = [b for b in fetch_candles("5min", 150, now_utc, True) if b["dt"] >= opened]

    changed, side = False, t["direction"]
    is_buy = side == "BUY"
    entry, sl, tp, be = t["entry"], t["sl"], t["tp"], t["be_trigger"]
    be_sl = t.get("be_sl", entry)
    risk_usc = t.get("actual_risk_usc", CFG["account_usd"] * CFG["risk_pct"])
    rew_usc = t.get("actual_reward_usc", CFG["account_usd"] * CFG["reward_pct"])
    print(f"Monitor {side} @ {entry:.2f} (SL {sl:.2f} | BE {be:.2f} | TP {tp:.2f} | bars={len(bars)})")

    for b in bars:
        is_closed = b["dt"] + timedelta(minutes=5) <= now_utc
        tp_hit = (b["high"] >= tp) if is_buy else (b["low"] <= tp)

        if not t["be_alerted"]:
            sl_hit = (b["low"] <= sl) if is_buy else (b["high"] >= sl)
            be_hit = is_closed and ((b["high"] >= be) if is_buy else (b["low"] <= be))
            if sl_hit:
                state["active_trade"], state["daily_sl_hit"] = None, True
                send_tg(f"<b>STOP LOSS HIT — PAUSED</b>\nXAUUSD {side} hit SL <b>{sl:.2f}</b> (-{risk_usc:.0f} USC).\nResumes tomorrow 10:00 AM IST.")
                return True
            if tp_hit:
                state["active_trade"], state["wins_today"] = None, state["wins_today"] + 1
                send_tg(f"<b>TAKE PROFIT HIT (+{CFG['reward_pct']:.1f}%)</b>\nXAUUSD {side} hit TP <b>{tp:.2f}</b> (+{rew_usc:.0f} USC).\nWins today: {state['wins_today']}")
                return True
            if be_hit:
                t["be_alerted"], t["be_alerted_at_utc"], be_dt, changed = True, b["dt"].isoformat(), b["dt"], True
                send_tg(f"<b>MOVE SL TO BREAKEVEN</b>\nXAUUSD {side} closed past {be:.2f} (1:{CFG['be_rr']:.2f} R:R).\nMove MT5 SL to <b>{be_sl:.2f}</b> (TP {tp:.2f}).")
        else:
            if be_dt and b["dt"] <= be_dt:
                continue
            scratch = (b["low"] <= be_sl) if is_buy else (b["high"] >= be_sl)
            if scratch:
                state["active_trade"], state["be_scratches_today"] = None, state["be_scratches_today"] + 1
                paused = " (Chop cap hit — paused)" if state["be_scratches_today"] >= CFG["max_be_scratches"] else " (Scanner active)"
                send_tg(f"<b>BREAKEVEN HIT (0% SCRATCH)</b>\nXAUUSD {side} returned to <b>{be_sl:.2f}</b>.{paused}")
                return True
            if tp_hit:
                state["active_trade"], state["wins_today"] = None, state["wins_today"] + 1
                send_tg(f"<b>TAKE PROFIT HIT (+{CFG['reward_pct']:.1f}%)</b>\nXAUUSD {side} hit TP <b>{tp:.2f}</b> (+{rew_usc:.0f} USC).\nWins today: {state['wins_today']}")
                return True

    mins_ist = now_ist.hour * 60 + now_ist.minute
    if state["active_trade"] and not state["eod_reminded"] and mins_ist >= CFG["eod_remind"]:
        state["eod_reminded"], changed = True, True
        send_tg(f"<b>8:45 PM IST CUTOFF REMINDER</b>\nActive XAUUSD {side} (Entry {entry:.2f} | SL {sl:.2f} | TP {tp:.2f}). Close before 9:00 PM IST.")
    return changed


# ==================== ENTRY SCANNER (H1 -> M15 + H4 WARNINGS) ====================
def scan_setup(state, now_utc, now_ist):
    m15 = fetch_candles("15min", 100, now_utc)
    if len(m15) < 30:
        print(f"Skip: insufficient M15 bars ({len(m15)})")
        return False

    c, prev = m15[-1], m15[-2]
    bar_id = c["dt"].isoformat()
    if (not FORCE_SCAN and state.get("last_scanned_bar_utc") == bar_id) or state.get("last_signal_bar_utc") == bar_id:
        print(f"[{bar_id}] Already scanned/signaled — skipping.")
        return False

    state["last_scanned_bar_utc"], state["_dirty"] = bar_id, True

    # 1. H1 Trend (Direction + EMA Separation + Slope + Anti-Overextension)
    h1 = fetch_candles("1h", 80, now_utc)
    if len(h1) < 55:
        print(f"[{bar_id}] Skip: insufficient H1 bars ({len(h1)})")
        return False

    h1_c, h1_atr = [b["close"] for b in h1], atr(h1, 14)
    e20, e20_prev, e50 = ema(h1_c, 20), ema(h1_c[:-3], 20), ema(h1_c, 50)
    if h1_c[-1] > e50 and e20 > e50 and e20 > e20_prev:
        side = "BUY"
    elif h1_c[-1] < e50 and e20 < e50 and e20 < e20_prev:
        side = "SELL"
    else:
        print(f"[{bar_id}] Skip Step 1 (H1 Trend): close={h1_c[-1]:.2f} e20={e20:.2f} e50={e50:.2f}")
        return False

    if h1_atr <= 0 or abs(e20 - e50) < CFG["h1_min_sep_atr"] * h1_atr or abs(h1_c[-1] - e20) > CFG["h1_max_ext_atr"] * h1_atr:
        print(f"[{bar_id}] Skip Step 1 ({side} H1 Chop/Ext): sep={abs(e20 - e50):.2f} ext={abs(h1_c[-1] - e20):.2f} atr={h1_atr:.2f}")
        return False

    # 2. M15 Volatility & Whipsaw
    m15_atr, rng = atr(m15, 14), c["high"] - c["low"]
    if m15_atr < CFG["min_m15_atr"] or rng <= 0 or rng > CFG["max_spike_atr"] * m15_atr:
        print(f"[{bar_id}] Skip Step 2 ({side} Vol/Spike): atr={m15_atr:.2f} rng={rng:.2f}")
        return False

    # 3. M15 Pullback + Pattern + RSI
    is_buy = side == "BUY"
    sign = 1 if is_buy else -1
    m15_c = [b["close"] for b in m15]
    m15_e20, (fv, fv_lbl), r = ema(m15_c, 20), fair_value(m15), rsi(m15_c, 14)

    pull_px = min(c["low"], prev["low"]) if is_buy else max(c["high"], prev["high"])
    near_e20 = (pull_px - m15_e20) * sign <= CFG["pb_e20_atr"] * m15_atr
    near_fv = (prev["close"] - fv) * sign >= 0 and (pull_px - fv) * sign <= CFG["pb_fv_atr"] * m15_atr
    pb = (near_e20 or near_fv) and 0 < (c["close"] - m15_e20) * sign <= CFG["max_chase_atr"] * m15_atr

    body = abs(c["close"] - c["open"])
    up_w, dn_w = c["high"] - max(c["open"], c["close"]), min(c["open"], c["close"]) - c["low"]
    fav_w, opp_w = (dn_w, up_w) if is_buy else (up_w, dn_w)
    close_off_ext = (c["high"] - c["close"]) if is_buy else (c["close"] - c["low"])
    dir_bar = (c["close"] - c["open"]) * sign > 0
    prev_opp = (prev["close"] - prev["open"]) * sign < 0

    rej = dir_bar and fav_w >= 0.35 * rng and close_off_ext <= 0.30 * rng and fav_w >= 1.5 * opp_w
    eng = (
        dir_bar and prev_opp and (c["close"] - prev["open"]) * sign >= 0
        and (prev["close"] - c["open"]) * sign >= -0.15 * m15_atr
        and body >= 0.40 * rng and close_off_ext <= 0.35 * rng
    )
    rsi_ok = (38.0 <= r <= 68.0) if is_buy else (32.0 <= r <= 62.0)

    if not (pb and (rej or eng) and rsi_ok):
        print(f"[{bar_id}] Skip Step 3 ({side} M15): pb={pb} rej={rej} eng={eng} rsi={r:.1f}({rsi_ok})")
        return False

    # 4. SL, TP & BE (ATR-scaled floor & ceiling)
    entry = c["close"]
    swing_px = (min(b["low"] for b in m15[-4:]) - 0.35 * m15_atr) if is_buy else (max(b["high"] for b in m15[-4:]) + 0.35 * m15_atr)
    sl_floor = max(CFG["min_sl"], round(CFG["min_sl_atr"] * m15_atr, 2))
    eff_max_sl = min(CFG["hard_max_sl"], max(CFG["max_sl"], round(2.5 * m15_atr, 2)))
    sl_dist = max((entry - swing_px) * sign, sl_floor)
    if sl_dist > eff_max_sl:
        print(f"[{bar_id}] Skip Step 4 ({side} SL wide): sl_dist={sl_dist:.2f} cap={eff_max_sl:.2f}")
        return False

    tp_dist, be_dist = round(sl_dist * RR, 2), round(sl_dist * CFG["be_rr"], 2)
    sl = round(entry - sign * sl_dist, 2)
    tp = round(entry + sign * tp_dist, 2)
    be = round(entry + sign * be_dist, 2)
    be_sl = round(entry + sign * CFG["be_pad"], 2)

    # 5. Lot Size
    raw_lots = (CFG["account_usd"] * CFG["risk_pct"] / 100.0) / (sl_dist * CFG["contract_oz"])
    lots = math.floor(raw_lots * 100.0) / 100.0
    if lots < CFG["min_lot"]:
        print(f"[{bar_id}] Skip Step 5 ({side} Lot): raw_lots={raw_lots:.4f}")
        return False

    # 6. H4 S&R & News Warnings (Strictly Warning-Only)
    h4 = fetch_candles("4h", 80, now_utc)
    warns, sup, res, sl_backing = h4_context(side, entry, sl, be_dist, tp_dist, h4)
    mins_ist = now_ist.hour * 60 + now_ist.minute
    if any(lo <= mins_ist <= hi for lo, hi in CFG["us_news_warn_ist"]):
        warns.append("US data release window — verify news calendar")

    sup_txt = f"{sup:.2f} (-${entry - sup:.2f})" if sup else "N/A"
    res_txt = f"{res:.2f} (+${res - entry:.2f})" if res else "N/A"
    status_txt = f"⚠️ WARNING: {'; '.join(warns)}" if warns else "Clear path"
    risk_usc = round(lots * sl_dist * CFG["contract_oz"] * 100.0, 2)
    rew_usc = round(lots * tp_dist * CFG["contract_oz"] * 100.0, 2)

    state["last_signal_bar_utc"] = bar_id
    state["active_trade"] = {
        "direction": side, "entry": round(entry, 2), "sl": sl, "tp": tp,
        "be_trigger": be, "be_sl": be_sl, "sl_dist": round(sl_dist, 2), "lots": lots,
        "actual_risk_usc": risk_usc, "actual_reward_usc": rew_usc,
        "be_alerted": False, "be_alerted_at_utc": None,
        "opened_at_utc": (c["dt"] + timedelta(minutes=15)).isoformat(),
    }

    send_tg(
        f"<b>XAUUSD {side} SETUP (Vantage Cent)</b>\n"
        f"Time: {now_ist.strftime('%I:%M %p IST')} | M15 {'Rejection' if rej else 'Engulfing'} ({fv_lbl})\n\n"
        f"<b>Entry:</b> {entry:.2f} | <b>SL:</b> {sl:.2f} (${sl_dist:.2f})\n"
        f"<b>TP:</b> {tp:.2f} (${tp_dist:.2f}) | <b>BE Alert:</b> {be:.2f} (SL to {be_sl:.2f})\n\n"
        f"<b>Cent Lots:</b> <b>{lots:.2f}</b> (-{risk_usc:.0f} / +{rew_usc:.0f} USC | 1:{RR:.1f})\n"
        f"<b>H4 Status:</b> {status_txt}\n"
        f"<b>H4 Levels:</b> Sup {sup_txt} | Res {res_txt}\n"
        f"<b>SL Backing:</b> {sl_backing}"
    )
    print(f"[{bar_id}] SIGNAL SENT: {side} @ {entry:.2f} | SL {sl:.2f} | Lots {lots:.2f} | {status_txt}")
    return True


# ==================== MAIN ====================
def main():
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(IST)
    today_ist = now_ist.strftime("%Y-%m-%d")

    if TEST_MODE:
        state, _ = load_state(today_ist)
        px = fetch_candles("5min", 3, now_utc, True)[-1]["close"]
        send_tg(
            f"<b>XAUUSD Bot Test OK</b>\n{now_ist.strftime('%Y-%m-%d %I:%M %p IST')}\n"
            f"Spot XAU/USD: <b>{px:.2f}</b> | Daily SL Hit: {state['daily_sl_hit']}\n"
            f"Account: ${CFG['account_usd']:.0f} | Risk {CFG['risk_pct']}% | TP {CFG['reward_pct']}%"
        )
        print(f"TEST_MODE ping sent @ {px:.2f}")
        return

    mins = now_ist.hour * 60 + now_ist.minute
    if not FORCE_SCAN and (now_ist.weekday() >= 5 or not (CFG["start_ist"] <= mins <= CFG["stop_ist"])):
        print(f"Outside trading window ({now_ist.strftime('%a %I:%M %p IST')}).")
        return

    state, changed = load_state(today_ist)
    print(f"Run {now_ist.strftime('%Y-%m-%d %I:%M:%S %p IST')} | active={bool(state.get('active_trade'))} sl_hit={state['daily_sl_hit']} scratches={state['be_scratches_today']}")

    if state.get("active_trade"):
        if monitor_trade(state, now_utc, now_ist) or changed:
            save_state(state)
        return

    paused = state["daily_sl_hit"] or state["be_scratches_today"] >= CFG["max_be_scratches"]
    if paused or (mins >= CFG["new_entry_end"] and not FORCE_SCAN):
        print(f"No scan: sl_hit={state['daily_sl_hit']} scratches={state['be_scratches_today']} mins={mins}")
        if changed:
            save_state(state)
        return

    if scan_setup(state, now_utc, now_ist) or state.pop("_dirty", False):
        changed = True
    if changed:
        save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Bot error: {exc}", file=sys.stderr)
        sys.exit(1)
