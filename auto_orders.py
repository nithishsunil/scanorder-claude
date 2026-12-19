"""auto_orders.py - place TradeStation orders from the scangoo_ai-v15 picks CSV.

DRY RUN unless [RUN] submit = true in the properties file (or --submit is passed). Everything
(paths, limits, mode) comes from auto_order.properties. Relative paths are relative to that file.
Credentials: TS_CLIENT_ID / TS_CLIENT_SECRET / TS_REFRESH_TOKEN env vars (GitHub secrets),
otherwise auth_file. TS_ACCOUNT_ID overrides account_id. picks_csv may contain {date} = New York date (YYYY-MM-DD), the same
date the scanner puts in its file names.

Order fields come straight from the scanner's picks CSV:
    strategy  Long Call | Long Put | Bull Call Spread | Bear Put Spread
    expiry    YYYY-MM-DD
    qty       contracts
    entry     "BTO 55C @ <=2.35"  or  "BTO 340C / STO 350C @ <=3.20"   (limit = number after <=)
    exit      "option <=1.18; stock stop ..."   or   "spread >=4.52 or <=1.60; stock stop ..."
    max_loss  dollars at risk
Only rows from the LATEST scan run in the file that have a built trade are ordered.
"""
import argparse, configparser, csv, json, os, re, sys, time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

ET = ZoneInfo("America/New_York")
ENTRY_RE = re.compile(r"^BTO\s+(?P<long>[\d.]+)(?P<cp>[CP])(?:\s*/\s*STO\s+(?P<short>[\d.]+)[CP])?"
                      r"\s*@\s*<=\s*(?P<px>[\d.]+)\s*$")
SINGLE_EXIT_RE = re.compile(r"option\s*<=\s*(?P<sl>[\d.]+)")
SPREAD_EXIT_RE = re.compile(r"spread\s*>=\s*(?P<tp>[\d.]+)\s*or\s*<=\s*(?P<sl>[\d.]+)")


def resolve_path(raw, label, base, must_exist=True):
    """Absolute paths are used as-is; relative paths are relative to the properties file's folder."""
    p = Path(raw.strip())
    if not p.is_absolute():
        p = (base / p).resolve()
    if must_exist and not p.exists():
        sys.exit(f"[PATHS] {label} not found: {p}")
    return p


def as_bool(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def account_id(cfg):
    return (os.environ.get("TS_ACCOUNT_ID") or cfg["ENVIRONMENT"]["account_id"]).strip()


def opra(root, expiry, cp, strike):
    exp = datetime.strptime(expiry.strip()[:10], "%Y-%m-%d").strftime("%y%m%d")
    return f"{root.upper()} {exp}{cp}{float(strike):g}"


def credentials(auth_file):
    env = {k: os.environ.get(v, "").strip() for k, v in (("client_id", "TS_CLIENT_ID"),
           ("client_secret", "TS_CLIENT_SECRET"), ("refresh_token", "TS_REFRESH_TOKEN"))}
    if all(env.values()):
        return env
    if auth_file is not None and auth_file.exists():
        a = configparser.ConfigParser(interpolation=None)
        a.read(auth_file)
        c = a["TRADESTATION_AUTH"]
        return {k: c[k].strip() for k in ("client_id", "client_secret", "refresh_token")}
    sys.exit("No TradeStation credentials: set TS_CLIENT_ID, TS_CLIENT_SECRET and TS_REFRESH_TOKEN "
             "(GitHub secrets), or point [PATHS] auth_file at a file with a [TRADESTATION_AUTH] section.")


def get_token(creds):
    host = ".".join(["signin", "tradestation", "com"])
    r = requests.post(f"https://{host}/oauth/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token", **creds}, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def broker_tickers_today(host, token, acct, tries=3):
    """Underlying symbols that already have a live or filled order on the account (today's orders
    plus open ones). Rejected orders do not count. Fails CLOSED: if the broker cannot be asked,
    nothing is ordered, so a lost state file can never cause a duplicate order."""
    url = f"https://{host}/v3/brokerage/accounts/{acct}/orders"
    last = ""
    for i in range(tries):
        try:
            res = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
            if res.ok:
                roots = set()
                for o in res.json().get("Orders", []):
                    status = (o.get("Status") or "").upper()
                    if status in ("REJ", "RJC") or "reject" in (o.get("StatusDescription") or "").lower():
                        continue
                    for leg in o.get("Legs", []):
                        sym = (leg.get("Symbol") or "").split()
                        if sym:
                            roots.add(sym[0].upper())
                return roots
            last = f"HTTP {res.status_code} {res.text[:200]}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
        time.sleep(3 * (i + 1))
    sys.exit(f"Cannot verify existing broker orders ({last}). No orders placed.")


def latest_run_trades(rows, run_prefix=None):
    """Rows of the newest scan run (or the newest whose stamp starts with run_prefix) that have an option trade."""
    runs = [r.get("run", "") for r in rows if r.get("run")]
    if run_prefix:
        runs = [x for x in runs if x.startswith(run_prefix)]
    if not runs:
        return None, []
    newest = max(runs)
    return newest, [r for r in rows if r.get("run") == newest
                    and all((r.get(k) or "").strip() for k in ("strategy", "expiry", "qty", "entry"))]


def build_order(r, cfg):
    """Return (key, label, payload, max_loss) for one picks row. Raises ValueError if unparseable."""
    acct = account_id(cfg)
    exit_mode = cfg["EXITS"].get("exit_mode", "all").strip().lower()
    root = r["ticker"].split(":")[-1].strip()
    expiry, qty = r["expiry"].strip(), str(int(float(r["qty"])))
    m = ENTRY_RE.match(r["entry"].strip())
    if not m:
        raise ValueError(f"cannot parse entry '{r['entry']}'")
    cp, px = m["cp"], float(m["px"])
    long_sym = opra(root, expiry, cp, m["long"])
    exit_txt = r.get("exit", "") or ""
    base = {"AccountID": acct, "Route": "Intelligent"}
    low_lim = lambda sl: f"{max(sl - 0.10, 0.01):.2f}"

    if m["short"] is None:                                   # ---- single long call / put
        entry = {**base, "Symbol": long_sym, "Quantity": qty, "TradeAction": "BUYTOOPEN",
                 "OrderType": "Limit", "LimitPrice": f"{px:.2f}", "TimeInForce": {"Duration": "DAY"}}
        label = f"{r['strategy']} {long_sym} x{qty} limit {px:.2f}"
        mm = SINGLE_EXIT_RE.search(exit_txt)
        if exit_mode == "all" and mm:
            sl = float(mm["sl"])
            stop = {**base, "Symbol": long_sym, "Quantity": qty, "TradeAction": "SELLTOCLOSE",
                    "OrderType": "StopLimit", "StopPrice": f"{sl:.2f}", "LimitPrice": low_lim(sl),
                    "TimeInForce": {"Duration": "GTC"}}
            entry["OSOs"] = [{"Type": "NORMAL", "Orders": [stop]}]
            label += f" | stop {sl:.2f}"
    else:                                                    # ---- vertical debit spread
        short_sym = opra(root, expiry, cp, m["short"])
        entry = {**base, "OrderType": "Limit", "LimitPrice": f"{px:.2f}",
                 "TimeInForce": {"Duration": "DAY"},
                 "Legs": [{"Symbol": long_sym, "Quantity": qty, "TradeAction": "BUYTOOPEN"},
                          {"Symbol": short_sym, "Quantity": qty, "TradeAction": "SELLTOOPEN"}]}
        label = f"{r['strategy']} {long_sym} / {short_sym} x{qty} debit {px:.2f}"
        # TradeStation rejects conditional (OSO/OCO) orders on multi-leg spreads
        # ("Invalid Advanced Multi-Leg conditional order"), so the entry goes in alone.
        mm = SPREAD_EXIT_RE.search(exit_txt)
        if mm:
            label += f" | NO exits attached (scanner target {mm['tp']} / stop {mm['sl']} - manage separately)"
    key = f"{r['ticker']}|{expiry}|{r['entry'].strip()}"
    return key, label, entry, float(r.get("max_loss") or 0)


def entry_accepted(res):
    """True if the ENTRY order (a 'to Open' order) was accepted, even if an attached exit failed."""
    if not res.ok:
        return False, []
    try:
        orders = res.json().get("Orders", [])
    except ValueError:
        return False, []
    entry_ok = any("Error" not in o and "to Open" in (o.get("Message") or "") for o in orders)
    failed = [o.get("Message", "") for o in orders if "Error" in o]
    return entry_ok, failed


def market_open():
    n = datetime.now(ET)
    return n.weekday() < 5 and (9, 45) <= (n.hour, n.minute) < (15, 45)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(Path(__file__).resolve().with_name("auto_order.properties")),
                    help="absolute path to auto_order.properties")
    ap.add_argument("--date", default=datetime.now(ET).strftime("%Y-%m-%d"),
                    help="value for {date} in picks_csv (default: today, New York)")
    ap.add_argument("--submit", action="store_true", help="send orders (same as [RUN] submit = true)")
    ap.add_argument("--show-payload", action="store_true", help="print the JSON of each order (or [RUN] show_payload)")
    ap.add_argument("--ignore-age", action="store_true",
                    help="DRY RUN ONLY: skip the scan-freshness check (for testing after hours)")
    ap.add_argument("--run", default=None,
                    help="DRY RUN ONLY: use the run whose stamp starts with this text, e.g. 2026-12-16T14:42")
    ap.add_argument("--force-hours", action="store_true")
    ap.add_argument("--i-understand-live", action="store_true")
    a = ap.parse_args()

    cfg = configparser.ConfigParser(inline_comment_prefixes=(";",), interpolation=None)
    if not cfg.read(a.config):
        sys.exit(f"Config not found: {a.config}")
    ENV, LIM, P = cfg["ENVIRONMENT"], cfg["LIMITS"], cfg["PATHS"]
    RUN = cfg["RUN"] if cfg.has_section("RUN") else {}
    submit = a.submit or as_bool(RUN.get("submit", "false"))
    show_payload = a.show_payload or as_bool(RUN.get("show_payload", "false"))
    base = Path(a.config).resolve().parent

    picks_csv = resolve_path(P["picks_csv"].replace("{date}", a.date), "picks_csv", base, must_exist=False)
    if not picks_csv.exists():
        print(f"Picks file not found: {picks_csv}\nNo picks today (the scanner only writes the file when it has picks). No orders placed.")
        sys.exit(0)
    auth_raw = (P.get("auth_file") or "").strip()
    auth_file = resolve_path(auth_raw, "auth_file", base, must_exist=False) if auth_raw else None
    out_dir = resolve_path(P["output_dir"], "output_dir", base, must_exist=False)
    out_dir.mkdir(parents=True, exist_ok=True)
    placed_file, orders_log = out_dir / "orders_placed.json", out_dir / "orders_log.csv"

    with open(picks_csv, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if a.run and submit:
        sys.exit("--run is for dry runs only; real orders always use the latest scan run.")
    run, trades = latest_run_trades(rows, a.run)
    print(f"Picks file: {picks_csv} ({len(rows)} rows) | latest run: {run}")
    if not run:
        if a.run:
            avail = sorted({r.get("run", "") for r in rows if r.get("run")})
            sys.exit(f"No run starting with '{a.run}' in this file. Runs in the file: {', '.join(avail)}")
        sys.exit("No rows in picks file.")

    age_min = (datetime.now(ET) - datetime.fromisoformat(run)).total_seconds() / 60
    max_age = float(LIM.get("max_run_age_minutes", 90))
    print(f"Run age: {age_min:.0f} min (max {max_age:.0f})")
    if age_min > max_age:
        if a.ignore_age and not submit:
            print("[note] scan is stale - continuing only because of --ignore-age (dry run)")
        else:
            sys.exit("Latest scan run is too old - scan may have failed. No orders placed.")

    mode = ENV.get("mode", "sim").strip().lower()
    if submit and mode == "live" and not a.i_understand_live:
        sys.exit("mode=live needs --i-understand-live. Aborting.")
    if submit and not market_open() and not a.force_hours:
        sys.exit("Outside 9:45-15:45 ET Mon-Fri - not submitting (use --force-hours to override).")

    today = datetime.now(ET).strftime("%Y-%m-%d")
    prev = json.loads(placed_file.read_text()) if placed_file.exists() else {}
    placed = {today: prev.get(today, [])}                   # keep only today
    todays = placed[today]
    done_keys = {x["key"] for x in todays}
    day_loss = sum(x["max_loss"] for x in todays)

    one_per_ticker = LIM.get("one_order_per_ticker", "true").strip().lower() in ("1", "true", "yes", "on")
    done_tickers = lambda: {x.get("ticker") for x in todays if x.get("ticker")}
    maxn = int(LIM["max_orders_per_day"])
    max_trade_loss = float(LIM["max_loss_per_trade"])
    max_day_loss = float(LIM["max_loss_per_day"])
    print(f"{len(trades)} orderable trades in latest run | mode={mode} | "
          f"{'SUBMIT' if submit else 'DRY RUN'}")

    host = ".".join(["sim-api" if mode == "sim" else "api", "tradestation", "com"])
    token, broker_tickers = None, set()
    if submit:
        acct = account_id(cfg)
        if not acct or acct.lower().startswith("set-in"):
            sys.exit("No account id: set TS_ACCOUNT_ID (GitHub secret) or [ENVIRONMENT] account_id.")
        token = get_token(credentials(auth_file))
        if one_per_ticker and as_bool(LIM.get("check_broker_orders", "true")):
            broker_tickers = broker_tickers_today(host, token, acct)
            print(f"Broker already has orders today/open for: {', '.join(sorted(broker_tickers)) or 'none'}")

    for r in trades:
        try:
            key, label, payload, loss = build_order(r, cfg)
        except (ValueError, KeyError) as e:
            print(f"skip {r.get('ticker')}: {e}"); continue
        tk = r["ticker"].split(":")[-1].strip().upper()
        if key in done_keys:               print(f"skip {label}: already placed today"); continue
        if one_per_ticker and tk in done_tickers():
            print(f"skip {label}: {tk} already has an order today (one_order_per_ticker)"); continue
        if tk in broker_tickers:
            print(f"skip {label}: {tk} already has an order at the broker (today or open)"); continue
        if len(todays) >= maxn:            print("Daily order cap reached."); break
        if loss > max_trade_loss:          print(f"skip {label}: max loss ${loss:.0f} > ${max_trade_loss:.0f}"); continue
        if day_loss + loss > max_day_loss: print(f"skip {label}: daily loss cap ${max_day_loss:.0f}"); continue
        print(f"{'PLACE' if submit else 'WOULD PLACE'}: {label} (max loss ${loss:.0f})")
        if show_payload:
            print(json.dumps(payload, indent=1))
        if not submit:
            # dry run: count this order against the caps (in memory only, nothing is saved)
            todays.append({"key": key, "max_loss": loss, "ticker": tk}); done_keys.add(key); day_loss += loss
            continue
        res = requests.post(f"https://{host}/v3/orderexecution/orders",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload, timeout=30)
        print("  ->", res.status_code, res.text[:400])
        ok, failed = entry_accepted(res)
        if failed:
            print(f"  !! {len(failed)} order(s) in this request FAILED: {failed}")
        if ok:
            todays.append({"key": key, "max_loss": loss, "ticker": tk}); done_keys.add(key); day_loss += loss
            placed_file.write_text(json.dumps(placed, indent=1))   # saved per order: a crash can't lose it
        with open(orders_log, "a", newline="") as f:
            csv.writer(f).writerow([datetime.now().isoformat(timespec="seconds"), mode, label,
                                    res.status_code, res.text[:300]])
    if submit:
        placed_file.write_text(json.dumps(placed, indent=1))


if __name__ == "__main__":
    main()
