#!/usr/bin/env python3
"""Money Leak Watch: a monthly read-only scan of your transactions for money leaking out.

What it reports for the target month (default: the month that just ended):
  1. NEW recurring charges      monthly cadence, not charged at all in the 90 days before it started
  2. PRICE RISES                recurring merchant's month total more than 10% above its 3-month median
  3. DUPLICATE / MULTIPLE PLANS same merchant 2+ near-identical charges in one month, or 2+ separate
                                monthly plans at different prices
  4. INTEREST + PENALTY FEES    interest charges, overdraft interest, NSF, annual fee lines
  5. USAGE-BILLED VENDORS       the pay-as-you-go vendors you name in settings, month over month

READ-ONLY. It never cancels, pays, moves or edits anything, and it never talks to a bank.
It only reads the transactions you added (add_transactions.py). The only things it writes are
the report file, one line in runs.log, and (only if you turned it on) one alert message.

Where things live (nothing of yours is inside this folder except .env):
  ~/.solnest/money-leak-watch/settings.json      your thresholds, alert channel, vendors
  ~/.solnest/money-leak-watch/transactions/      what add_transactions.py saved
  ~/.solnest/money-leak-watch/reports/           one report per month
  <this folder>/.env                             the Telegram bot token, if you use alerts

Run (PY is bin/py in this folder):
  PY leak_watch.py --sample                 a demo on made-up data, writes and sends nothing
  PY leak_watch.py --dry-run                your data, printed only
  PY leak_watch.py --month 2026-10          a specific month
  PY leak_watch.py                          real run: report file, plus the alert if it is on
  PY leak_watch.py --telegram-chats         list the chats that messaged your bot (to find your chat id)
  PY leak_watch.py --test-alert             send one test message to your alert channel

Amounts: POSITIVE = money OUT. A pending row and its posted twin are two rows in most feeds,
so pending rows are dropped when a posted twin exists or when they went stale.

Exit codes: 0 = ran (whatever it found). 1 = could not do its job (no data, bad settings).
Findings travel in the report and the alert, never in the exit code.
Standard library only, Python 3.9+.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import statistics
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "money-leak-watch"

# Every member setting, with its default. settings.json only needs the ones they changed.
DEFAULTS = {
    "currency": "",                 # shown in the report header, for example "CAD"
    "price_rise_percent": 10,       # flag a recurring merchant this far above its 3-month median
    "price_rise_min_dollars": 5,    # ...and at least this much more in dollars
    "same_charge_percent": 3,       # charges this close in price count as the same plan
    "new_lookback_days": 90,        # "new" means not charged in this many days before it started
    "stale_pending_days": 14,       # a pending row older than this is treated as gone
    "stale_data_days": 35,          # warn when the newest transaction is older than this
    "ignore_merchants": [],         # words or patterns to leave out of sections 1 to 3
    "merchant_aliases": {},         # {"NAME ON STATEMENT": "NAME TO GROUP IT UNDER"}
    "usage_vendors": {},            # {"Label": {"match": "WORDS", "exclude": "", "skip_amounts": []}}
    "watch_group": {"label": "", "match": []},   # one group of vendors to total together
    "accounts": {},                 # {"Visa 1234": {"name": "Business card", "group": "business"}}
    "alert": {"channel": "none", "telegram_chat_id": ""},   # channel: none or telegram
    "schedule": {"day": 2, "time": "09:00"},
}

RISE_PCT = 0.10
RISE_MIN = 5.0
DUP_AMOUNT_TOL = 0.03
SERIES_TOL = 0.03
STALE_PENDING_DAYS = 14
NEW_LOOKBACK_DAYS = 90
USAGE_VENDORS: dict = {}      # label -> (match regex, exclude regex or None, amounts to skip)
GROUP_LABEL = ""
GROUP_RE = None
MERCHANT_ALIASES: dict = {}
IGNORE_RE = None

# Section 4. Word-bounded on purpose: a bare "NSF" matches inside "TRANSFER".
FEE_RE = re.compile(
    r"INTEREST CHARGES?\b|OVERDRAFT INTEREST|\bNSF\b|ANNUAL FEE", re.I)

# Not merchants: money moving between your own pockets, loans, payroll, income.
NOT_MERCHANT_PRIMARY = {"TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS", "INCOME", "BANK_FEES"}
NOT_MERCHANT_RE = re.compile(
    r"E-?TRANSFER|TRANSFERT|CUSTOMER TRANSFER|PAYMENT - THANK|PAYMENT RECEIVED|MB-CREDIT CARD|"
    r"\bWISE\b|INTEREST|MORTGAGE|LOAN|CHEQUE|DEPOSIT|WITHDRAWAL|PLAN FEE|LINE FEE|^CORRECTION", re.I)
# Recurring-shaped but not subscriptions (utilities, insurance, gas, groceries, food delivery).
NOISY_PRIMARY = {"FOOD_AND_DRINK", "TRANSPORTATION", "TRAVEL", "PERSONAL_CARE", "MEDICAL"}
# Shopping: spend swings month to month by design, so it is not a "price rise".
SHOPPING_PRIMARY = {"GENERAL_MERCHANDISE", "HOME_IMPROVEMENT"}
KNOWN_PRIMARY = NOT_MERCHANT_PRIMARY | NOISY_PRIMARY | SHOPPING_PRIMARY | {"GENERAL_SERVICES"}
# Free-text categories (a bank export, a bookkeeping account name) folded into the groups above.
CATEGORY_WORDS = (
    ("FOOD_AND_DRINK", r"food|meal|restaurant|grocer|dining|coffee|bar\b"),
    ("TRANSPORTATION", r"transport|fuel|gas\b|gasoline|parking|auto|vehicle|taxi|transit"),
    ("TRAVEL", r"travel|airfare|airline|hotel|lodging|flight"),
    ("MEDICAL", r"medical|health|pharmacy|dental"),
    ("PERSONAL_CARE", r"personal care|salon|gym|fitness"),
    ("HOME_IMPROVEMENT", r"home improvement|hardware|repairs?\b|maintenance|supplies"),
    ("GENERAL_MERCHANDISE", r"shopping|merchandise|retail|department store"),
    ("TRANSFER_OUT", r"transfer|owner draw|payroll|wages|loan|mortgage|tax"),
    ("GENERAL_SERVICES", r"software|subscription|service|dues|saas|professional|advertis|marketing"),
)


class SetupError(Exception):
    """Something the member fixes (no data yet, a typo in settings). Exit 1, plain words."""


# --- settings ------------------------------------------------------------------

def home_dir() -> Path:
    """The member's own folder for this tool. Outside the tool folder, so no update touches it."""
    if os.environ.get("MONEY_LEAK_WATCH_HOME"):
        return Path(os.environ["MONEY_LEAK_WATCH_HOME"]).expanduser()
    base = os.environ.get("SOLNEST_HOME") or (Path.home() / ".solnest")
    return Path(base).expanduser() / NAME


def load_settings(home: Path) -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    path = home / "settings.json"
    if path.is_file():
        try:
            mine = json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError as e:
            raise SetupError(f"settings.json has a typo ({e}). Fix it or delete the file to go back "
                             f"to the defaults: {path}") from e
        if not isinstance(mine, dict):
            raise SetupError(f"settings.json must be a set of name: value pairs: {path}")
        for k, v in mine.items():
            if k in s and isinstance(s[k], dict) and isinstance(v, dict) and k in ("alert", "schedule", "watch_group"):
                s[k].update(v)
            elif k in s:
                s[k] = v
    return s


def _words_re(value, what: str):
    """A list of words/patterns (or one string) -> one case-insensitive regex, or None."""
    parts = [value] if isinstance(value, str) else list(value or [])
    parts = [str(p).strip() for p in parts if str(p).strip()]
    if not parts:
        return None
    try:
        return re.compile("|".join(f"(?:{p})" for p in parts), re.I)
    except re.error as e:
        raise SetupError(f"settings.json: {what} has a pattern that does not work ({e})") from e


def configure(s: dict) -> None:
    """Turn the member's settings into the values the checks use."""
    global RISE_PCT, RISE_MIN, DUP_AMOUNT_TOL, SERIES_TOL, STALE_PENDING_DAYS, NEW_LOOKBACK_DAYS
    global USAGE_VENDORS, GROUP_LABEL, GROUP_RE, MERCHANT_ALIASES, IGNORE_RE
    try:
        RISE_PCT = float(s["price_rise_percent"]) / 100
        RISE_MIN = float(s["price_rise_min_dollars"])
        DUP_AMOUNT_TOL = SERIES_TOL = float(s["same_charge_percent"]) / 100
        STALE_PENDING_DAYS = int(s["stale_pending_days"])
        NEW_LOOKBACK_DAYS = int(s["new_lookback_days"])
        int(s["stale_data_days"])
    except (TypeError, ValueError) as e:
        raise SetupError(f"settings.json: a threshold is not a number ({e})") from e
    if RISE_PCT <= 0 or SERIES_TOL < 0:
        raise SetupError("settings.json: price_rise_percent must be above 0")
    USAGE_VENDORS = {}
    for label, v in (s.get("usage_vendors") or {}).items():
        v = {"match": v} if isinstance(v, (str, list)) else (v or {})
        inc = _words_re(v.get("match"), f"usage_vendors > {label} > match")
        if inc is None:
            continue
        exc = _words_re(v.get("exclude"), f"usage_vendors > {label} > exclude")
        try:
            skip = tuple(float(x) for x in (v.get("skip_amounts") or []))
        except (TypeError, ValueError) as e:
            raise SetupError(f"settings.json: usage_vendors > {label} > skip_amounts must be numbers") from e
        USAGE_VENDORS[str(label)] = (inc, exc, skip)
    g = s.get("watch_group") or {}
    GROUP_RE = _words_re(g.get("match"), "watch_group > match")
    GROUP_LABEL = str(g.get("label") or "Watch group")
    MERCHANT_ALIASES = {str(k).upper().strip(): str(v).upper().strip()
                        for k, v in (s.get("merchant_aliases") or {}).items()}
    IGNORE_RE = _words_re(s.get("ignore_merchants"), "ignore_merchants")


# --- loading -------------------------------------------------------------------

def merchant_key(r) -> str:
    """Key on the bank DESCRIPTOR (`name`), not an enriched `merchant_name`.

    Enrichment renames merchants without warning, which makes an old vendor look new and
    splits its history. Descriptors are stable; tokens with digits (store numbers, invoice
    refs) are dropped so they don't split one vendor into many.
    """
    m = (r.get("name") or r.get("merchant_name") or "?").upper()
    m = re.sub(r"\b\S*\d\S*\b", " ", m)
    m = re.sub(r"\b(INC|LLC|LTD|CORP)\b\.?", " ", m)
    m = re.sub(r"[^A-Z* ]+", " ", m)
    m = re.sub(r"\s+", " ", m).strip(" *") or "?"
    return MERCHANT_ALIASES.get(m, m)


def normalize_category(raw) -> str:
    """A category from any source -> one of the groups the checks know, or ''."""
    if isinstance(raw, dict):
        raw = raw.get("primary")
    text = str(raw or "").strip()
    if not text:
        return ""
    up = re.sub(r"[^A-Z]+", "_", text.upper()).strip("_")
    if up in KNOWN_PRIMARY:
        return up
    for primary, words in CATEGORY_WORDS:
        if re.search(words, text, re.I):
            return primary
    return ""


def prepare(raw_rows, accounts: dict | None = None, default_account: str = ""):
    """Rows in the simple shape (or a bank-feed shape) -> rows the checks read.
    Returns (rows sorted by date, number skipped because a date or amount was missing)."""
    accounts = accounts or {}
    rows, skipped = [], 0
    for n, raw in enumerate(raw_rows):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        try:
            d = date.fromisoformat(str(raw.get("date") or "")[:10])
            amount = float(raw.get("amount"))
        except (TypeError, ValueError):
            skipped += 1
            continue
        acct = str(raw.get("account") or raw.get("account_id") or default_account or "account")
        info = accounts.get(acct) if isinstance(accounts.get(acct), dict) else {}
        rows.append({
            "date": d.isoformat(), "amount": amount,
            "name": str(raw.get("name") or raw.get("description") or raw.get("merchant_name") or "?"),
            "merchant_name": raw.get("merchant_name") or "",
            "pending": bool(raw.get("pending")),
            "transaction_id": str(raw.get("id") or raw.get("transaction_id") or f"row{n}"),
            "pending_transaction_id": raw.get("pending_id") or raw.get("pending_transaction_id"),
            "account_id": acct,
            "_d": d, "_mask": acct, "_acct": str(info.get("name") or ""),
            "_entity": str(info.get("group") or ""),
            "_pfc": normalize_category(raw.get("category") or raw.get("personal_finance_category")),
        })
    for r in rows:
        r["_m"] = merchant_key(r)
    rows.sort(key=lambda r: r["_d"])
    return rows, skipped


def load(home: Path, settings: dict):
    """Every transactions/*.json in the member's folder. Returns (rows, warnings)."""
    folder = home / "transactions"
    files = sorted(folder.glob("*.json")) if folder.is_dir() else []
    raw, warnings = [], []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            warnings.append(f"{f.name} could not be read ({type(e).__name__}) and was left out")
            continue
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        for r in data if isinstance(data, list) else []:
            if isinstance(r, dict) and not (r.get("account") or r.get("account_id")):
                r = dict(r, account=f.stem)
            raw.append(r)
    rows, skipped = prepare(raw, settings.get("accounts") or {})
    if not rows:
        raise SetupError("there are no transactions yet. Add a bank or card export first "
                         "(add_transactions.py), then run this again")
    if skipped:
        warnings.append(f"{skipped} row(s) had no date or amount and were left out")
    return rows, warnings


def dedupe(rows):
    """Drop pending rows that have a posted twin or went stale. Returns (kept, stats)."""
    posted = [r for r in rows if not r.get("pending")]
    pending = [r for r in rows if r.get("pending")]
    linked = {r.get("pending_transaction_id") for r in posted if r.get("pending_transaction_id")}
    newest = max(r["_d"] for r in rows)

    by_acct_merchant, by_acct = defaultdict(list), defaultdict(list)
    for r in posted:
        by_acct_merchant[(r["account_id"], r["_m"])].append(r)
        by_acct[r["account_id"]].append(r)
    used = set()   # each posted row absorbs at most one pending row

    kept, stats = list(posted), {"linked": 0, "fuzzy": 0, "stale": 0, "kept_pending": 0}
    for p in sorted(pending, key=lambda r: r["_d"]):
        if p["transaction_id"] in linked:
            stats["linked"] += 1
            continue
        # Same merchant within 2%, else the exact same amount on the same account (the descriptor
        # can change between pending and posted, and most pairs carry no link).
        twin = None
        same_m = by_acct_merchant.get((p["account_id"], p["_m"]), [])
        for c in same_m + by_acct.get(p["account_id"], []):
            if id(c) in used:
                continue
            lag = (c["_d"] - p["_d"]).days
            if not 0 <= lag <= 10:
                continue
            if c["_m"] == p["_m"]:
                ok = abs(c["amount"] - p["amount"]) <= max(0.02 * abs(p["amount"]), 0.02)
            else:
                ok = abs(c["amount"] - p["amount"]) < 0.005
            if ok:
                twin = c
                break
        if twin is not None:
            used.add(id(twin))
            stats["fuzzy"] += 1
            continue
        if (newest - p["_d"]).days > STALE_PENDING_DAYS:
            stats["stale"] += 1
            continue
        stats["kept_pending"] += 1
        kept.append(p)
    kept.sort(key=lambda r: r["_d"])
    return kept, stats


# --- helpers -------------------------------------------------------------------

def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def ym(d: date) -> str:
    return d.strftime("%Y-%m")


def money(x: float) -> str:
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


def is_merchant_charge(r) -> bool:
    name = r.get("name") or ""
    return (r["amount"] > 0 and r["_pfc"] not in NOT_MERCHANT_PRIMARY
            and not NOT_MERCHANT_RE.search(name)
            and not FEE_RE.search(name)
            and not (IGNORE_RE and IGNORE_RE.search(name)))


def usage_label(r):
    s = f"{r.get('name') or ''} | {r.get('merchant_name') or ''}"
    for label, (inc, exc, skip) in USAGE_VENDORS.items():
        if inc.search(s) and not (exc and exc.search(s)):
            if any(abs(abs(r["amount"]) - p) < 0.01 for p in skip):
                return None      # a fixed plan price from the same vendor: a subscription, not usage
            return label
    return None


def series_of(charges):
    """Group a merchant's charges into price series (amounts within SERIES_TOL)."""
    series = []
    for c in sorted(charges, key=lambda r: r["amount"]):
        for s in series:
            ref = statistics.median(x["amount"] for x in s)
            if abs(c["amount"] - ref) <= SERIES_TOL * ref:
                s.append(c)
                break
        else:
            series.append([c])
    return series


def monthly_series(s) -> bool:
    """A series is a monthly plan if it shows up in 2+ distinct months with ~monthly spacing."""
    ds = sorted({r["_d"] for r in s})
    months = {ym(d) for d in ds}
    if len(months) < 2:
        return False
    gaps = [(b - a).days for a, b in zip(ds, ds[1:]) if (b - a).days > 3]
    return any(20 <= g <= 40 for g in gaps)


# --- the five checks -----------------------------------------------------------

def analyse(rows, target: date):
    m0, m1 = target, add_months(target, 1)          # target month [m0, m1)
    prior3 = [add_months(target, -i) for i in (3, 2, 1)]
    hist_start = add_months(target, -6)

    in_month = [r for r in rows if m0 <= r["_d"] < m1]
    charges = [r for r in rows if is_merchant_charge(r) and usage_label(r) is None]

    by_merchant = defaultdict(list)
    for r in charges:
        if r["_d"] < m1:
            by_merchant[r["_m"]].append(r)

    # 1. new recurring merchants
    new_recurring = []
    for m, cs in by_merchant.items():
        if not any(m0 <= c["_d"] < m1 for c in cs):
            continue
        if cs[0]["_pfc"] in NOISY_PRIMARY:
            continue
        for s in series_of([c for c in cs if c["_d"] >= hist_start]):
            if not monthly_series(s) or not any(m0 <= c["_d"] < m1 for c in s):
                continue
            first = min(c["_d"] for c in s)
            if first < add_months(target, -2):
                continue   # established for 3+ months: not new
            before = [c for c in cs if first - timedelta(days=NEW_LOOKBACK_DAYS) <= c["_d"] < first]
            if not before:
                amt = statistics.median(c["amount"] for c in s)
                new_recurring.append((m, first, amt, s[-1]))

    # Also list brand-new merchants this month that might BECOME recurring (first charge only).
    first_seen = []
    for m, cs in by_merchant.items():
        here = [c for c in cs if m0 <= c["_d"] < m1]
        # Services and software only. A row with no category at all is kept (most exports have none).
        if not here or here[0]["_pfc"] not in ("GENERAL_SERVICES", ""):
            continue
        first = min(c["_d"] for c in here)
        if any(first - timedelta(days=NEW_LOOKBACK_DAYS) <= c["_d"] < first for c in cs):
            continue
        tot = sum(c["amount"] for c in here)
        if tot >= 10 and m not in {x[0] for x in new_recurring}:
            first_seen.append((m, first, tot, here[0]))
    first_seen.sort(key=lambda x: -x[2])

    # 2. price rises (month total vs median of the 3 prior month totals; needs all 3 months present)
    rises = []
    for m, cs in by_merchant.items():
        if cs[-1]["_pfc"] in NOISY_PRIMARY | SHOPPING_PRIMARY:
            continue
        tot, cnt = defaultdict(float), defaultdict(int)
        for c in cs:
            tot[ym(c["_d"])] += c["amount"]
            cnt[ym(c["_d"])] += 1
        if any(cnt.get(ym(p), 0) > 2 for p in prior3):
            continue   # bought often, not billed: a store, not a plan
        prev = [tot.get(ym(p), 0.0) for p in prior3]
        cur = tot.get(ym(target), 0.0)
        if cur <= 0 or min(prev) <= 0:
            continue
        med = statistics.median(prev)
        if cur > med * (1 + RISE_PCT) and cur - med >= RISE_MIN:
            rises.append((m, med, cur, (cur - med) / med, cs[-1]))
    rises.sort(key=lambda x: -(x[2] - x[1]))

    # 3. duplicate plans (same price twice in a month) and multiple plans (2+ monthly series)
    dups, multi = [], []
    for m, cs in by_merchant.items():
        if cs[-1]["_pfc"] in NOISY_PRIMARY:
            continue
        here = [c for c in cs if m0 <= c["_d"] < m1]
        if not here:
            continue
        before = [c for c in cs if hist_start <= c["_d"] < m0]
        if cs[-1]["_pfc"] in SHOPPING_PRIMARY and len({round(c["amount"]) for c in before}) > 5:
            continue   # a store with a varied cart: repeat prices are coincidence
        for s in series_of(here):
            if len(s) < 2:
                continue
            # Shopping categories only count when the same price was also billed in an earlier
            # month, i.e. it is a plan, not a cart.
            if s[0]["_pfc"] in SHOPPING_PRIMARY:
                ref = statistics.median(c["amount"] for c in s)
                if not any(abs(c["amount"] - ref) <= SERIES_TOL * ref for c in before):
                    continue
            dups.append((m, s))
        live = [s for s in series_of([c for c in cs if c["_d"] >= add_months(target, -2)])
                if monthly_series(s) and any(m0 <= c["_d"] < m1 for c in s)]
        if len(live) >= 2 and not any(d[0] == m for d in dups):
            multi.append((m, live))

    # 4. interest + penalty fees (target month in detail, 4-month trend per account)
    # A negative NSF line is a bounced item coming back in, not a fee: list it, never net it.
    fee_all = [r for r in rows if FEE_RE.search(r.get("name") or "")]
    bounced = sorted([r for r in fee_all if r["amount"] < 0 and re.search(r"\bNSF\b", r["name"], re.I)
                      and m0 <= r["_d"] < m1], key=lambda r: r["_d"])
    fee_rows = [r for r in fee_all if not (r["amount"] < 0 and re.search(r"\bNSF\b", r["name"], re.I))]
    fees_month = sorted([r for r in fee_rows if m0 <= r["_d"] < m1], key=lambda r: (r["_mask"], r["_d"]))
    trend_months = [add_months(target, -i) for i in (3, 2, 1, 0)]
    fee_trend = defaultdict(lambda: defaultdict(float))
    for r in fee_rows:
        if trend_months[0] <= r["_d"] < m1:
            fee_trend[(r["_mask"], r["_acct"])][ym(r["_d"])] += r["amount"]

    # 5. usage-billed vendors, month over month
    usage = defaultdict(lambda: defaultdict(float))
    usage_n = defaultdict(lambda: defaultdict(int))
    stack = defaultdict(lambda: defaultdict(float))
    for r in rows:
        if not trend_months[0] <= r["_d"] < m1:
            continue
        lab = usage_label(r)
        if lab:
            usage[lab][ym(r["_d"])] += r["amount"]
            if r["amount"] > 0:
                usage_n[lab][ym(r["_d"])] += 1
        if GROUP_RE:
            s = f"{r.get('name') or ''} | {r.get('merchant_name') or ''}"
            hit = GROUP_RE.search(s)
            if hit:
                stack[re.sub(r"\s+", " ", hit.group(0).upper()).strip()][ym(r["_d"])] += r["amount"]

    return {
        "target": target, "trend_months": trend_months, "in_month_n": len(in_month),
        "new_recurring": sorted(new_recurring, key=lambda x: -x[2]), "first_seen": first_seen,
        "rises": rises, "dups": dups, "multi": multi,
        "fees_month": fees_month, "fee_trend": fee_trend, "bounced": bounced,
        "usage": usage, "usage_n": usage_n, "stack": stack,
    }


# --- rendering -----------------------------------------------------------------

def label(m: str, r) -> str:
    """Descriptor key, plus the enriched merchant name when the descriptor alone is cryptic."""
    mn = (r.get("merchant_name") or "").strip()
    first = re.sub(r"[^A-Z]", "", mn.upper().split(" ")[0]) if mn else ""
    return f"{m} ({mn})" if first and first not in m.replace(" ", "") else m


def where(r) -> str:
    return f"{r['_mask']} {r['_entity'].lower()}".strip()


def is_partial(res, meta) -> bool:
    return meta["newest"] < add_months(res["target"], 1) - timedelta(days=1)


def render(res, meta) -> str:
    t = res["target"]
    tm = res["trend_months"]
    cur = f", {meta['currency']}" if meta.get("currency") else ""
    L = [
        f"# Money leaks: {ym(t)}" + (" (PARTIAL month)" if is_partial(res, meta) else ""),
        "",
        f"Run {meta['run_at']} | newest transaction {meta['newest']} | {res['in_month_n']} rows in month | "
        f"pending dropped: {meta['dedupe']['linked']} linked, {meta['dedupe']['fuzzy']} matched to a posted twin, "
        f"{meta['dedupe']['stale']} stale; {meta['dedupe']['kept_pending']} still pending.",
        f"Sign: positive = money out{cur}. Read-only report, nothing was changed.",
        "",
    ]
    if meta["warnings"]:
        L += ["## Data warnings", ""] + [f"- **{w}**" for w in meta["warnings"]] + [""]

    L += [f"## 1. New recurring charges (not seen in the {NEW_LOOKBACK_DAYS} days before)", ""]
    if res["new_recurring"]:
        L += ["| Merchant | Started | ~Monthly | Account |", "|---|---|---:|---|"]
        L += [f"| {label(m, r)} | {f} | {money(a)} | {where(r)} |" for m, f, a, r in res["new_recurring"]]
    else:
        L.append("None.")
    if res["first_seen"]:
        L += ["", "First charge this month, watch for a second (top 12):", ""]
        L += [f"- {label(m, r)}: {money(a)} on {f} ({where(r)})" for m, f, a, r in res["first_seen"][:12]]
    L.append("")

    L += [f"## 2. Price rises (more than {RISE_PCT*100:g}% over the 3-month median)", ""]
    if res["rises"]:
        L += ["| Merchant | 3-mo median | This month | Change | Account |", "|---|---:|---:|---:|---|"]
        L += [f"| {label(m, r)} | {money(med)} | {money(cur_)} | +{pct*100:.0f}% | {where(r)} |"
              for m, med, cur_, pct, r in res["rises"]]
    else:
        L.append("None.")
    L.append("")

    L += ["## 3. Duplicate or multiple plans", ""]
    if not res["dups"] and not res["multi"]:
        L.append("None.")
    for m, s in res["dups"]:
        L.append(f"- **{label(m, s[0])}**: {len(s)} near-identical charges this month: "
                 + ", ".join(f"{money(c['amount'])} {c['_d']}" for c in sorted(s, key=lambda r: r['_d']))
                 + f" ({where(s[0])})")
    for m, live in res["multi"]:
        L.append(f"- **{label(m, live[0][0])}**: {len(live)} separate monthly plans: "
                 + ", ".join(f"~{money(statistics.median(c['amount'] for c in s))}/mo" for s in live)
                 + f" ({where(live[0][0])})")
    L.append("")

    L += ["## 4. Interest, overdraft, NSF and annual fees", ""]
    if res["fees_month"]:
        L += ["| Date | Account | Line | Amount |", "|---|---|---|---:|"]
        L += [f"| {r['_d']} | {(r['_mask'] + ' ' + r['_acct']).strip()} | {r['name']} | {money(r['amount'])} |"
              for r in res["fees_month"]]
        L.append(f"\n**Total this month: {money(sum(r['amount'] for r in res['fees_month']))}**")
    else:
        L.append("None this month.")
    if res["bounced"]:
        L += ["", "Bounced items (NSF returns, money back in, not counted as fees): "
              + ", ".join(f"{r['_d']} {r['_mask']} {r['name']} {money(r['amount'])}" for r in res["bounced"])]
    if res["fee_trend"]:
        L += ["", "4-month trend by account:", "",
              "| Account | " + " | ".join(ym(m) for m in tm) + " |",
              "|---|" + "---:|" * len(tm)]
        for (mask, name), byM in sorted(res["fee_trend"].items(), key=lambda x: -sum(x[1].values())):
            L.append(f"| {(mask + ' ' + name).strip()} | " + " | ".join(money(byM.get(ym(m), 0.0)) for m in tm) + " |")
    L.append("")

    L += ["## 5. Usage-billed vendors, month over month", ""]
    if USAGE_VENDORS:
        L += ["| Vendor | " + " | ".join(ym(m) for m in tm) + " | MoM |",
              "|---|" + "---:|" * (len(tm) + 1)]
        for lab in USAGE_VENDORS:
            byM, n = res["usage"].get(lab, {}), res["usage_n"].get(lab, {})
            cur_, prev = byM.get(ym(tm[-1]), 0.0), byM.get(ym(tm[-2]), 0.0)
            mom = f"{(cur_ - prev) / prev * 100:+.0f}%" if prev else ("new" if cur_ else "-")
            cells = [f"{money(byM.get(ym(m), 0.0))} ({n.get(ym(m), 0)})" for m in tm]
            L.append(f"| {lab} | " + " | ".join(cells) + f" | {mom} |")
        tot = {ym(m): sum(res["usage"][lab].get(ym(m), 0.0) for lab in res["usage"]) for m in tm}
        L.append("| **Total** | " + " | ".join(f"**{money(tot[ym(m)])}**" for m in tm) + " | |")
        L += ["", "(n) = number of charges (refunds net into the total but are not counted)."]
    else:
        L.append("No usage-billed vendors are set yet. Tell Claude which of your tools bill by use "
                 "(credits, top ups, pay as you go) and they show here month over month.")
    if GROUP_RE:
        L += ["", f"{GROUP_LABEL}:", "",
              "| Vendor | " + " | ".join(ym(m) for m in tm) + " |",
              "|---|" + "---:|" * len(tm)]
        for v, byM in sorted(res["stack"].items(), key=lambda x: -sum(x[1].values())):
            L.append(f"| {v} | " + " | ".join(money(byM.get(ym(m), 0.0)) for m in tm) + " |")
        st = {ym(m): sum(b.get(ym(m), 0.0) for b in res["stack"].values()) for m in tm}
        L.append("| **Total** | " + " | ".join(f"**{money(st[ym(m)])}**" for m in tm) + " |")
    L += ["",
          "## Not checked", "",
          "- Accounts and cards you have not added, and anything paid outside them (cash, another bank).",
          "- Merchants whose statement name changes month to month can look new or split "
          "(fold them together with merchant_aliases in your settings).",
          "- Charges billed in another currency move with the exchange rate; a rise just over the "
          "threshold on a foreign plan may only be the rate.",
          "- Accounts in different currencies are summed as they are, not converted.",
          ""]
    return "\n".join(L)


def summary(res, meta) -> str:
    t = res["target"]
    fees = sum(r["amount"] for r in res["fees_month"])
    tm = res["trend_months"]
    lines = [f"Money leaks {ym(t)}" + (" (partial)" if is_partial(res, meta) else "")]
    lines.append(f"Interest/fees: {money(fees)} across {len({r['_mask'] for r in res['fees_month']})} accounts")
    top = sorted(res["fees_month"], key=lambda r: -r["amount"])[:3]
    if top:
        lines.append("  top: " + ", ".join(f"{r['_mask']} {money(r['amount'])}" for r in top))
    if USAGE_VENDORS:
        use_cur = sum(v.get(ym(tm[-1]), 0.0) for v in res["usage"].values())
        use_prev = sum(v.get(ym(tm[-2]), 0.0) for v in res["usage"].values())
        lines.append(f"Usage vendors: {money(use_cur)} (prev {money(use_prev)})")
    if GROUP_RE:
        lines.append(f"{GROUP_LABEL}: {money(sum(v.get(ym(tm[-1]), 0.0) for v in res['stack'].values()))}")
    if res["dups"] or res["multi"]:
        lines.append("Dup plans: " + ", ".join(sorted({m for m, _ in res['dups']} | {m for m, _ in res['multi']})))
    if res["rises"]:
        lines.append("Price rises: " + ", ".join(f"{m} +{p*100:.0f}%" for m, _, _, p, _ in res["rises"][:5]))
    if res["new_recurring"]:
        lines.append("New recurring: " + ", ".join(f"{m} {money(a)}" for m, _, a, _ in res["new_recurring"][:5]))
    for w in meta["warnings"]:
        lines.append(f"WARNING: {w}")
    if meta.get("report"):
        lines.append(f"Report: {meta['report']}")
    return "\n".join(lines)


# --- made-up demo data ---------------------------------------------------------

SAMPLE_SETTINGS = {"usage_vendors": {"Example API credits": {"match": "EXAMPLE API"}},
                   "accounts": {"Visa 1111": {"name": "Demo card", "group": "business"}}}


def sample_rows(target: date) -> list[dict]:
    """Invented transactions (no real merchant, account or amount) with one of each leak."""
    card, bank = "Visa 1111", "Chequing 2222"
    rows = []

    def add(months_back, day, name, amount, account=card, **extra):
        d = add_months(target, -months_back).replace(day=day)
        rows.append(dict({"date": d.isoformat(), "name": name, "amount": amount, "account": account}, **extra))

    for back in range(5, -1, -1):
        add(back, 7, "EXAMPLE CRM MONTHLY", 54.00 if back == 0 else 45.00)        # price rise this month
        add(back, 5, "EXAMPLE MEETINGS", 46.13)                                    # two plans, one vendor
        add(back, 18, "EXAMPLE MEETINGS", 25.75)
        add(back, 12, "CORNER GROCERY 0142", 61.20 + back, category="Groceries")
        add(back, 20, "CORNER GROCERY 0142", 48.75, category="Groceries")
        add(back, 15, "E-TRANSFER SENT", 500.00, account=bank)
        add(back, 1, "PAYROLL DEPOSIT", -3200.00, account=bank)
    for back in (3, 2, 1, 0):
        add(back, 3, "EXAMPLE CHATBOT PRO", 29.00)
        add(back, 22, "EXAMPLE API CREDITS", {3: 40.0, 2: 65.0, 1: 120.0, 0: 210.0}[back])
    add(0, 4, "EXAMPLE CHATBOT PRO", 29.00)                                        # charged twice this month
    add(1, 10, "EXAMPLE AI NOTES", 20.00)                                          # new recurring
    add(0, 10, "EXAMPLE AI NOTES", 20.00)
    add(0, 14, "EXAMPLE DESIGN TOOL", 99.00)                                       # first charge, watch it
    add(2, 26, "INTEREST CHARGES", 48.10)
    add(1, 26, "INTEREST CHARGES", 55.30)
    add(0, 26, "INTEREST CHARGES", 61.40)
    add(0, 2, "ANNUAL FEE", 120.00)
    add(0, 6, "EXAMPLE CRM MONTHLY", 54.00, pending=True)                          # pending twin, dropped
    last = add_months(target, 1) - timedelta(days=1)
    rows.append({"date": last.isoformat(), "name": "CORNER GROCERY 0142", "amount": 12.40,
                 "account": card, "category": "Groceries"})
    return rows


# --- side effects --------------------------------------------------------------

def read_env_val(path, key):
    try:
        for ln in Path(path).read_text(encoding="utf-8-sig").splitlines():
            ln = ln.strip()
            if ln.startswith(key + "="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return None


def _telegram_call(method: str, params: dict | None = None):
    """One call to the member's own bot. Returns (ok, parsed json or reason). Never prints the token."""
    token = read_env_val(ROOT / ".env", "TELEGRAM_BOT_TOKEN")
    if not token:
        return False, "no TELEGRAM_BOT_TOKEN in .env"
    try:
        data = urllib.parse.urlencode(params).encode() if params else None
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:
        # str(e) for an HTTP error is "HTTP Error 401: Unauthorized": no URL, so no token.
        return False, f"{type(e).__name__}: {e}"[:160].replace(token, "***")


def telegram(msg: str, chat_id: str):
    if not str(chat_id or "").strip():
        return False, "no telegram_chat_id in settings.json"
    ok, why = _telegram_call("sendMessage", {"chat_id": str(chat_id).strip(), "text": msg[:3900]})
    return ok, "sent" if ok else (why if isinstance(why, str) else "telegram said no")


def telegram_chats() -> int:
    ok, data = _telegram_call("getUpdates")
    if not ok:
        print(f"Could not ask Telegram ({data}). Check the bot token in .env.")
        return 1
    seen = {}
    for u in data.get("result", []) if isinstance(data, dict) else []:
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
        if chat.get("id") is not None:
            seen[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username") or "?"
    if not seen:
        print("No messages yet. Open Telegram, send your bot any message, then run this again.")
        return 1
    for cid, who in seen.items():
        print(f"chat id {cid}  ({who})")
    return 0


def send_alert(settings: dict, msg: str):
    """Returns (status word, detail). channel 'none' sends nothing."""
    alert = settings.get("alert") or {}
    channel = str(alert.get("channel") or "none").lower()
    if channel == "none":
        return "off", ""
    if channel == "telegram":
        ok, why = telegram(msg, alert.get("telegram_chat_id"))
        return ("sent", "") if ok else ("FAILED", why)
    return "FAILED", f"unknown alert channel '{channel}' in settings.json (use none or telegram)"


def run_log(home: Path, line: str) -> None:
    with contextlib.suppress(OSError):
        home.mkdir(parents=True, exist_ok=True)
        with (home / "runs.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--month", help="YYYY-MM to report (default: the month that just ended)")
    ap.add_argument("--dry-run", action="store_true", help="print the report and summary, write and send nothing")
    ap.add_argument("--sample", action="store_true", help="demo on made-up data; writes and sends nothing")
    ap.add_argument("--no-alert", action="store_true", help="write the report but send no alert")
    ap.add_argument("--telegram-chats", action="store_true", help="list chats that messaged your bot")
    ap.add_argument("--test-alert", action="store_true", help="send one test message to your alert channel")
    a = ap.parse_args()

    run_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    home = home_dir()
    if a.telegram_chats:
        return telegram_chats()
    try:
        if a.month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", a.month):
            raise SetupError(f"'{a.month}' is not a month like 2026-10")
        target = (date.fromisoformat(a.month + "-01") if a.month
                  else add_months(month_start(date.today()), -1))
        if a.sample:
            settings = json.loads(json.dumps(DEFAULTS))
            settings.update(SAMPLE_SETTINGS)
            configure(settings)
            rows, _ = prepare(sample_rows(target), settings["accounts"])
            warnings = ["This is the built-in demo on made-up data, not your accounts."]
        else:
            settings = load_settings(home)
            configure(settings)
            if a.test_alert:
                status, why = send_alert(settings, "Money Leak Watch is connected. Alerts will land here.")
                print(f"alert: {status}" + (f" ({why})" if why else "")
                      + (" (the alert channel is set to none in settings.json)" if status == "off" else ""))
                return 0 if status == "sent" else 1
            if (home / "plaid" / "enabled").is_file() and not a.dry_run:
                from plaid_feed import sync
                try: sync(home)
                except Exception as exc: raise SetupError("Plaid sync failed ("+type(exc).__name__+"). Check the bank connection. No report written.") from None
            rows, warnings = load(home, settings)
    except SetupError as e:
        print(f"money-leak-watch could not run: {e}", file=sys.stderr)
        if not a.dry_run and not a.sample:
            run_log(home, f"{run_at} | FAILED | {str(e)[:120]}")
        return 1

    posted = [r["_d"] for r in rows if not r.get("pending")] or [r["_d"] for r in rows]
    newest = max(posted)
    if not a.sample and (date.today() - newest).days > int(settings["stale_data_days"]):
        warnings.append(f"Your data stops at {newest}. Add a fresh export, then run this again")
    kept, stats = dedupe(rows)
    res = analyse(kept, target)
    report_path = home / "reports" / f"money-leaks-{ym(target)}.md"
    meta = {"run_at": run_at, "newest": newest, "dedupe": stats, "warnings": warnings,
            "currency": str(settings.get("currency") or ""), "report": None}
    if not (a.dry_run or a.sample):
        meta["report"] = str(report_path)
    report, short = render(res, meta), summary(res, meta)

    if a.dry_run or a.sample:
        print(report)
        print("\n----- short summary (nothing was written or sent) -----\n" + short)
        return 0

    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = report_path.with_suffix(".md.tmp")
    tmp.write_text(report, encoding="utf-8")
    tmp.replace(report_path)
    status, why = ("skipped", "") if a.no_alert else send_alert(settings, short)
    print(short)
    print(f"alert: {status}" + (f" ({why})" if why else ""))
    run_log(home, f"{run_at} | {ym(target)} | fees "
                  f"{money(sum(r['amount'] for r in res['fees_month']))} | warnings {len(warnings)} | "
                  f"alert {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
