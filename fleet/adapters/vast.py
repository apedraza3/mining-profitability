"""Vast.ai host account: your rental machines and earnings history. Read-only.

Endpoints as used by the official CLI (github.com/vast-ai/vast-cli, vast.py):
- GET {API}/machines?owner=me -> {"machines": [{id, hostname, gpu_name, num_gpus,
  listed_gpu_cost, gpu_occupancy, reliability2, num_reports, ...}]}   ("show machines")
- GET {API}/users/me/machine-earnings?owner=me&sday=<days since epoch>&eday=<...>
  ("show earnings"; sday/eday are float days since 1970-01-01 UTC)
Header "Authorization: Bearer <key>". Use a key restricted to machine_read +
billing_read (vastai create api-key --permission_file ...): it can't list, unlist,
reprice or spend.

Vast doesn't publish the earnings response schema, so the raw response is kept (trimmed)
and parsed tolerantly: any per-day / per-machine lists of numeric *earn* fields are summed.
"""

import json
import time

from fleet import settings, store
from fleet.adapters.base import Adapter

API = "https://console.vast.ai/api/v0"
DAY_S = 86400.0
KEEP_FIELDS = ("id", "hostname", "gpu_name", "num_gpus", "listed", "listed_gpu_cost",
               "min_bid_price", "gpu_occupancy", "reliability2", "verification",
               "num_reports", "timeout", "machine_id")
RAW_LIMIT = 20000


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def earning_total(entry: dict) -> float | None:
    """Sum of the numeric fields that look like earnings (gpu/storage/bandwidth)."""
    lower = {k.lower(): v for k, v in entry.items()}
    if "total" in lower:
        return _num(lower["total"])
    vals = [_num(v) for k, v in lower.items() if "earn" in k or k in ("gpu", "sto", "bwu", "bwd")]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def rented_gpus(occupancy) -> int | None:
    """gpu_occupancy is one token per GPU; 'x' means idle in the CLI's table."""
    if not isinstance(occupancy, str) or not occupancy.strip():
        return None
    return sum(1 for tok in occupancy.split() if tok.lower() != "x")


# A renter's container holds VRAM even when it computes nothing; a miner or idle GPU doesn't
BUSY_MEM_FRACTION = 0.2


def parse_public_machines(raw: str) -> list[dict]:
    """"atp-gpu04=158441:1.00:1" -> [{name, id, price_gpu_hr, gpus}]"""
    out = []
    for item in (raw or "").split(","):
        name, _, rest = item.strip().partition("=")
        parts = rest.split(":")
        if not name or not parts[0].strip().isdigit():
            continue
        out.append({"name": name.strip(), "id": int(parts[0]),
                    "price_gpu_hr": _num(parts[1]) if len(parts) > 1 else None,
                    "gpus": int(parts[2]) if len(parts) > 2 and parts[2].strip().isdigit() else 1})
    return out


def gpu_memory_busy(temps: dict | None) -> bool | None:
    """True if any GPU has more than BUSY_MEM_FRACTION of its memory in use; None if unknown."""
    used = (temps or {}).get("mem_used_mib") or []
    total = (temps or {}).get("mem_total_mib") or []
    pairs = [(u, t) for u, t in zip(used, total) if u is not None and t]
    if not pairs:
        return None
    return any(u / t > BUSY_MEM_FRACTION for u, t in pairs)


def classify_public(listed: bool, busy: bool | None, free_gpus: int | None = None,
                    total_gpus: int | None = None) -> tuple[str, bool | None, bool]:
    """(status, running, rented) for a machine watched without an API key.
    Listed = rentable in Vast's public search now. Not listed = a renter has every card,
    whether the cards are busy or still idle.
    Listed with fewer GPUs on offer than the machine has = the missing ones are rented."""
    if listed:
        if free_gpus is not None and total_gpus and 0 < free_gpus < total_gpus:
            return (f"{total_gpus - free_gpus}/{total_gpus} GPUs rented "
                    "(inferred: the rest are still on the Vast market)"), True, True
        return "listed and not rented", True, False
    if busy:
        return "rented (inferred: off the Vast market, GPU memory in use)", True, True
    if busy is False:
        # The cards answer and nothing runs on them. An unrented rig would be running its
        # idle job, so a renter holds it and is not using it yet. (A listing that was taken
        # down while the idle job is stopped looks the same.)
        return ("rented with cards idle (inferred: off the Vast market and the idle job is not "
                "running, so a renter holds it)"), True, True
    return "off the Vast market (no GPU data to tell rented from offline)", None, False


def steady_free(raw: int, prev_raw: int | None, prev_used: int | None) -> int:
    """Free-card count to act on. The public search flickers: between two rentals a card
    shows as free for one reading. More rented cards count at once; fewer rented cards
    (more free) only when two readings in a row say so."""
    if prev_used is None or raw <= prev_used:
        return raw
    if prev_raw is not None and prev_raw > prev_used:
        return raw
    return prev_used


class VastAdapter(Adapter):
    name = "vast"
    interval_s = 300

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._free_raw: dict[int, int] = {}
        self._free_used: dict[int, int] = {}

    def is_configured(self) -> bool:
        return bool(settings.VAST_API_KEY or settings.VAST_PUBLIC_MACHINES)

    def _free_gpus(self, machine_id: int) -> int:
        """GPUs rentable in the public offer search (no key), both verification states.
        Offers overlap (1, 2 and 4 GPU bundles of the same cards), so count distinct GPU ids."""
        ids, largest = set(), 0
        for verified in (False, True):
            q = {"machine_id": {"eq": machine_id}, "rentable": {"eq": True},
                 "verified": {"eq": verified}}
            offers = (self.get_json(f"{API}/bundles/", params={"q": json.dumps(q)}) or {}).get("offers")
            for offer in offers or []:
                ids.update(offer.get("gpu_ids") or [])
                largest = max(largest, int(offer.get("num_gpus") or 1))
        return len(ids) or largest

    def poll_public(self) -> dict:
        machines = []
        for m in parse_public_machines(settings.VAST_PUBLIC_MACHINES):
            raw = self._free_gpus(m["id"])
            free = steady_free(raw, self._free_raw.get(m["id"]), self._free_used.get(m["id"]))
            self._free_raw[m["id"]], self._free_used[m["id"]] = raw, free
            listed = free > 0
            busy = gpu_memory_busy(store.read_account(f"gputemps:{m['name']}"))
            status, running, rented = classify_public(listed, busy, free, m["gpus"])
            rented_count = (m["gpus"] - free if listed else m["gpus"]) if rented else 0
            est = m["price_gpu_hr"] * rented_count * 24 if rented and m["price_gpu_hr"] else None
            machines.append({
                "machine_key": f"vast:{m['id']}", "source": self.name, "name": m["name"],
                "kind": "rental_server", "location": None, "running": running, "status": status,
                "extra": {"id": m["id"], "listed": listed, "gpu_memory_busy": busy,
                          "price_gpu_hr": m["price_gpu_hr"], "num_gpus": m["gpus"],
                          "rented_gpus": rented_count,
                          "est_usd_day": est, "mode": "public (no API key)"},
            })
        return {"machines": machines, "accounts": {}}

    def _get(self, path, params):
        return self.get_json(f"{API}{path}", params=params,
                             headers={"Authorization": f"Bearer {settings.VAST_API_KEY}"})

    def poll(self) -> dict:
        if not settings.VAST_API_KEY:
            return self.poll_public()
        machines_raw = (self._get("/machines", {"owner": "me"}) or {}).get("machines") or []
        today = time.time() / DAY_S
        earnings = self._get("/users/me/machine-earnings",
                             {"owner": "me", "sday": today - 7, "eday": today})

        machines = []
        for m in machines_raw:
            name = m.get("hostname") or f"vast-{m.get('id')}"
            rented = rented_gpus(m.get("gpu_occupancy"))
            total = m.get("num_gpus")
            status = ("not rented" if rented == 0 else
                      f"{rented}/{total} GPUs rented" if rented is not None else "listed")
            machines.append({
                "machine_key": f"vast:{m.get('id')}",
                "source": self.name,
                "name": name,
                "kind": "rental_server",
                "location": None,           # the view takes it from inventory when matched
                "running": None,
                "status": status,
                "extra": {k: m.get(k) for k in KEEP_FIELDS if k in m} | {"rented_gpus": rented},
            })

        per_day, per_machine = [], {}
        if isinstance(earnings, dict):
            for key, val in earnings.items():
                if not isinstance(val, list):
                    continue
                for entry in val:
                    if not isinstance(entry, dict):
                        continue
                    amount = earning_total(entry)
                    if amount is None:
                        continue
                    mid = entry.get("machine_id") or entry.get("machid")
                    if mid is not None and "machine" in key.lower():
                        per_machine[str(mid)] = per_machine.get(str(mid), 0) + amount
                    elif "day" in key.lower():
                        per_day.append({"day": entry.get("day"), "usd": amount})
        raw = json.dumps(earnings)[:RAW_LIMIT]
        accounts = {"vast:earnings": {
            "window_days": 7,
            "last_7d_usd": round(sum(d["usd"] for d in per_day), 2) if per_day else None,
            "per_day": per_day[-14:],
            "per_machine_7d_usd": per_machine,
            "raw": raw,
            "note": "Parsed from Vast's undocumented earnings response; check raw if a total is missing.",
        }}
        return {"machines": machines, "accounts": accounts}
