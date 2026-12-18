#!/usr/bin/env python3
"""
scangoo_ai-v15.py  -  options scanner (TradingView + yfinance + Gemini veto)

Flow: scan -> turn trigger -> score -> earnings -> AI news veto
      -> pick limits (sector, bull cap) -> option trade for each pick

The option chain only builds the trade. It never adds, removes or replaces a pick.

Python picks direction and strategy. Gemini can only reject names.
Scanner only: it never places orders. Thresholds are untested starting points.

  python scangoo_ai-v15.py --mode 1          quant + Gemini news veto
  python scangoo_ai-v15.py --mode 2          quant only
  python scangoo_ai-v15.py --show-rejected   print every rejection reason
"""
import argparse
import hashlib
import html as htmllib
import json
import math
import os
import re
import time as clock
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from tabulate import tabulate

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    HAS_GENAI = False

TV_URL = "https://scanner.tradingview.com/america/scan"
MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
NY = ZoneInfo("America/New_York")
PT = ZoneInfo("America/Los_Angeles")
NEWS_CACHE = "news_cache.json"
UNIVERSE_CACHE = "universe_cache.json"
WIDTHS = [1.0, 2.0, 2.5, 5.0, 7.5, 10.0, 15.0, 20.0, 25.0]


def num(value, default=0.0):
    try:
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def daily_bars(ticker, period="1y"):
    """Completed daily bars only: today's partial bar is dropped before 4:00 pm ET."""
    hist = ticker.history(period=period, interval="1d")
    if hist.empty:
        return hist
    now = datetime.now(NY)
    if hist.index[-1].date() == now.date() and now.time() < time(16, 0):
        hist = hist.iloc[:-1]
    return hist.dropna(subset=["High", "Low", "Close"])


def market_open():
    now = datetime.now(NY)  # exchange holidays are not handled
    return now.weekday() < 5 and time(9, 30) <= now.time() < time(16, 0)


def ret20(close):
    return float(close.iloc[-1] / close.iloc[-21] - 1)


def spy_regime():
    """Stops the run if SPY data is missing (v14 assumed bullish)."""
    hist = daily_bars(yf.Ticker("SPY"), "3y")
    if len(hist) < 250:
        raise SystemExit("SPY history unavailable. Stopping: market regime unknown.")
    close = hist["Close"]
    price = float(close.iloc[-1])
    ema200 = float(close.ewm(span=200, adjust=False).mean().iloc[-1])
    return {"price": price, "ema200": ema200, "bullish": price >= ema200,
            "ret20": ret20(close), "date": hist.index[-1].date()}


def scan(direction, limit, use_ema50=True):
    """Broad pool. Ranking happens later, so no RSI-extreme sorting here."""
    bull = direction == "bull"
    filters = [
        {"left": "type", "operation": "in_range", "right": ["stock"]},
        {"left": "subtype", "operation": "in_range", "right": ["common", ""]},
        {"left": "exchange", "operation": "in_range", "right": ["NYSE", "NASDAQ"]},
        {"left": "close", "operation": "in_range", "right": [25, 450]},
        {"left": "average_volume_30d_calc", "operation": "greater", "right": 1_500_000},
        {"left": "market_cap_basic", "operation": "greater", "right": 5_000_000_000},
        {"left": "close", "operation": "greater" if bull else "less", "right": "EMA200"},
        {"left": "RSI", "operation": "in_range", "right": [30, 55] if bull else [45, 70]},
    ]
    if use_ema50:
        filters.append({"left": "EMA50", "operation": "greater" if bull else "less",
                        "right": "EMA200"})
    payload = {
        "filter": filters, "markets": ["america"], "columns": ["name", "sector"],
        "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
        "range": [0, limit],
    }
    resp = requests.post(TV_URL, json=payload, timeout=20,
                         headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    return [{"ticker": r["s"], "symbol": r["s"].split(":")[-1],
             "sector": r["d"][1] or r["s"], "bias": direction}
            for r in resp.json().get("data", [])]


def enrich(c, spy, use_ema50=True):
    """Add trigger and scoring inputs. Returns a rejection reason or None."""
    hist = daily_bars(yf.Ticker(c["symbol"].replace(".", "-")))
    if len(hist) < 210:
        return "SHORT_HISTORY"
    high, low, close = hist["High"], hist["Low"], hist["Close"]
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    atr = float(tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1])
    price = float(close.iloc[-1])
    ema200 = float(close.ewm(span=200, adjust=False).mean().iloc[-1])
    ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
    sign = 1 if c["bias"] == "bull" else -1
    level = float(high.iloc[-2] if sign == 1 else low.iloc[-2])

    c.update(price=price, atr=atr, level=level, bar_date=hist.index[-1].date(),
             rv20=float(close.pct_change().tail(20).std() * math.sqrt(252)),
             trend=sign * (price / ema200 - 1),
             turn=sign * (price - level) / atr,
             rel=sign * (ret20(close) - spy["ret20"]),
             liquidity=float((close * hist["Volume"]).tail(20).mean()))
    if c["trend"] <= 0:
        return "WRONG_SIDE_OF_200EMA"
    if use_ema50 and sign * (ema50 - ema200) <= 0:
        return "EMA50_AGAINST_TREND"
    if c["turn"] <= 0:
        return "NO_TURN_TRIGGER"
    if not spy["bullish"] and c["bias"] == "bull" and c["rel"] <= 0:
        return "BULL_LAGS_SPY"
    return None


def score(cands):
    """Equal-weight percentile rank across both directions (inputs are direction-adjusted)."""
    if not cands:
        return []
    df = pd.DataFrame(cands)
    ranks = df[["trend", "turn", "rel", "liquidity"]].rank(pct=True)
    for c, s in zip(cands, ranks.mean(axis=1)):
        c["score"] = round(float(s) * 100, 1)
    return sorted(cands, key=lambda c: c["score"], reverse=True)


def earnings_reason(c, exit_date, allow_unknown):
    try:
        cal = yf.Ticker(c["symbol"].replace(".", "-")).calendar or {}
        today = datetime.now(NY).date()
        upcoming = [d for d in cal.get("Earnings Date", []) if d >= today]
    except Exception as exc:
        print(f"[Warn] {c['symbol']} earnings lookup failed: {exc}")
        upcoming = []
    if not upcoming:
        return None if allow_unknown else "EARNINGS_UNKNOWN"
    return f"EARNINGS_{min(upcoming)}" if min(upcoming) <= exit_date else None


def load_settings(path):
    """Read key=value lines from the properties file. Returns {} if there is none."""
    paths = [path, os.path.join(os.path.dirname(os.path.abspath(__file__)), path)]
    found = next((x for x in paths if os.path.isfile(x)), None)
    if not found:
        print(f"[Warn] {path} not found. Using built-in settings.")
        return {}
    props = {}
    with open(found, encoding="utf-8-sig") as fh:
        for line in fh:
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                props[key.strip()] = value.strip()
    print(f"Settings from {found}")
    return props


def load_models(props):
    """ai.model is the base model; ai.fallback_models are backups, tried in order."""
    names = [props.get("ai.model", "")] + props.get("ai.fallback_models", "").split(",")
    models = list(dict.fromkeys(n.strip() for n in names if n.strip())) or MODELS
    print(f"Base model {models[0]}, {len(models) - 1} backup(s)")
    return models


def cached_universe(directions, limit, use_ema50, bar_date, ttl_hours):
    """Reuse the scanned ticker list so reruns on the same daily bar see the same names."""
    key = f"{bar_date}|{','.join(directions)}|{limit}|{use_ema50}"
    now = datetime.now(NY)
    try:
        with open(UNIVERSE_CACHE, encoding="utf-8") as fh:
            cache = json.load(fh)
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(key)
    if hit and (now - datetime.fromisoformat(hit["saved"])).total_seconds() < ttl_hours * 3600:
        print(f"Ticker list reused from {UNIVERSE_CACHE} (saved {hit['saved']})")
        return hit["pool"]
    pool = [c for d in directions for c in scan(d, limit, use_ema50)]
    if pool and ttl_hours > 0:
        cache[key] = {"saved": now.isoformat(timespec="seconds"), "pool": pool}
        try:
            with open(UNIVERSE_CACHE, "w", encoding="utf-8") as fh:
                json.dump(cache, fh)
        except OSError as exc:
            print(f"[Warn] could not save {UNIVERSE_CACHE}: {exc}")
    return pool


def headlines(symbol, days=10, limit=8):
    """Recent Yahoo Finance headlines, so Gemini needs no paid search grounding."""
    try:
        items = yf.Ticker(symbol.replace(".", "-")).news or []
    except Exception as exc:
        print(f"[Warn] {symbol} news lookup failed: {exc}")
        return []
    since = (datetime.now(NY).date() - timedelta(days=days)).isoformat()
    out = []
    for item in items:
        body = item.get("content") or {}
        date, title = str(body.get("pubDate", ""))[:10], body.get("title")
        if title and date >= since:
            out.append(f"{date} {title}. {str(body.get('summary') or '')[:200]}")
    return out[:limit]


def ai_veto(cands, hold_days, models=MODELS, props=None):
    props = props or {}
    """Sets c['news'] to KEEP, VETO or UNCHECKED. Cannot add or change trades."""
    for c in cands:
        c["news"], c["ai_reason"], c["ai_conviction"] = "UNCHECKED", "", ""
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not HAS_GENAI or not key:
        print(f"[Warn] News veto OFF: {'no API key' if HAS_GENAI else 'google-genai not installed'}.")
        return "none"
    try:
        with open(NEWS_CACHE, encoding="utf-8") as fh:
            cache = json.load(fh)
    except (OSError, ValueError):
        cache = {}
    names, keys, reused = [], {}, 0
    for c in cands:
        news = headlines(c["symbol"])
        if not news:
            continue
        # same day + same headlines = same verdict, so back-to-back runs compare fairly
        raw = json.dumps([str(datetime.now(NY).date()), c["ticker"], c["bias"], hold_days, news])
        keys[c["ticker"]] = hashlib.sha256(raw.encode()).hexdigest()
        saved = cache.get(keys[c["ticker"]])
        if saved:
            c.update(saved)
            reused += 1
        else:
            names.append({"ticker": c["ticker"], "direction": c["bias"], "headlines": news})
    if reused:
        print(f"Reused {reused} news verdicts from {NEWS_CACHE}")
    if not names:
        if reused:
            return "cache"
        print("[Warn] No recent headlines found. News veto skipped.")
        return "none"
    prompt = (
        f"Today is {datetime.now(NY).date()}. Judge each ticker using ONLY the headlines given. "
        "VETO a bear only for news likely to push the price UP (strong results, raised guidance, "
        "upgrade, buyout offer, major contract win). VETO a bull only for news likely to push it "
        "DOWN (weak results, cut guidance, downgrade, share offering, lawsuit, probe, data breach). "
        "News that SUPPORTS the stated direction is not a reason to VETO. Also VETO either side if "
        f"a yes-or-no event such as earnings or a regulatory ruling falls in the next {hold_days} "
        "trading days. Routine debt refinancing or dividends are not reasons. Otherwise KEEP. "
        "Also give conviction 1-10: how strongly the headlines support the stated direction "
        "(5 = neutral or no relevant news), and a one-sentence reason for every ticker. "
        "Do not suggest other tickers. Reply with JSON only: "
        '{"reviews":[{"ticker":"...","verdict":"KEEP","conviction":5,"reason":"..."}]}\n' + json.dumps(names))
    client = genai.Client(api_key=key)
    text_field = {"type": "STRING"}
    schema = {"type": "OBJECT", "required": ["reviews"], "properties": {"reviews": {
        "type": "ARRAY", "items": {
            "type": "OBJECT", "required": ["ticker", "verdict", "conviction", "reason"],
            "properties": {"ticker": text_field, "reason": text_field,
                           "conviction": {"type": "INTEGER"},
                           "verdict": {"type": "STRING", "enum": ["KEEP", "VETO"]}}}}}}
    base = {"temperature": 0.0, "response_mime_type": "application/json",
            "response_schema": schema}
    limit = int(num(props.get("ai.max_output_tokens")))
    if limit > 0:
        base["max_output_tokens"] = limit
    thinking = props.get("ai.thinking_level", "").lower()
    sent = {n["ticker"] for n in names}
    for model in models:
        use_thinking, retried = bool(thinking), False
        while True:
            try:
                extra = ({"thinking_config": types.ThinkingConfig(thinking_level=thinking)}
                         if use_thinking else {})
                text = client.models.generate_content(
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(**base, **extra)).text or ""
                break
            except Exception as exc:
                err = str(exc)
                if use_thinking and "thinking" in err.lower():
                    use_thinking = False  # model has no thinking level
                elif not retried and ("503" in err or ("429" in err and "PerDay" not in err)):
                    retried = True
                    clock.sleep(20 if "429" in err else 5)
                else:
                    print(f"[Warn] {model} failed: {type(exc).__name__}: {err[:200]}")
                    text = None
                    break
        if text is None:
            continue
        try:
            reviews = json.loads(re.search(r"\{.*\}", text, re.DOTALL).group(0))["reviews"]
            by_ticker = {r["ticker"]: r for r in reviews}
            for c in cands:
                r = by_ticker.get(c["ticker"], {}) if c["ticker"] in sent else {}
                verdict = str(r.get("verdict", "")).upper()
                if verdict in ("KEEP", "VETO"):
                    level = int(num(r.get("conviction")))
                    saved = {"news": verdict, "ai_reason": r.get("reason", ""),
                             "ai_conviction": min(10, max(1, level)) if level else ""}
                    c.update(saved)
                    cache[keys[c["ticker"]]] = saved
            try:
                with open(NEWS_CACHE, "w", encoding="utf-8") as fh:
                    json.dump(cache, fh)
            except OSError as exc:
                print(f"[Warn] could not save {NEWS_CACHE}: {exc}")
            return model
        except Exception as exc:
            print(f"[Warn] {model} failed: {type(exc).__name__}: {str(exc)[:200]}")
    return "none"


def choose_expiry(expirations):
    """28-80 days out, monthly preferred, closest to 45. No short-dated fallback."""
    today = datetime.now(NY).date()
    options = []
    for exp in expirations:
        day = datetime.strptime(exp, "%Y-%m-%d").date()
        dte = (day - today).days
        if 28 <= dte <= 80:
            monthly = day.weekday() == 4 and 15 <= day.day <= 21
            options.append((not monthly, abs(dte - 45), exp))
    return min(options)[2] if options else None


def quote(row, args):
    """Return (mid, None) or (None, reason). Never falls back to last price."""
    bid, ask = num(row.get("bid")), num(row.get("ask"))
    oi = int(num(row.get("openInterest")))
    if bid <= 0 or ask < bid:
        return None, "NO_LIVE_QUOTE"
    mid = (bid + ask) / 2
    if oi < args.min_oi:
        return None, f"LOW_OI({oi})"
    spread = ask - bid
    if spread > 0.10 and spread / mid > args.max_ba_pct:
        return None, f"WIDE_BA({spread / mid:.0%})"
    return mid, None


def build_trade(c, allowed, budget, args):
    """Return (trade, None) or (None, reason)."""
    bull = c["bias"] == "bull"
    spread_name = "Bull Call Spread" if bull else "Bear Put Spread"
    single_name = "Long Call" if bull else "Long Put"
    tk = yf.Ticker(c["symbol"].replace(".", "-"))
    expiry = choose_expiry(tk.options or ())
    if not expiry:
        return None, "NO_EXPIRY_28_80_DTE"
    chain = tk.option_chain(expiry)
    df = chain.calls if bull else chain.puts
    df = df[((df["strike"] * 2) % 1).abs() < 1e-4]
    if df.empty:
        return None, "EMPTY_CHAIN"
    rows = {float(r["strike"]): r for _, r in df.iterrows()}
    price, atr = c["price"], c["atr"]
    atm = min(rows, key=lambda s: abs(s - price))
    long_mid, reason = quote(rows[atm], args)
    if reason:
        return None, reason
    iv = num(rows[atm].get("impliedVolatility"))
    iv_rv = iv / c["rv20"] if iv > 0 and c["rv20"] > 0 else None
    if iv_rv is None:
        return None, "IV_UNKNOWN"

    sign = 1 if bull else -1
    stock_sl = price - sign * 1.5 * atr
    stock_tp = price + sign * 3.0 * atr
    base = {"ai_conviction": c["ai_conviction"], "ticker": c["ticker"], "bias": c["bias"], "sector": c["sector"],
            "score": c["score"], "news": c["news"], "price": round(price, 2),
            "expiry": expiry, "iv_rv": round(iv_rv, 2)}
    opt = "C" if bull else "P"

    # Single option: cheaper stocks, only when implied volatility is not rich
    cost = long_mid * 100
    if single_name in allowed and price < 75 and iv_rv <= 1.2 and cost <= budget:
        qty = int(budget // cost)
        best = "Unlimited" if bull else round((atm - long_mid) * 100 * qty)
        return {**base, "strategy": single_name, "qty": qty,
                "entry": f"BTO {atm:g}{opt} @ <={long_mid:.2f}",
                "max_loss": round(cost * qty), "max_profit": best,
                "exit": (f"option <={long_mid * 0.5:.2f}; stock stop {stock_sl:.2f} "
                         f"or target {stock_tp:.2f}")}, None

    if spread_name not in allowed:
        return None, "NO_ALLOWED_STRATEGY"
    if iv_rv > 2.0:
        return None, f"IV_TOO_RICH({iv_rv:.1f}x)"

    target = max(1.5 * atr, 0.03 * price)
    nearest = min(range(len(WIDTHS)), key=lambda i: abs(WIDTHS[i] - target))
    reason = "NO_SHORT_STRIKE"
    for width in WIDTHS[nearest::-1]:  # step down to fit budget
        shorts = [s for s in rows if sign * (s - atm) > 0
                  and abs(abs(s - atm) - width) <= max(0.5, width * 0.25)]
        if not shorts:
            continue
        short = min(shorts, key=lambda s: abs(abs(s - atm) - width))
        short_mid, bad = quote(rows[short], args)
        if bad:
            reason = bad
            continue
        real = abs(short - atm)
        debit = long_mid - short_mid
        if debit <= 0.10 or debit > real * args.max_debit_pct:
            reason = f"DEBIT({debit:.2f}/{real:g})"
            continue
        if debit * 100 > budget:
            reason = f"OVER_BUDGET(${debit * 100:.0f})"
            continue
        qty = int(budget // (debit * 100))
        # stock target never goes beyond the short strike
        stock_tp = min(stock_tp, short) if bull else max(stock_tp, short)
        return {**base, "strategy": spread_name, "qty": qty,
                "entry": f"BTO {atm:g}{opt} / STO {short:g}{opt} @ <={debit:.2f}",
                "max_loss": round(debit * 100 * qty),
                "max_profit": round((real - debit) * 100 * qty),
                "exit": (f"spread >={debit + 0.6 * (real - debit):.2f} or <={debit * 0.5:.2f}; "
                         f"stock stop {stock_sl:.2f} or target {stock_tp:.2f}")}, None
    return None, reason


HTML_MARKER = "<!-- APPEND_RUNS_HERE -->"
HTML_HEAD = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Scanner {day}</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;background:#f1f5f9;color:#0f172a}}
h1{{font-size:1.3rem;margin:0 0 16px}} h2{{font-size:1.05rem;margin:0 0 8px}}
h3{{font-size:.9rem;margin:14px 0 6px}}
section{{background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:16px;margin-bottom:20px}}
.pill{{display:inline-block;background:#f8fafc;border:1px solid #e2e8f0;border-radius:999px;
padding:3px 10px;font-size:.78rem;margin:0 6px 6px 0}}
.wrap{{overflow-x:auto}} table{{border-collapse:collapse;font-size:.78rem;width:100%}}
th{{background:#0f172a;color:#f8fafc;text-align:left;padding:6px 8px;white-space:nowrap}}
td{{border-bottom:1px solid #e2e8f0;padding:6px 8px;vertical-align:top}}
td.r{{max-width:360px;color:#334155}} td.m{{font-family:Consolas,monospace;white-space:nowrap}}
.bull{{color:#166534;font-weight:700}} .bear{{color:#991b1b;font-weight:700}}
.ok{{color:#065f46;font-weight:600}} .bad{{color:#b91c1c;font-weight:600}}
details{{margin-top:10px}} summary{{cursor:pointer;font-size:.85rem}}
</style></head><body><h1>Scanner report {day}</h1>
<p class="pill">Times: New York (ET) with Pacific (PT) in brackets. The report day follows New York.</p>
""" + HTML_MARKER + "</body></html>\n"


def _e(value):
    return htmllib.escape("" if value is None else str(value))


def _table(headers, rows):
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(cells) + "</tr>" for cells in rows)
    return f'<div class="wrap"><table><tr>{head}</tr>{body}</table></div>'


def dated_path(base, day, out_dir):
    """scan.csv -> <out_dir>/scan_2026-12-15.csv. A folder in the name wins over out_dir."""
    folder, name = os.path.split(base)
    stem, ext = os.path.splitext(name)
    stem = re.sub(r"_[0-9]{4}-[0-9]{2}-[0-9]{2}$", "", stem)
    folder = folder or out_dir
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"{stem}_{day}{ext}")


def write_html_report(base, run, out_dir="output", kind="picks"):
    """kind is picks or rejected. One dated file per kind per day; each run is a new section."""
    day = run["day"]
    stem, ext = os.path.splitext(base or "scan_report.html")
    path = dated_path(f"{stem}_{kind}{ext}", day, out_dir)

    pills = "".join(f'<span class="pill">{_e(x)}</span>' for x in run["pills"])
    pick_rows = []
    for c in run["picks"]:
        side = "bull" if c["bias"] == "bull" else "bear"
        bad = c["option_trade"] not in ("see below",)
        pick_rows.append([
            f'<td><b>{_e(c["ticker"])}</b></td>', f'<td class="{side}">{side.upper()}</td>',
            f'<td class="m">{c["price"]:.2f}</td>', f'<td class="m">{c["level"]:.2f}</td>',
            f'<td class="m">{c["stop"]}</td>', f'<td class="m">{c["target"]}</td>',
            f'<td>{c["score"]}</td>', f'<td>{_e(c["news"])}</td>',
            f'<td>{_e(c["ai_conviction"])}</td>', f'<td class="r">{_e(c["ai_reason"])}</td>',
            f'<td class="{"bad" if bad else "ok"}">{_e("no option trade: " + c["option_trade"] if bad else "trade built")}</td>'])
    trade_rows = [[
        f'<td><b>{_e(t["ticker"])}</b></td>', f'<td>{_e(t["strategy"])}</td>',
        f'<td>{t["qty"]}</td>', f'<td class="m">{_e(t["entry"])}</td>',
        f'<td>{_e(t["expiry"])}</td>', f'<td>{t["max_loss"]}</td>',
        f'<td>{t["max_profit"]}</td>', f'<td>{t["iv_rv"]}</td>',
        f'<td class="r">{_e(t["exit"])}</td>'] for t in run["trades"]]
    rej_rows = [[f'<td>{_e(r["ticker"])}</td>', f'<td>{_e(r["bias"])}</td>',
                 f'<td class="r">{_e(r["reason"])}</td>', f'<td>{_e(r.get("ai_conviction") or "")}</td>']
                for r in run["rejected"]]

    head = f'<section><h2>Run {_e(run["stamp"])}</h2>{pills}'
    if kind == "picks":
        section = (
            head + f'<h3>Stock picks ({len(run["picks"])})</h3>'
            + (_table(["ticker", "side", "price", "trigger", "stop", "target", "score", "news",
                       "conv", "reason", "option trade"], pick_rows) if pick_rows
               else "<p>No stock picks. That is a valid result.</p>")
            + f'<h3>Option trades ({len(run["trades"])})</h3>'
            + (_table(["ticker", "strategy", "qty", "entry", "expiry", "max loss", "max profit",
                       "iv/rv", "exits"], trade_rows) if trade_rows else "<p>None built.</p>")
            + "</section>\n")
    else:
        section = (
            head + f'<h3>Rejected ({len(run["rejected"])})</h3>'
            + _table(["ticker", "side", "reason", "conv"], rej_rows) + "</section>\n")

    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            doc = fh.read()
    else:
        doc = HTML_HEAD.format(day=day)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc.replace(HTML_MARKER, section + HTML_MARKER, 1))
    return path


def as_bool(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# (args attribute, properties key, default, type). Command line beats the file, file beats default.
SETTINGS = (
    ("mode", "scan.mode", 1, int),
    ("strategies", "scan.strategies", "all", str),
    ("budget", "scan.budget", 500.0, float),
    ("max_total_risk", "scan.max_total_risk", 1000.0, float),
    ("max_trades", "scan.max_picks", 5, int),
    ("hold_days", "scan.hold_days", 10, int),
    ("pool", "scan.pool", 50, int),
    ("min_oi", "scan.min_oi", 50, int),
    ("max_ba_pct", "scan.max_ba_pct", 0.15, float),
    ("max_debit_pct", "scan.max_debit_pct", 0.50, float),
    ("allow_unknown_earnings", "scan.allow_unknown_earnings", False, as_bool),
    ("require_ai", "scan.require_ai", False, as_bool),
    ("show_rejected", "scan.show_rejected", False, as_bool),
    ("html_out", "scan.html_out", "scan_report.html", str),
    ("output_dir", "scan.output_dir", "output", str),
)


def apply_settings(args, props):
    """Fill every option the command line left out from the properties file, then the default."""
    for name, key, default, kind in SETTINGS:
        if getattr(args, name) is not None:
            continue
        raw = props.get(key)
        if raw is None or (raw == "" and name != "html_out"):  # empty html_out = report off
            setattr(args, name, default)
            continue
        try:
            setattr(args, name, kind(raw))
        except ValueError:
            raise SystemExit(f"Bad value for {key} in the properties file: {raw!r}")
    if args.disable_ema50 is None:  # the file says whether the filter is on; the flag forces it off
        args.disable_ema50 = not as_bool(props.get("scan.ema50_enabled", "true"))
    if args.strategies not in ("all", "spreads", "bull", "bear") or args.mode not in (1, 2):
        raise SystemExit("scan.strategies must be all/spreads/bull/bear and scan.mode must be 1 or 2.")
    args.log = args.log or props.get("scan.log") or f"scan_{'noema50' if args.disable_ema50 else 'ema50'}.csv"
    return args


def main():
    p = argparse.ArgumentParser(description="scangoo_ai-v15 options scanner")
    p.add_argument("--mode", type=int, choices=[1, 2], help="1 = quant + Gemini veto, 2 = quant only")
    p.add_argument("--tickers", help="your own list, e.g. MDT:bull,ALNY:bear (skips the scan)")
    p.add_argument("--strategies", choices=["all", "spreads", "bull", "bear"])
    p.add_argument("--budget", type=float, help="max risk per trade at full size")
    p.add_argument("--max-total-risk", type=float)
    p.add_argument("--max-trades", type=int)
    p.add_argument("--hold-days", type=int)
    p.add_argument("--pool", type=int, help="candidates scanned per direction")
    p.add_argument("--min-oi", type=int)
    p.add_argument("--max-ba-pct", type=float)
    p.add_argument("--max-debit-pct", type=float)
    p.add_argument("--allow-unknown-earnings", action="store_true", default=None)
    p.add_argument("--require-ai", action="store_true", default=None, help="drop UNCHECKED names")
    p.add_argument("--show-rejected", action="store_true", default=None)
    p.add_argument("--disable-ema50", action="store_true", default=None,
                   help="turn off the 50 EMA vs 200 EMA trend filter")
    p.add_argument("--config", default="tm_scanner.properties",
                   help="properties file holding every scanner setting (command-line flags override it)")
    p.add_argument("--html-out", help="HTML report base name; '' turns it off (default scan_report.html)")
    p.add_argument("--output-dir", help="folder for the CSV and HTML files (default output)")
    p.add_argument("--log", help="CSV base name; kind and date are added, e.g. scan_ema50_picks_2026-12-15.csv")
    args = p.parse_args()
    props = load_settings(args.config)
    apply_settings(args, props)

    directions = {"bull": ["bull"], "bear": ["bear"]}.get(args.strategies, ["bull", "bear"])
    allowed = ["Bull Call Spread", "Bear Put Spread"]
    if args.strategies != "spreads":
        allowed += ["Long Call", "Long Put"]

    print(f"50 EMA trend filter: {'OFF' if args.disable_ema50 else 'ON'}")
    spy = spy_regime()
    budget = args.budget * (1.0 if spy["bullish"] else 0.5)
    exit_date = np.busday_offset(datetime.now(NY).date(), args.hold_days,
                                 roll="forward").astype(object)
    print(f"SPY {spy['price']:.2f} {'above' if spy['bullish'] else 'below'} 200 EMA "
          f"{spy['ema200']:.2f} (bar {spy['date']}) | risk/trade ${budget:.0f} | "
          f"time exit {exit_date} (holidays not counted)")
    if not market_open():
        print("[Warn] Market closed: option quotes are stale or empty. "
              "Rerun after 9:45 am ET for tradable output.")

    log, passed = [], []

    def reject(c, why):
        log.append({"ticker": c["ticker"], "bias": c["bias"], "result": "REJECT",
                    "reason": why, "score": c.get("score"), "news": c.get("news"),
                    "ai_conviction": c.get("ai_conviction"), "ai_reason": c.get("ai_reason")})

    manual = []
    for item in filter(None, (args.tickers or "").split(",")):
        sym, _, side = item.strip().upper().partition(":")
        if side.lower() not in ("bull", "bear"):
            raise SystemExit(f"Bad --tickers entry '{item}'. Use SYMBOL:bull or SYMBOL:bear.")
        manual.append({"ticker": sym, "symbol": sym, "sector": sym, "bias": side.lower()})
    max_tickers = int(num(props.get("ai.max_tickers"), 15)) or 15
    pool = manual or cached_universe(directions, args.pool, not args.disable_ema50,
                                     spy["date"], num(props.get("universe.cache_ttl_hours")))
    for c in pool:
        try:
            why = enrich(c, spy, not args.disable_ema50)
        except Exception as exc:
            why = f"DATA_ERR:{exc}"
        if why and manual and "price" in c:  # your pick: warn, do not reject
            print(f"[Note] {c['ticker']} would fail the scan: {why}")
            why = None
        if why:
            reject(c, why)
        else:
            passed.append(c)

    shortlist = []
    for c in score(passed):
        if len(shortlist) >= max_tickers:
            reject(c, "BELOW_SHORTLIST")
            continue
        why = earnings_reason(c, exit_date, args.allow_unknown_earnings)
        if why:
            reject(c, why)
        else:
            shortlist.append(c)
    print(f"Scanned {len(pool)}, triggered {len(passed)}, shortlisted {len(shortlist)}")

    engine = "off (mode 2)"
    for c in shortlist:
        c.update(news="UNCHECKED", ai_reason="", ai_conviction="")
    if args.mode == 1 and shortlist:
        engine = ai_veto(shortlist, args.hold_days, load_models(props), props)

    # Stage A: pick stocks. No option data is used here.
    picks, used, bulls = [], set(), 0
    bull_cap = args.max_trades if spy["bullish"] else max(1, args.max_trades // 3)
    for c in shortlist:  # already in score order
        if c["news"] == "VETO":
            reject(c, f"NEWS_VETO:{c['ai_reason']}")
        elif args.require_ai and c["news"] != "KEEP":
            reject(c, "NEWS_UNCHECKED")
        elif len(picks) >= args.max_trades:
            reject(c, "MAX_PICKS")
        elif (c["sector"], c["bias"]) in used:
            reject(c, "SECTOR_TAKEN")
        elif c["bias"] == "bull" and bulls >= bull_cap and not manual:
            reject(c, "BULL_CAP")
        else:
            picks.append(c)
            used.add((c["sector"], c["bias"]))
            bulls += c["bias"] == "bull"

    # Stage B: build an option trade for each pick. A failure keeps the pick.
    trades, total = [], 0
    for c in picks:
        sign = 1 if c["bias"] == "bull" else -1
        c.update(stop=round(c["price"] - sign * 1.5 * c["atr"], 2),
                 target=round(c["price"] + sign * 3.0 * c["atr"], 2))
        room = min(budget, args.max_total_risk - total)
        trade, why = None, "TOTAL_RISK_CAP"
        if market_open():  # strikes, stop and target follow the live price
            try:
                live = num(yf.Ticker(c["symbol"].replace(".", "-")).fast_info["last_price"])
            except Exception as exc:
                print(f"[Warn] {c['symbol']} live price failed: {exc}")
                live = 0
            if live > 0:
                c["price"] = live
                c.update(stop=round(live - sign * 1.5 * c["atr"], 2),
                         target=round(live + sign * 3.0 * c["atr"], 2))
                if not manual and sign * (live - c["level"]) < 0:
                    room, why = 0, "REVERSED_PAST_TRIGGER"
            else:
                room, why = 0, "NO_LIVE_PRICE"
        if room > 0:
            try:
                trade, why = build_trade(c, allowed, room, args)
            except Exception as exc:
                trade, why = None, f"CHAIN_ERR:{exc}"
        if trade:
            trades.append(trade)
            total += trade["max_loss"]
        log.append({**c, **(trade or {}), "result": "PICK", "reason": why or "",
                    "stop": c["stop"], "target": c["target"]})
        c["option_trade"] = why or "see below"

    print(f"News check engine: {engine}")
    if picks:
        print("\nSTOCK PICKS")
        print(tabulate([{"ticker": c["ticker"], "side": c["bias"], "price": round(c["price"], 2),
                         "trigger": round(c["level"], 2), "stop": c["stop"],
                         "target": c["target"], "score": c["score"], "news": c["news"], "ai": c["ai_conviction"],
                         "option_trade": c["option_trade"]} for c in picks],
                       headers="keys", tablefmt="plain"))
        for c in picks:
            if c["ai_reason"]:
                print(f"  {c['ticker']}: {c['ai_reason']}")
    else:
        print("No stock picks. That is a valid result.")
    if trades:
        print("\nOPTION TRADES")
        print(tabulate([{k: v for k, v in t.items() if k not in ("bias", "sector", "score", "news", "ai_conviction")}
                        for t in trades], headers="keys", tablefmt="plain"))
        print(f"Total max loss: ${total:.0f} of ${args.max_total_risk:.0f}. "
              f"Close any open trade by {exit_date}.")

    counts = pd.Series([re.sub(r"_\d{4}-\d{2}-\d{2}$", "", r["reason"].split("(")[0].split(":")[0])
                        for r in log if r["result"] == "REJECT"], dtype=str).value_counts()
    print("Rejected:", ", ".join(f"{k}={v}" for k, v in counts.items()) or "none")
    if args.show_rejected:
        print(tabulate([r for r in log if r["result"] == "REJECT"], headers="keys"))
    if log:
        now = datetime.now(NY)
        stamp = now.isoformat(timespec="seconds")
        day = now.strftime("%Y-%m-%d")
        shown = f"{now:%Y-%m-%d %H:%M:%S} ET ({now.astimezone(PT):%H:%M:%S} PT)"
        pick_cols = ["run", "ticker", "bias", "reason", "score", "news", "ai_conviction",
                     "ai_reason", "strategy", "expiry", "qty", "entry", "exit", "max_loss",
                     "max_profit", "price", "iv_rv", "sector", "stop", "target"]
        rej_cols = ["run", "ticker", "bias", "reason", "score", "news", "ai_conviction", "ai_reason"]
        stem, ext = os.path.splitext(args.log)
        for kind, kind_cols in (("picks", pick_cols), ("rejected", rej_cols)):
            rows = [{**r, "run": stamp} for r in log
                    if (r["result"] == "PICK") == (kind == "picks")]
            if not rows:
                continue
            csv_path = dated_path(f"{stem}_{kind}{ext}", day, args.output_dir)
            new = pd.DataFrame(rows).reindex(columns=kind_cols)
            if os.path.exists(csv_path):
                new = pd.concat([pd.read_csv(csv_path), new], ignore_index=True)
            new.to_csv(csv_path, index=False)
            print(f"Logged {len(rows)} {kind} rows to {csv_path}")
        if args.html_out:
            run = {
                "day": day, "stamp": shown,
                "pills": [f"SPY {spy['price']:.2f} vs 200 EMA {spy['ema200']:.2f}",
                          f"50 EMA filter {'OFF' if args.disable_ema50 else 'ON'}",
                          f"risk/trade ${budget:.0f}, total cap ${args.max_total_risk:.0f}",
                          f"mode {args.mode}", f"news engine: {engine}",
                          f"scanned {len(pool)}, shortlisted {len(shortlist)}",
                          f"time exit {exit_date}"],
                "picks": picks, "trades": trades,
                "rejected": [r for r in log if r["result"] == "REJECT"]}
            for kind in ("picks", "rejected"):
                print(f"HTML {kind}: {write_html_report(args.html_out, run, args.output_dir, kind)}")


if __name__ == "__main__":
    main()
