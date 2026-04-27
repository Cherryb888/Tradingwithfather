#!/usr/bin/env python3
"""
Brent Oil Trading Signals - on-demand technical debrief.

Usage:
    python3 brent.py            # serve on http://localhost:8765
    python3 brent.py --port 80  # custom port
    python3 brent.py --cli      # one-shot terminal output

Pure stdlib. No pip installs. Pulls Brent (BZ=F) from Yahoo Finance.
"""

import argparse
import http.cookiejar
import io
import json
import math
import sys
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

YF_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

_OPENER = None
_CRUMB = None


def _opener():
    global _OPENER
    if _OPENER is None:
        cj = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        op.addheaders = [
            ("User-Agent", UA),
            ("Accept", "text/html,application/json,application/xhtml+xml,*/*;q=0.8"),
            ("Accept-Language", "en-US,en;q=0.9"),
            ("Referer", "https://finance.yahoo.com/"),
        ]
        _OPENER = op
    return _OPENER


def _crumb():
    global _CRUMB
    if _CRUMB:
        return _CRUMB
    op = _opener()
    # Warm cookies — try a couple of endpoints; one of them always sets the consent/session cookies.
    for warm in ("https://fc.yahoo.com/", "https://finance.yahoo.com/quote/BZ=F"):
        try:
            op.open(warm, timeout=10).read(1024)
        except Exception:
            pass
    try:
        c = op.open("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=10).read().decode().strip()
        if c and len(c) < 64 and "<" not in c:
            _CRUMB = c
            return c
    except Exception:
        pass
    return None


def fetch_yahoo(interval: str, rng: str) -> dict:
    op = _opener()
    crumb = _crumb()
    qs = f"interval={interval}&range={rng}&includePrePost=false"
    if crumb:
        qs += f"&crumb={urllib.parse.quote(crumb)}"
    url = f"{YF_CHART}?{qs}"
    with op.open(url, timeout=15) as r:
        data = json.loads(r.read().decode())
    res = data["chart"]["result"][0]
    ts = res["timestamp"]
    q = res["indicators"]["quote"][0]
    o, h, l, c, v = q["open"], q["high"], q["low"], q["close"], q["volume"]
    bars = []
    for i in range(len(ts)):
        if c[i] is None or o[i] is None:
            continue
        bars.append({
            "t": ts[i], "o": o[i], "h": h[i], "l": l[i], "c": c[i],
            "v": v[i] if v[i] is not None else 0,
        })
    return {"bars": bars, "meta": res.get("meta", {}), "src": "yahoo"}


def fetch_stooq_daily() -> dict:
    """Fallback: daily Brent CSV from Stooq. Symbol cb.f = Brent continuous."""
    import csv, time
    op = _opener()
    url = "https://stooq.com/q/d/l/?s=cb.f&i=d"
    with op.open(url, timeout=15) as r:
        txt = r.read().decode()
    rdr = csv.DictReader(io.StringIO(txt))
    bars = []
    for row in rdr:
        try:
            t = int(time.mktime(time.strptime(row["Date"], "%Y-%m-%d")))
            bars.append({
                "t": t,
                "o": float(row["Open"]), "h": float(row["High"]),
                "l": float(row["Low"]), "c": float(row["Close"]),
                "v": int(float(row.get("Volume") or 0)),
            })
        except Exception:
            continue
    return {"bars": bars, "meta": {}, "src": "stooq"}


def fetch(interval: str, rng: str, allow_fallback=True) -> dict:
    try:
        return fetch_yahoo(interval, rng)
    except Exception as e:
        if allow_fallback and interval == "1d":
            return fetch_stooq_daily()
        raise


def ema(xs, n):
    if len(xs) < n:
        return [None] * len(xs)
    k = 2 / (n + 1)
    out = [None] * (n - 1)
    seed = sum(xs[:n]) / n
    out.append(seed)
    for x in xs[n:]:
        out.append(out[-1] + k * (x - out[-1]))
    return out


def sma(xs, n):
    out = [None] * len(xs)
    if len(xs) < n:
        return out
    s = sum(xs[:n])
    out[n - 1] = s / n
    for i in range(n, len(xs)):
        s += xs[i] - xs[i - n]
        out[i] = s / n
    return out


def stdev(xs, n):
    out = [None] * len(xs)
    for i in range(n - 1, len(xs)):
        window = xs[i - n + 1:i + 1]
        m = sum(window) / n
        var = sum((x - m) ** 2 for x in window) / n
        out[i] = math.sqrt(var)
    return out


def rsi(closes, n=14):
    if len(closes) <= n:
        return [None] * len(closes)
    gains, losses = [0.0], [0.0]
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    out = [None] * len(closes)
    avg_g = sum(gains[1:n + 1]) / n
    avg_l = sum(losses[1:n + 1]) / n
    rs = avg_g / avg_l if avg_l > 0 else float("inf")
    out[n] = 100 - 100 / (1 + rs) if avg_l > 0 else 100
    for i in range(n + 1, len(closes)):
        avg_g = (avg_g * (n - 1) + gains[i]) / n
        avg_l = (avg_l * (n - 1) + losses[i]) / n
        rs = avg_g / avg_l if avg_l > 0 else float("inf")
        out[i] = 100 - 100 / (1 + rs) if avg_l > 0 else 100
    return out


def macd(closes, fast=12, slow=26, signal=9):
    ef, es = ema(closes, fast), ema(closes, slow)
    line = [None if (a is None or b is None) else a - b for a, b in zip(ef, es)]
    valid = [x for x in line if x is not None]
    sig_valid = ema(valid, signal)
    sig = [None] * (len(line) - len(sig_valid)) + sig_valid
    hist = [None if (a is None or b is None) else a - b for a, b in zip(line, sig)]
    return line, sig, hist


def atr(bars, n=14):
    trs = [None]
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = [None] * len(bars)
    if len(trs) <= n:
        return out
    seed = sum(trs[1:n + 1]) / n
    out[n] = seed
    for i in range(n + 1, len(bars)):
        out[i] = (out[i - 1] * (n - 1) + trs[i]) / n
    return out


def support_resistance(bars, lookback=40):
    recent = bars[-lookback:] if len(bars) >= lookback else bars
    highs = sorted({round(b["h"], 2) for b in recent}, reverse=True)
    lows = sorted({round(b["l"], 2) for b in recent})
    last = bars[-1]["c"]
    res = next((x for x in highs if x > last), highs[0] if highs else last)
    sup = next((x for x in lows if x < last), lows[0] if lows else last)
    return sup, res


def analyze():
    sources = []
    try:
        h1 = fetch("1h", "1mo", allow_fallback=False)
        bars1h = h1["bars"]
        sources.append("1h:" + h1["src"])
    except Exception as e:
        bars1h = []
        sources.append(f"1h:FAIL ({e})")
    try:
        m15 = fetch("15m", "5d", allow_fallback=False)
        bars15 = m15["bars"]
        sources.append("15m:" + m15["src"])
    except Exception as e:
        bars15 = []
        sources.append(f"15m:FAIL ({e})")
    d1 = fetch("1d", "6mo")  # daily falls back to Stooq if Yahoo blocks
    barsd = d1["bars"]
    sources.append("1d:" + d1["src"])

    if len(barsd) < 60:
        raise RuntimeError(f"Not enough daily data. Sources: {sources}")
    intraday_ok = len(bars1h) >= 60
    if not intraday_ok:
        # Synthesize 1h-ish series from daily so signal still produces something useful.
        bars1h = barsd[-60:]
        bars15 = bars15 or barsd[-30:]

    closes_1h = [b["c"] for b in bars1h]
    closes_d = [b["c"] for b in barsd]
    closes_15 = [b["c"] for b in bars15]

    last = closes_1h[-1]
    prev_close_d = closes_d[-2]
    chg_pct = (last / prev_close_d - 1) * 100

    ema20 = ema(closes_1h, 20)[-1]
    ema50 = ema(closes_1h, 50)[-1]
    ema200_d = ema(closes_d, 200)[-1] if len(closes_d) >= 200 else ema(closes_d, len(closes_d) - 1)[-1]
    sma20 = sma(closes_1h, 20)[-1]
    sd20 = stdev(closes_1h, 20)[-1]
    bb_up = sma20 + 2 * sd20 if sma20 and sd20 else None
    bb_dn = sma20 - 2 * sd20 if sma20 and sd20 else None
    rsi14 = rsi(closes_1h, 14)[-1]
    rsi15 = rsi(closes_15, 14)[-1] if len(closes_15) > 20 else None
    m_line, m_sig, m_hist = macd(closes_1h)
    macd_now, macd_sig_now, macd_hist_now = m_line[-1], m_sig[-1], m_hist[-1]
    macd_hist_prev = m_hist[-2] if len(m_hist) > 1 else None
    a14 = atr(bars1h, 14)[-1]
    sup, res = support_resistance(bars1h, 40)

    trend_1h = "up" if last > ema20 > ema50 else "down" if last < ema20 < ema50 else "mixed"
    trend_d = "up" if last > ema200_d else "down"

    score = 0
    reasons = []
    if trend_1h == "up":
        score += 2; reasons.append("1h trend up (price > 20EMA > 50EMA)")
    elif trend_1h == "down":
        score -= 2; reasons.append("1h trend down (price < 20EMA < 50EMA)")
    else:
        reasons.append("1h trend mixed")

    if trend_d == "up":
        score += 1; reasons.append("daily trend bullish (above 200EMA)")
    else:
        score -= 1; reasons.append("daily trend bearish (below 200EMA)")

    if rsi14 is not None:
        if rsi14 > 70:
            score -= 1; reasons.append(f"RSI {rsi14:.0f} overbought (mean-reversion risk)")
        elif rsi14 < 30:
            score += 1; reasons.append(f"RSI {rsi14:.0f} oversold (bounce risk)")
        elif 50 < rsi14 <= 70:
            score += 1; reasons.append(f"RSI {rsi14:.0f} bullish")
        elif 30 <= rsi14 < 50:
            score -= 1; reasons.append(f"RSI {rsi14:.0f} bearish")
        else:
            reasons.append(f"RSI {rsi14:.0f} neutral")

    if macd_hist_now is not None and macd_hist_prev is not None:
        if macd_hist_now > 0 and macd_hist_now > macd_hist_prev:
            score += 1; reasons.append("MACD hist positive & expanding")
        elif macd_hist_now < 0 and macd_hist_now < macd_hist_prev:
            score -= 1; reasons.append("MACD hist negative & expanding")
        elif macd_hist_now > 0:
            reasons.append("MACD hist positive but fading")
        else:
            reasons.append("MACD hist negative but fading")

    if bb_up and bb_dn:
        if last >= bb_up:
            score -= 1; reasons.append("at/above upper Bollinger (stretched)")
        elif last <= bb_dn:
            score += 1; reasons.append("at/below lower Bollinger (stretched)")

    if score >= 3:
        signal, conviction = "LONG", "high" if score >= 4 else "moderate"
    elif score <= -3:
        signal, conviction = "SHORT", "high" if score <= -4 else "moderate"
    elif score >= 1:
        signal, conviction = "LEAN LONG", "low"
    elif score <= -1:
        signal, conviction = "LEAN SHORT", "low"
    else:
        signal, conviction = "STAND ASIDE", "n/a"

    if a14:
        if signal in ("LONG", "LEAN LONG"):
            stop = last - 1.2 * a14
            target = last + 1.6 * a14
        elif signal in ("SHORT", "LEAN SHORT"):
            stop = last + 1.2 * a14
            target = last - 1.6 * a14
        else:
            stop = target = None
    else:
        stop = target = None

    debrief = build_debrief(signal, conviction, last, chg_pct, sup, res, a14, rsi14, rsi15, reasons)

    return {
        "asof": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "symbol": "Brent (BZ=F)",
        "sources": sources,
        "degraded": not intraday_ok,
        "price": round(last, 2),
        "day_change_pct": round(chg_pct, 2),
        "signal": signal,
        "conviction": conviction,
        "score": score,
        "stop": round(stop, 2) if stop else None,
        "target": round(target, 2) if target else None,
        "support": round(sup, 2),
        "resistance": round(res, 2),
        "atr_1h": round(a14, 2) if a14 else None,
        "rsi_1h": round(rsi14, 1) if rsi14 else None,
        "rsi_15m": round(rsi15, 1) if rsi15 else None,
        "ema20_1h": round(ema20, 2) if ema20 else None,
        "ema50_1h": round(ema50, 2) if ema50 else None,
        "ema200_1d": round(ema200_d, 2) if ema200_d else None,
        "bb_upper": round(bb_up, 2) if bb_up else None,
        "bb_lower": round(bb_dn, 2) if bb_dn else None,
        "macd_hist": round(macd_hist_now, 3) if macd_hist_now else None,
        "trend_1h": trend_1h,
        "trend_d": trend_d,
        "reasons": reasons,
        "debrief": debrief,
        "bars_1h": bars1h[-60:],
    }


def build_debrief(signal, conv, price, chg, sup, res, a14, rsi14, rsi15, reasons):
    parts = []
    parts.append(
        f"Brent at ${price:.2f} ({chg:+.2f}% on the day). "
        f"Signal: {signal} ({conv} conviction)."
    )
    if signal in ("LONG", "LEAN LONG"):
        parts.append(
            f"Bias is to buy dips. Watch ${sup:.2f} as the line in the sand below; "
            f"break of it invalidates. Upside target structure starts at ${res:.2f}."
        )
    elif signal in ("SHORT", "LEAN SHORT"):
        parts.append(
            f"Bias is to fade rallies. Cap is ${res:.2f}; close above it and the thesis breaks. "
            f"Downside next at ${sup:.2f}."
        )
    else:
        parts.append(
            f"Range is the play. Top ${res:.2f}, bottom ${sup:.2f}. "
            f"Wait for a flush or a breakout with momentum confirmation."
        )
    if a14:
        parts.append(
            f"1h ATR ${a14:.2f} — size so a {a14*1.2:.2f} stop is ~1R. "
            f"For an hourly hold, that's normal noise."
        )
    if rsi14 is not None and rsi15 is not None:
        if rsi14 > 65 and rsi15 > 70:
            parts.append("Short-term stretched on both 1h and 15m — chasing here is poor R/R.")
        elif rsi14 < 35 and rsi15 < 30:
            parts.append("Short-term washed out on both 1h and 15m — mean-reversion long is in play.")
        elif abs(rsi15 - rsi14) > 15:
            parts.append(f"15m RSI {rsi15:.0f} vs 1h RSI {rsi14:.0f} — divergence; let the 15m flush before entering.")
    parts.append("Confluence: " + "; ".join(reasons) + ".")
    return " ".join(parts)


# ----------------------------- HTTP server ----------------------------- #

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Brent Signals</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; font: 14px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    background: #0b0d10; color: #e6edf3;
  }
  header {
    padding: 14px 20px; border-bottom: 1px solid #1f2630;
    display: flex; align-items: center; justify-content: space-between;
  }
  header h1 { margin: 0; font-size: 16px; letter-spacing: 0.5px; }
  header .asof { color: #8b949e; font-size: 12px; }
  main { max-width: 980px; margin: 0 auto; padding: 20px; }
  button.go {
    background: #238636; color: #fff; border: 0; padding: 14px 22px;
    font: 600 15px ui-monospace, monospace; border-radius: 6px; cursor: pointer;
    width: 100%; letter-spacing: 0.5px;
  }
  button.go:hover { background: #2ea043; }
  button.go:disabled { background: #30363d; cursor: wait; }
  .price-row {
    display: flex; align-items: baseline; gap: 14px; margin: 22px 0 6px;
  }
  .price { font-size: 38px; font-weight: 700; }
  .chg.up { color: #3fb950; } .chg.dn { color: #f85149; }
  .signal-card {
    border: 1px solid #1f2630; border-radius: 8px; padding: 16px 18px; margin: 14px 0;
    background: #0e1218;
  }
  .signal { font-size: 22px; font-weight: 700; letter-spacing: 1px; }
  .signal.LONG, .signal.LEAN.LONG { color: #3fb950; }
  .signal.SHORT, .signal.LEAN.SHORT { color: #f85149; }
  .signal.STAND { color: #d29922; }
  .conv { font-size: 12px; color: #8b949e; margin-left: 8px; }
  .debrief { margin-top: 10px; color: #c9d1d9; }
  .grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(140px,1fr));
    gap: 10px; margin: 14px 0;
  }
  .cell {
    border: 1px solid #1f2630; border-radius: 6px; padding: 10px 12px; background: #0e1218;
  }
  .cell .k { color: #8b949e; font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; }
  .cell .v { font-size: 16px; font-weight: 600; margin-top: 2px; }
  .levels { display: flex; gap: 12px; margin: 8px 0 0; flex-wrap: wrap; }
  .levels span { color: #8b949e; }
  .levels b { color: #e6edf3; }
  ul.reasons { margin: 8px 0 0 18px; padding: 0; color: #8b949e; }
  ul.reasons li { margin: 2px 0; }
  .src { color: #484f58; font-size: 11px; margin-top: 12px; }
  .err { color: #f85149; padding: 12px; background: #2d1115; border-radius: 6px; }
  footer { text-align: center; color: #484f58; padding: 30px 0; font-size: 11px; }
</style>
</head>
<body>
<header>
  <h1>BRENT OIL · ON-DEMAND SIGNALS</h1>
  <div class="asof" id="asof">—</div>
</header>
<main>
  <button class="go" id="go">GET FRESH SIGNAL</button>
  <div id="out"></div>
  <footer>BZ=F · Yahoo Finance · indicators computed locally · not financial advice</footer>
</main>
<script>
const $ = id => document.getElementById(id);
const fmt = n => n == null ? "—" : (typeof n === "number" ? n.toLocaleString(undefined,{maximumFractionDigits:2}) : n);

async function run() {
  const btn = $("go"); btn.disabled = true; btn.textContent = "FETCHING…";
  $("out").innerHTML = "";
  try {
    const r = await fetch("/signals?ts=" + Date.now());
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    render(d);
  } catch (e) {
    $("out").innerHTML = `<div class="err">Failed: ${e.message}</div>`;
  } finally {
    btn.disabled = false; btn.textContent = "REFRESH";
  }
}

function render(d) {
  $("asof").textContent = d.asof;
  const chgCls = d.day_change_pct >= 0 ? "up" : "dn";
  const sigCls = d.signal.replace(/\s+/g,".");
  $("out").innerHTML = `
    <div class="price-row">
      <div class="price">$${fmt(d.price)}</div>
      <div class="chg ${chgCls}">${d.day_change_pct >= 0 ? "+" : ""}${d.day_change_pct}%</div>
    </div>
    <div class="signal-card">
      <div><span class="signal ${sigCls}">${d.signal}</span><span class="conv">conviction: ${d.conviction} · score ${d.score >= 0 ? "+" : ""}${d.score}</span></div>
      <div class="debrief">${d.debrief}</div>
      <div class="levels">
        <span>stop <b>${d.stop ? "$"+fmt(d.stop) : "—"}</b></span>
        <span>target <b>${d.target ? "$"+fmt(d.target) : "—"}</b></span>
        <span>support <b>$${fmt(d.support)}</b></span>
        <span>resistance <b>$${fmt(d.resistance)}</b></span>
      </div>
    </div>
    <div class="grid">
      <div class="cell"><div class="k">RSI 1h</div><div class="v">${fmt(d.rsi_1h)}</div></div>
      <div class="cell"><div class="k">RSI 15m</div><div class="v">${fmt(d.rsi_15m)}</div></div>
      <div class="cell"><div class="k">MACD hist</div><div class="v">${fmt(d.macd_hist)}</div></div>
      <div class="cell"><div class="k">ATR 1h</div><div class="v">$${fmt(d.atr_1h)}</div></div>
      <div class="cell"><div class="k">EMA20 1h</div><div class="v">$${fmt(d.ema20_1h)}</div></div>
      <div class="cell"><div class="k">EMA50 1h</div><div class="v">$${fmt(d.ema50_1h)}</div></div>
      <div class="cell"><div class="k">EMA200 1d</div><div class="v">$${fmt(d.ema200_1d)}</div></div>
      <div class="cell"><div class="k">BB upper</div><div class="v">$${fmt(d.bb_upper)}</div></div>
      <div class="cell"><div class="k">BB lower</div><div class="v">$${fmt(d.bb_lower)}</div></div>
      <div class="cell"><div class="k">Trend 1h</div><div class="v">${d.trend_1h}</div></div>
      <div class="cell"><div class="k">Trend daily</div><div class="v">${d.trend_d}</div></div>
    </div>
    <ul class="reasons">${d.reasons.map(r=>`<li>${r}</li>`).join("")}</ul>
    <div class="src">${d.degraded ? "⚠ intraday unavailable — daily-only fallback. " : ""}sources: ${(d.sources||[]).join(" · ")}</div>
  `;
}
$("go").addEventListener("click", run);
run();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else body.encode())

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if self.path.startswith("/signals"):
            try:
                self._send(200, json.dumps(analyze()), "application/json")
            except urllib.error.URLError as e:
                self._send(502, json.dumps({"error": f"network: {e}"}), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}), "application/json")
            return
        self._send(404, "not found", "text/plain")


def serve(port: int):
    HTTPServer.allow_reuse_address = True
    httpd = HTTPServer(("127.0.0.1", port), Handler)
    print(f"Brent signals → http://localhost:{port}")
    print("Click the button. Ctrl-C to quit.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye.")


def cli_once():
    d = analyze()
    print(f"\n=== {d['symbol']} @ {d['asof']} ===")
    print(f"Price: ${d['price']}  ({d['day_change_pct']:+.2f}%)")
    print(f"Signal: {d['signal']}  conviction={d['conviction']}  score={d['score']:+d}")
    print(f"Stop ${d['stop']}  Target ${d['target']}  S ${d['support']}  R ${d['resistance']}")
    print(f"RSI 1h {d['rsi_1h']}  RSI 15m {d['rsi_15m']}  ATR 1h ${d['atr_1h']}  MACD hist {d['macd_hist']}")
    print(f"EMA20/50 (1h) {d['ema20_1h']}/{d['ema50_1h']}  EMA200 (1d) {d['ema200_1d']}")
    print(f"Trend 1h: {d['trend_1h']}  daily: {d['trend_d']}")
    print(f"\n{d['debrief']}\n")
    print("Reasons:")
    for r in d["reasons"]:
        print(f"  - {r}")
    print()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--cli", action="store_true", help="print one signal to stdout and exit")
    args = p.parse_args()
    if args.cli:
        cli_once()
    else:
        try:
            serve(args.port)
        except OSError as e:
            print(f"port {args.port} busy: {e}", file=sys.stderr)
            sys.exit(1)
