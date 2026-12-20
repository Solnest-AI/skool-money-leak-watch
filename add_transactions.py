#!/usr/bin/env python3
"""Add a bank or card export to Money Leak Watch. Reads one file, never talks to a bank.

    PY add_transactions.py FILE --account "Visa 1234" --preview    show what it read, save nothing
    PY add_transactions.py FILE --account "Visa 1234"              save it
    PY add_transactions.py --list                                  what has been added so far

FILE is a CSV export from a bank or card, or a JSON list of rows shaped like
    {"date": "2026-10-03", "name": "WHAT THE STATEMENT SAYS", "amount": 29.00}
where a POSITIVE amount is money OUT. Optional per row: account, category, pending, id.

CSV columns are worked out from the header row (date, description, amount, or debit and
credit). When the file has no header, or the guess is wrong, name them left to right:
    --columns date,name,out,in,skip       (date, name, amount, out, in, category, skip)
With one amount column the sign is guessed (most rows in a spending account are money out)
and printed; force it with --out positive or --out negative.

Adding the same export twice, or two exports that overlap, never double counts: a row that
is already saved is skipped. Two identical rows inside ONE export are both kept, because a
charge that really did land twice is exactly what the watch looks for.

Saves to ~/.solnest/money-leak-watch/transactions/<account>.json. Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from leak_watch import home_dir, money  # noqa: E402

DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%m/%d/%y", "%d/%m/%y",
                "%b %d, %Y", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%B %d, %Y", "%Y%m%d", "%m-%d-%Y", "%d.%m.%Y")
HEADER_WORDS = (   # first match wins, checked in this order for each column
    ("skip", r"balance|running|cheque|check ?n|reference|card ?n|account ?n|currency|type|status"),
    ("out", r"debit|withdraw|money out|paid out|charge"),
    ("in", r"credit|deposit|money in|paid in"),
    ("amount", r"amount|value"),
    ("date", r"date|posted"),
    ("category", r"categor"),
    ("name", r"descri|name|payee|merchant|memo|detail|narrat|transaction"),
)
ROLES = {"date", "name", "amount", "out", "in", "category", "skip"}


class ImportError_(Exception):
    """Something about the file the member (or Claude) fixes. Plain words."""


def parse_date(text: str, fmt: str | None):
    text = text.strip()
    for f in ([fmt] if fmt else DATE_FORMATS):
        with contextlib.suppress(ValueError):
            return datetime.strptime(text, f).date()
    return None


def parse_amount(text) -> float | None:
    t = str(text or "").strip()
    if not t:
        return None
    neg = t.startswith("(") and t.endswith(")") or t.endswith("-") or t.upper().endswith("CR")
    t = re.sub(r"(?i)cr$|dr$", "", t)
    t = re.sub(r"[^0-9.,\-]", "", t).rstrip("-")
    if "," in t and "." in t:
        t = t.replace(",", "")
    elif "," in t:      # 1,234 or 12,50
        t = t.replace(",", ".") if re.search(r",\d{2}$", t) else t.replace(",", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return -abs(v) if neg else v


def guess_roles(header: list[str]) -> list[str]:
    roles = []
    for cell in header:
        role = next((r for r, words in HEADER_WORDS if re.search(words, cell, re.I)), "skip")
        if role != "skip" and role in roles:
            role = "skip"                      # keep the first date, the first name
        roles.append(role)
    return roles


def read_csv(path: Path, columns: str | None, date_format: str | None, out_sign: str | None):
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="latin-1")
    lines = [r for r in csv.reader(text.splitlines()) if any(c.strip() for c in r)]
    if not lines:
        raise ImportError_("the file is empty")
    has_header = not any(parse_date(c, date_format) for c in lines[0][:2])
    if columns:
        roles = [c.strip().lower() or "skip" for c in columns.split(",")]
        bad = [r for r in roles if r not in ROLES]
        if bad:
            raise ImportError_(f"--columns does not know '{bad[0]}'. Use: {', '.join(sorted(ROLES))}")
    elif has_header:
        roles = guess_roles(lines[0])
    else:
        n = max(len(r) for r in lines[:20])
        roles = {3: ["date", "name", "amount"], 4: ["date", "name", "out", "in"],
                 5: ["date", "name", "out", "in", "skip"]}.get(n)
        if not roles:
            raise ImportError_(f"this file has no header row and {n} columns, so the columns must be "
                               f"named: --columns date,name,amount (left to right, 'skip' for the rest)")
    body = lines[1:] if has_header else lines
    need = "date" in roles and "name" in roles and ("amount" in roles or "out" in roles or "in" in roles)
    if not need:
        raise ImportError_("could not find a date, a description and an amount column"
                           + (f" in this header: {', '.join(lines[0])}" if has_header else "")
                           + ". Name them with --columns, left to right")
    idx = {r: i for i, r in enumerate(roles) if r != "skip"}
    dates = [r[idx["date"]] for r in body if len(r) > idx["date"]]
    fmt = date_format or next((f for f in DATE_FORMATS
                               if dates and all(parse_date(d, f) for d in dates[:200])), None)

    def cell(row, role):
        i = idx.get(role)
        return row[i].strip() if i is not None and i < len(row) else ""

    rows, skipped = [], 0
    for r in body:
        d = parse_date(cell(r, "date"), fmt)
        if "amount" in idx:
            amt = parse_amount(cell(r, "amount"))
        else:
            o, i = parse_amount(cell(r, "out")), parse_amount(cell(r, "in"))
            amt = None if o is None and i is None else abs(o or 0.0) - abs(i or 0.0)
        if d is None or amt is None or not cell(r, "name"):
            skipped += 1
            continue
        row = {"date": d.isoformat(), "name": re.sub(r"\s+", " ", cell(r, "name")), "amount": amt}
        if cell(r, "category"):
            row["category"] = cell(r, "category")
        rows.append(row)
    note = ""
    if "amount" in idx and rows:
        if out_sign is None:
            negatives = sum(1 for r in rows if r["amount"] < 0)
            out_sign = "negative" if negatives > len(rows) / 2 else "positive"
            note = (f"Sign was guessed: {out_sign} amounts are money OUT "
                    f"(if the preview has it backwards, add --out {'positive' if out_sign == 'negative' else 'negative'})")
        if out_sign == "negative":
            for r in rows:
                r["amount"] = -r["amount"]
    for r in rows:
        r["amount"] = round(r["amount"], 2)
    return rows, skipped, note


def read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as e:
        raise ImportError_(f"this is not valid JSON ({e})") from e
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list):
        raise ImportError_("the JSON file must be a list of rows")
    rows, skipped = [], 0
    for raw in data:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        d = parse_date(str(raw.get("date") or "")[:10], "%Y-%m-%d")
        try:
            amt = round(float(raw.get("amount")), 2)
        except (TypeError, ValueError):
            amt = None
        name = raw.get("name") or raw.get("description") or raw.get("merchant_name")
        if d is None or amt is None or not name:
            skipped += 1
            continue
        row = {"date": d.isoformat(), "name": re.sub(r"\s+", " ", str(name)).strip(), "amount": amt}
        cat = raw.get("category") or (raw.get("personal_finance_category") or {}).get("primary")
        for key, val in (("account", raw.get("account")), ("category", cat),
                         ("merchant_name", raw.get("merchant_name")),
                         ("id", raw.get("id") or raw.get("transaction_id")),
                         ("pending_id", raw.get("pending_id") or raw.get("pending_transaction_id"))):
            if val:
                row[key] = str(val)
        if raw.get("pending"):
            row["pending"] = True
        rows.append(row)
    return rows, skipped, ""


def _key(r: dict):
    return (r["date"], r["name"].upper(), round(float(r["amount"]), 2), r.get("account", ""), bool(r.get("pending")))


def merge(existing: list[dict], new: list[dict]):
    """Rows already saved are skipped, but a row repeated inside the new file is kept as many
    times as it appears there. Returns (merged rows, number added)."""
    have, seen, out, added = Counter(_key(r) for r in existing), Counter(), list(existing), 0
    for r in new:
        k = _key(r)
        seen[k] += 1
        if seen[k] > have[k]:
            out.append(r)
            added += 1
    out.sort(key=lambda r: (r["date"], r["name"]))
    return out, added


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "account"


def store(home: Path, account: str) -> Path:
    return home / "transactions" / f"{slug(account)}.json"


def load_store(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def list_stores(home: Path) -> int:
    files = sorted((home / "transactions").glob("*.json")) if (home / "transactions").is_dir() else []
    if not files:
        print("Nothing added yet.")
        return 1
    for f in files:
        rows = load_store(f)
        if not rows:
            print(f"{f.stem}: empty or unreadable")
            continue
        accounts = sorted({r.get("account") or f.stem for r in rows})
        print(f"{', '.join(accounts[:4])}: {len(rows)} rows, {min(r['date'] for r in rows)} to "
              f"{max(r['date'] for r in rows)}")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Add a bank or card export to Money Leak Watch.")
    ap.add_argument("file", nargs="?", help="a CSV export, or a JSON list of rows")
    ap.add_argument("--account", help='a short name you will recognise, like "Visa 1234"')
    ap.add_argument("--columns", help="column roles left to right: date,name,amount,out,in,category,skip")
    ap.add_argument("--out", choices=["positive", "negative"], help="which sign means money out (one amount column)")
    ap.add_argument("--date-format", help="for example %%d/%%m/%%Y when day comes first")
    ap.add_argument("--preview", action="store_true", help="show what was read, save nothing")
    ap.add_argument("--replace", action="store_true", help="replace what is saved for this account")
    ap.add_argument("--list", action="store_true", help="show what has been added")
    a = ap.parse_args()
    home = home_dir()
    if a.list:
        return list_stores(home)
    try:
        if not a.file or not a.account:
            raise ImportError_('give the file and an account name: add_transactions.py FILE --account "Visa 1234"')
        path = Path(a.file).expanduser()
        if not path.is_file():
            raise ImportError_(f"no file at {path}")
        if path.suffix.lower() == ".json":
            rows, skipped, note = read_json(path)
        else:
            rows, skipped, note = read_csv(path, a.columns, a.date_format, a.out)
        if not rows:
            raise ImportError_("no rows with a date, a description and an amount were found")
    except ImportError_ as e:
        print(f"Could not add this file: {e}", file=sys.stderr)
        return 1
    for r in rows:
        r.setdefault("account", a.account)

    dest = store(home, a.account)
    merged, added = merge([] if a.replace else load_store(dest), rows)
    out_total = sum(r["amount"] for r in rows if r["amount"] > 0)
    in_total = -sum(r["amount"] for r in rows if r["amount"] < 0)
    print(f"Read {len(rows)} rows, {min(r['date'] for r in rows)} to {max(r['date'] for r in rows)}"
          + (f" ({skipped} line(s) skipped: no date, description or amount)" if skipped else ""))
    print(f"Money out {money(out_total)} | money in {money(in_total)}")
    if note:
        print(note)
    for r in rows[:5]:
        print(f"  {r['date']}  {'OUT' if r['amount'] > 0 else 'IN '} {money(abs(r['amount'])):>12}  {r['name'][:50]}")
    if a.preview:
        print(f"Preview only, nothing saved. {added} of these rows are new for '{a.account}'.")
        return 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=1) + "\n", encoding="utf-8")
    tmp.replace(dest)
    print(f"Saved: {added} new, {len(rows) - added} already there. '{a.account}' now has {len(merged)} rows.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
