"""Real CORE electric bills -> the rates Fleet Now uses.

The bills are private, so they live in data/electric_bills.csv (git-ignored; format in
data/electric_bills.example.csv), one row per billing cycle:
  cycle,start,end,kwh,peak_kw,total_usd,wpca,city_tax,franchise,source
wpca/city_tax/franchise are blank when only the total is known (no itemised bill).

- marginal rate (what one more kWh costs): the schedule's energy rate for today
  (fleet/tariff.py) + the WPCA and taxes printed on the newest itemised bill. So the
  rate follows CORE's new prices on their effective date and the bill's own adders.
- all-in rate: sum of billed totals / sum of billed kWh over the last 12 cycles. It
  includes demand, base charge and credits, for the whole house (not only mining).
"""
import csv
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from fleet import settings, tariff

logger = logging.getLogger(__name__)

BILLS_PATH = Path(os.getenv("FLEET_ELECTRIC_BILLS", str(settings.BASE_DIR / "data" / "electric_bills.csv")))


def _num(v):
    try:
        return float(v) if str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def load(path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    try:
        with open(p, encoding="utf-8", newline="") as f:
            rows = []
            for r in csv.DictReader(f):
                if not (r.get("end") or "").strip():
                    continue
                rows.append({"cycle": (r.get("cycle") or "").strip(), "start": r.get("start", "").strip(),
                             "end": r["end"].strip(), "kwh": _num(r.get("kwh")),
                             "peak_kw": _num(r.get("peak_kw")), "total_usd": _num(r.get("total_usd")),
                             "wpca": _num(r.get("wpca")), "city_tax": _num(r.get("city_tax")),
                             "franchise": _num(r.get("franchise")), "source": (r.get("source") or "").strip()})
        return sorted(rows, key=lambda r: r["end"])
    except Exception as e:
        logger.warning("Ignoring unreadable %s: %s", p, e)
        return []


def summary(bills, schedule="C", now=None) -> dict | None:
    if not bills:
        return None
    now = now or datetime.now(timezone.utc)
    out = {"bills": len(bills), "latest_cycle": bills[-1]["cycle"], "latest_end": bills[-1]["end"]}
    itemised = [b for b in bills if b["wpca"] is not None and b["city_tax"] is not None
                and b["franchise"] is not None]
    if itemised:
        b = itemised[-1]
        tax = b["city_tax"] + b["franchise"]
        out.update(rate_from_cycle=b["cycle"], wpca=b["wpca"], tax=round(tax, 4),
                   marginal_kwh=tariff.marginal_kwh(schedule, now, b["wpca"], tax),
                   schedule=schedule)
    year = [b for b in bills if b["kwh"] and b["total_usd"] is not None][-12:]
    if year:
        kwh = sum(b["kwh"] for b in year)
        usd = sum(b["total_usd"] for b in year)
        out.update(all_in_kwh=round(usd / kwh, 5), year_usd=round(usd, 2), year_kwh=round(kwh),
                   year_cycles=len(year), year_from=year[0]["start"] or year[0]["end"], year_to=year[-1]["end"])
    return out
