import urllib.request
import ssl
import json
import math
import datetime
import time
import os

ssl_ctx = ssl._create_unverified_context()

TICKER = "USDRUBF"
ENGINE = "futures"
MARKET = "forts"
BOARD = "RFUD"
CSV_FILE = "seed_usdrubf.csv"
PINE_OUT = "WhaleGravityData.pine"

def fetch_moex_candles(interval, days_back):
    dt_from = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_back)).strftime("%Y-%m-%d")
    all_rows = []
    start = 0
    while True:
        url = (
            "https://iss." + "moex" + ".com/iss/engines/"
            + f"{ENGINE}/markets/{MARKET}/boards/{BOARD}/securities/{TICKER}/candles.json?interval={interval}&from={dt_from}&start={start}&iss.meta=off"
        )
        payload = None
        for attempt in range(5):
            try:
                req_obj = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req_obj, timeout=45, context=ssl_ctx) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except Exception:
                time.sleep(2 + attempt * 2)
        if payload is None:
            break

        cols = payload["candles"]["columns"]
        data = payload["candles"]["data"]
        if not data:
            break

        i_o, i_h, i_l, i_c, i_v, i_b = (
            cols.index("open"), cols.index("high"), cols.index("low"),
            cols.index("close"), cols.index("volume"), cols.index("begin")
        )
        for r in data:
            dt_obj = datetime.datetime.strptime(r[i_b], "%Y-%m-%d %H:%M:%S")
            dt_utc = dt_obj - datetime.timedelta(hours=3)
            all_rows.append({
                "ts": int(dt_utc.replace(tzinfo=datetime.timezone.utc).timestamp()),
                "open": float(r[i_o]),
                "high": float(r[i_h]),
                "low": float(r[i_l]),
                "close": float(r[i_c]),
                "volume": float(r[i_v] or 0.0)
            })
        start += len(data)
        if len(data) < 500 or len(all_rows) >= 120000:
            break
        time.sleep(0.15)
    return all_rows

def calc_norm_daily_atr(daily_bars):
    if len(daily_bars) < 5:
        return 1.0
    trs = []
    for i in range(1, len(daily_bars)):
        c, p = daily_bars[i], daily_bars[i - 1]
        tr = max(c["high"] - c["low"], abs(c["high"] - p["close"]), abs(c["low"] - p["close"]))
        if tr > 0:
            trs.append(tr)
    trs.sort()
    trim = int(len(trs) * 0.15)
    core = trs[trim:max(trim + 1, len(trs) - trim)]
    return sum(core) / len(core)

def load_existing_csv():
    history = {}
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                ln = line.strip()
                if not ln:
                    continue
                parts = ln.split(",")
                if len(parts) >= 6:
                    history[parts[0]] = ln
    return history

def main():
    history_map = load_existing_csv()
    days_to_fetch = 5 if len(history_map) > 200 else 30

    daily_bars = fetch_moex_candles(interval=24, days_back=220)
    norm_d_atr = calc_norm_daily_atr(daily_bars)
    step_p = max(norm_d_atr / 20.0, 0.001)

    atoms = fetch_moex_candles(interval=1, days_back=days_to_fetch)
    if len(atoms) < 20:
        return

    tf_sec = 900
    buckets = {}
    for a in atoms:
        b_ts = (a["ts"] // tf_sec) * tf_sec
        if b_ts not in buckets:
            buckets[b_ts] = []
        buckets[b_ts].append(a)

    sorted_ts = sorted(buckets.keys())
    g_lo = min(a["low"] for a in atoms)
    g_hi = max(a["high"] for a in atoms)
    n_rows = max(20, int(math.ceil((g_hi - g_lo) / step_p)) + 1)
    n_cols = len(sorted_ts)

    atom_grid = [[0.0] * n_rows for _ in range(n_cols)]
    delta_grid = [[0.0] * n_rows for _ in range(n_cols)]
    mask_grid = [[False] * n_rows for _ in range(n_cols)]

    for c_idx, b_ts in enumerate(sorted_ts):
        for a in buckets[b_ts]:
            if a["volume"] <= 0:
                continue
            r_idx = max(0, min(n_rows - 1, int(math.floor((a["close"] - g_lo) / step_p))))
            atom_grid[c_idx][r_idx] += a["volume"]
            sign = 1.0 if a["close"] >= a["open"] else -1.0
            delta_grid[c_idx][r_idx] += a["volume"] * sign
            mask_grid[c_idx][r_idx] = True

    grav_grid = [[0.0] * n_rows for _ in range(n_cols)]
    k_grav = 0.75
    rad_t, rad_y = 8, 2
    non_zero = []

    for c in range(n_cols):
        for r in range(n_rows):
            if not mask_grid[c][r]:
                continue
            w0 = atom_grid[c][r]
            pull = 0.0
            for dt in range(-rad_t, rad_t + 1):
                cc = c + dt
                if 0 <= cc < n_cols:
                    for dy in range(-rad_y, rad_y + 1):
                        rr = r + dy
                        if 0 <= rr < n_rows and not (dt == 0 and dy == 0):
                            wn = atom_grid[cc][rr]
                            if wn > 0:
                                d = math.sqrt((dt / 4.0) ** 2 + (dy / 1.0) ** 2)
                                pull += wn / (1.0 + (d ** 1.5))
            val = w0 + k_grav * pull
            grav_grid[c][r] = val
            if val > 0:
                non_zero.append(val)

    non_zero.sort()
    p92 = non_zero[int(len(non_zero) * 0.92)] if len(non_zero) > 2 else 1.0
    scale_cap = max(p92, 1e-9)

    for c_idx, b_ts in enumerate(sorted_ts):
        dt_str = datetime.datetime.fromtimestamp(b_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        best_r = -1
        max_g = 0.0
        for r in range(n_rows):
            if grav_grid[c_idx][r] > max_g:
                max_g = grav_grid[c_idx][r]
                best_r = r

        if best_r < 0:
            continue

        strength = min(100.0, round((max_g / scale_cap) * 100.0, 2))
        poc_p = round(g_lo + (best_r + 0.5) * step_p, 4)

        thresh_bar = max_g * 0.75
        r_bot, r_top = best_r, best_r
        while r_bot > 0 and grav_grid[c_idx][r_bot - 1] >= thresh_bar:
            r_bot -= 1
        while r_top < n_rows - 1 and grav_grid[c_idx][r_top + 1] >= thresh_bar:
            r_top += 1

        zone_bot = round(g_lo + r_bot * step_p, 4)
        zone_top = round(g_lo + (r_top + 1) * step_p, 4)
        tot_v = atom_grid[c_idx][best_r]
        delta_pct = round((delta_grid[c_idx][best_r] / tot_v) * 100.0, 1) if tot_v > 0 else 0.0

        history_map[dt_str] = f"{dt_str},{zone_top},{poc_p},{zone_bot},{strength},{delta_pct}"

    sorted_keys = sorted(history_map.keys())[-2500:]
    final_lines = [history_map[k] for k in sorted_keys]

    with open(CSV_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(final_lines) + "\n")
    
        recent_lines = final_lines[-1950:]
        p1 = "\\n".join(recent_lines[0:650])
        p2 = "\\n".join(recent_lines[650:1300])
        p3 = "\\n".join(recent_lines[1300:1950])
        pine_code = (
            '//@version=6\n'
            'library("WhaleGravityData", overlay=true)\n\n'
            'export get_csv_1() =>\n'
            f'    "{p1}"\n\n'
            'export get_csv_2() =>\n'
            f'    "{p2}"\n\n'
            'export get_csv_3() =>\n'
            f'    "{p3}"\n'
        )
        with open(PINE_OUT, "w", encoding="utf-8") as f:
            f.write(pine_code)


if __name__ == "__main__":
    main()
