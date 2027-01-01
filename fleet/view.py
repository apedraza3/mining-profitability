"""Build the "fleet now" view from telemetry.db plus the inventory. Makes no outbound calls.

Every money figure says where it came from:
- expected revenue: pool-side hashrate x PowerPool's published pay rate for the algorithm
- watts: measured/reported by a source, else inventory nameplate ("estimated")
- power cost: home = marginal rate (energy + WPCA + tax); hosted = location rate
- demand share (home only): kW x demand rate incl. tax / 30.4 days, shown separately
"""

import json
import logging
import re
from datetime import datetime, timezone

from fleet import bills, settings, store, tariff
from fleet.adapters import all_adapters
from fleet.units import to_hs

# Device sources describe the machine itself; pool sources describe its hashing
DEVICE_PRIORITY = ("lan", "foreman", "clore", "vast")
# GPU rental marketplaces: one row per listed server, keyed by source (not merged by name)
RENTAL_SOURCES = ("clore", "vast")
# Clore host fees (no PoH / MFP discounts): base on every order, extra on BTC/USD orders
CLORE_BASE_FEE = 0.05
CLORE_EXTRA_FEE = 0.15
POOL_SOURCES = ("powerpool", "kryptex")
KRYPTEX_COIN_ALGO = {"btc": "sha256", "ltc": "scrypt", "doge": "scrypt", "kas": "kheavyhash"}
DAYS_PER_MONTH = 30.4
# Inventory "lifecycle": machines the owner has parked on purpose. Off is expected, so no
# down/rental alerts and no "assumed off" warning; they stay on record for the books.
# A row no source has refreshed for this long, and that matches nothing in the inventory, is a
# leftover (an old worker or server name): it is left out of the page.
GHOST_AFTER_S = 7 * 86400
# A machine whose every source has been quiet this long is "unknown", not "running": its
# last-known income stops counting until data comes back.
LOST_AFTER_S = 3600
# The pool should credit about what the miner says it is hashing. Below this share
# (held 30 minutes by the alert) something is sending the work elsewhere.
POOL_SHARE_MIN = 0.5
PARKED_LIFECYCLES = {"offline": "intentionally offline", "for_sale": "for sale",
                     "sold": "sold", "retired": "retired"}


def parked_label(inv: dict | None) -> str | None:
    """Why this inventory machine is off on purpose, or None if it should be running."""
    if not inv:
        return None
    lifecycle = (inv.get("lifecycle") or "active").lower()
    if lifecycle in PARKED_LIFECYCLES:
        return PARKED_LIFECYCLES[lifecycle]
    if inv.get("status") == "inactive":
        return "marked inactive"
    return None


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().replace("+", "plus"))


def norm_algo(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _best_per_source(members: list[dict], intervals: dict) -> list[dict]:
    """Keep one member per source: fresh before stale, running before not, then the highest
    hashrate. Order of first appearance per source is kept."""
    def score(m):
        age = _age_s(m.get("fetched_at"))
        fresh = age is not None and age <= 3 * intervals.get(m["source"], 300)
        return (fresh, m.get("running") is True, m.get("hashrate_hs") or 0)
    best: dict[str, dict] = {}
    for m in members:
        cur = best.get(m["source"])
        if cur is None or score(m) > score(cur):
            best[m["source"]] = m
    return list(best.values())


def _merge_workers(members: list[dict], intervals: dict, name: str) -> list[dict]:
    """One machine reporting as several pool workers (inventory alias "prefix*"): per
    source, add up the fresh, running workers on the same coin into one member. A source
    with no fresh running worker is left for _best_per_source. Everything gets the
    inventory name so the row, alerts and PDU circuits use one name."""
    out, by_source = [], {}
    for m in members:
        by_source.setdefault(m["source"], []).append(m)
    for source, group in by_source.items():
        live = [m for m in group if m.get("running") is True and m.get("hashrate_hs")
                and (_age_s(m.get("fetched_at")) or 1e12) <= 3 * intervals.get(source, 300)]
        if live:
            best = max(live, key=lambda m: m["hashrate_hs"])
            live = [m for m in live if m.get("algorithm") == best.get("algorithm")]
            out.append({**best, "name": name, "hashrate_hs": sum(m["hashrate_hs"] for m in live),
                        "extra": {**(best.get("extra") or {}), "workers": [
                            {"name": m["name"], "hashrate_hs": m["hashrate_hs"]} for m in live]}})
        else:
            out.extend({**m, "name": name} for m in group)
    return out


def _age_s(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except ValueError:
        return None


def _intervals() -> dict:
    return {a.name: a.interval_s for a in all_adapters()}


def source_health(sources: list[dict]) -> list[dict]:
    intervals = _intervals()
    out = []
    for s in sources:
        if not s["configured"]:
            state = "not configured"
        elif s["consecutive_failures"]:
            state = "error"
        else:
            age = _age_s(s.get("last_success"))
            limit = 3 * intervals.get(s["source"], 300)
            state = "ok" if age is not None and age <= limit else "stale"
        out.append({**s, "state": state})
    return out


def _inventory_index(inventory_miners, inventory_locations):
    locations = {l.get("id"): l for l in inventory_locations or []}
    index = {}
    for m in inventory_miners or []:
        loc = locations.get(m.get("location_id"), {})
        entry = {**m, "_location": loc, "_prefixes": []}
        index[norm(m.get("name"))] = entry
        if m.get("powerpool_worker_key"):
            index[norm(m["powerpool_worker_key"])] = entry
        # Other names the same machine reports under (e.g. its Clore server name when the
        # rig switches between mining and renting). "atp-v100-*" is a prefix: one machine
        # whose pool workers are named per GPU/container (the names change on restart).
        for alias in m.get("aliases") or []:
            if str(alias).endswith("*"):
                if norm(alias):
                    entry["_prefixes"].append(norm(alias))
            else:
                index[norm(alias)] = entry
    return index


def _match_inventory(index: dict, name: str):
    """Find the inventory entry for a source's machine name.

    Mirrors PowerPoolService.match_worker_to_miner so /fleet and the main dashboard
    agree (e.g. worker "S21Hosted1" -> inventory "S21Hosted"): exact normalized name or
    powerpool_worker_key first, then containment when the shorter name is >= 70% of
    the longer one.
    """
    key = norm(name)
    if not key:
        return None
    if key in index:
        return index[key]
    for entry in index.values():
        if any(key.startswith(p) for p in entry.get("_prefixes") or []):
            return entry
    for inv_key, entry in index.items():
        shorter, longer = sorted([key, inv_key], key=len)
        if shorter and len(shorter) / len(longer) >= 0.7 and shorter in longer:
            return entry
    return None


def _inventory_only_rows(inventory_miners, inventory_locations, matched_ids, rates, btc_usd,
                         home_rate, demand_rate) -> list[dict]:
    """Active inventory machines that no live source reports (e.g. the CircleHash S21+ Hyd,
    which mines to CircleHash's own AntPool account). Shown with clearly labelled estimates
    instead of silently disappearing from the totals."""
    locations = {l.get("id"): l for l in inventory_locations or []}
    out = []
    for inv in inventory_miners or []:
        if (inv.get("id") in matched_ids or (inv.get("status") or "active") != "active"
                or parked_label(inv)):
            continue
        loc = locations.get(inv.get("location_id"), {})
        location = loc.get("name")
        is_home = (location or "").lower() == "home"
        qty = inv.get("quantity") or 1
        algorithm = norm_algo(inv.get("algorithm"))
        hs = to_hs(inv.get("hashrate"), inv.get("hashrate_unit") or "")
        hashrate = hs * qty if hs is not None else None
        watts = float(inv["wattage"]) * qty if inv.get("wattage") else None
        rate = home_rate if is_home else loc.get("electricity_cost_kwh")

        expected_usd, expected_basis = None, "no live source and no pay rate for this algorithm"
        rate_info = rates.get(algorithm)
        if hashrate and rate_info and btc_usd:
            expected_usd = hashrate * rate_info["btc_per_hs_day"] * btc_usd
            expected_basis = ("ESTIMATE, no live source: inventory rated hashrate x PowerPool "
                              f"{rate_info['units']} pay rate (check the host's own dashboard)")
        power_usd = watts / 1000 * 24 * rate if watts is not None and rate is not None else None
        demand_usd = (watts / 1000 * demand_rate / DAYS_PER_MONTH
                      if is_home and watts and demand_rate else None)
        net_marginal = (expected_usd - power_usd
                        if expected_usd is not None and power_usd is not None else None)
        out.append({
            "name": inv.get("name"),
            "sources": ["inventory"],
            "kind": "asic",
            "location": location,
            "model": inv.get("model"),
            "in_inventory": True,
            "running": None,
            "status": "no live source",
            "algorithm": algorithm,
            "hashrate_hs": hashrate,
            "device_hashrate_hs": None,
            "watts": watts,
            "watts_quality": "estimated (nameplate)" if watts is not None else None,
            "rate_kwh": rate,
            "expected_usd_day": expected_usd,
            "expected_basis": expected_basis,
            "power_usd_day": power_usd,
            "demand_usd_day": demand_usd,
            "net_marginal_usd_day": net_marginal,
            "net_loaded_usd_day": (net_marginal - (demand_usd or 0)
                                   if net_marginal is not None else None),
            "stale_sources": [],
            "observed_at": None,
            "detail": {"inventory": {"notes": inv.get("notes")}},
        })
    return out


# Emporia readings older than this are not used for allocation
MEASURED_MAX_AGE_S = 15 * 60
# Allocate measured watts across estimated machines only when the estimate is this close
ALLOCATE_TOLERANCE = 0.15


def _apply_costs(row, watts, quality, rate, demand_rate, is_home):
    row["watts"], row["watts_quality"] = watts, quality
    row["power_usd_day"] = watts / 1000 * 24 * rate if watts is not None and rate is not None else None
    row["demand_usd_day"] = (watts / 1000 * demand_rate / DAYS_PER_MONTH
                             if is_home and watts and demand_rate else None)
    exp, pwr = row.get("expected_usd_day"), row["power_usd_day"]
    row["net_marginal_usd_day"] = exp - pwr if exp is not None and pwr is not None else None
    row["net_loaded_usd_day"] = (row["net_marginal_usd_day"] - (row["demand_usd_day"] or 0)
                                 if row["net_marginal_usd_day"] is not None else None)


logger = logging.getLogger(__name__)


def load_overheads() -> dict:
    """Owner-declared support loads on the metered circuits (see settings.FLEET_OVERHEADS)."""
    try:
        with open(settings.FLEET_OVERHEADS, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable %s: %s", settings.FLEET_OVERHEADS, e)
        return {}


def _charge_overhead(rows, overhead_row, serves):
    """Split a support load's cost across the machines it exists for (by their watts),
    so e.g. the immersion tank's pump and dry cooler show up in the Z15's own net."""
    wanted = {norm(n) for n in serves or []}
    served = [r for r in rows if norm(r["name"]) in wanted and r.get("kind") != "overhead"]
    if not served:
        return []
    cost = (overhead_row["power_usd_day"] or 0) + (overhead_row["demand_usd_day"] or 0)
    total_w = sum(r["watts"] or 0 for r in served)
    for r in served:
        share = (r["watts"] or 0) / total_w if total_w else 1 / len(served)
        r["overhead_usd_day"] = cost * share
        r["overhead_label"] = overhead_row["name"]
        r["net_incl_overhead_usd_day"] = (r["net_loaded_usd_day"] - r["overhead_usd_day"]
                                          if r.get("net_loaded_usd_day") is not None else None)
    return [r["name"] for r in served]


# PDU readings older than this are not used as machine watts
PDU_MAX_AGE_S = 5 * 60


def pdu_circuit_readings(pdu_accounts) -> dict:
    """{"<pdu>:<branch>": {"watts", "unit", "fresh"}} from the pdu:* accounts.

    "<pdu>:total" is the whole PDU. Branches without a watts column (Chatsworth
    CPI-UNITY, APC banks) are VA; server PSUs run at PF ~0.99, so VA is used as W
    and the quality label says so.
    """
    out = {}
    for a in pdu_accounts:
        d = a.get("data") or {}
        name = d.get("name")
        if not name or d.get("error"):
            continue
        age = _age_s(a.get("fetched_at"))
        fresh = age is not None and age <= PDU_MAX_AGE_S
        total_unit = "VA" if "VA" in (d.get("power_kind") or "") else "W"
        if d.get("total_w") is not None:
            out[f"{name}:total"] = {"watts": float(d["total_w"]), "unit": total_unit, "fresh": fresh}
        for b in d.get("branches") or []:
            if b.get("watts") is not None:
                out[f"{name}:{b['branch']}"] = {"watts": float(b["watts"]), "unit": "W", "fresh": fresh}
            elif b.get("va") is not None:
                out[f"{name}:{b['branch']}"] = {"watts": float(b["va"]), "unit": "VA", "fresh": fresh}
    return out


def basement_power_total(pdu_accounts, home_rate=None, all_in_rate=None) -> dict | None:
    """Whole basement crypto power = sum of every PDU's total (the owner: the PDUs carry the
    entire crypto business). PDUs with an error or a stale reading are listed as missing,
    so a partial sum is never shown as the whole."""
    if not pdu_accounts:
        return None
    total, counted, missing, va = 0.0, [], [], False
    for a in pdu_accounts:
        d = a.get("data") or {}
        name = d.get("name") or a.get("account_key", "").split(":", 1)[-1]
        age = _age_s(a.get("fetched_at"))
        if d.get("error") or d.get("total_w") is None or age is None or age > PDU_MAX_AGE_S:
            missing.append(name)
            continue
        total += float(d["total_w"])
        counted.append(name)
        va = va or "VA" in (d.get("power_kind") or "")
    out = {"total_w": round(total) if counted else None, "unit": "VA" if va else "W",
           "pdus": counted, "missing": missing, "usd_day": None, "all_in_usd_day": None}
    if counted and home_rate:
        out["usd_day"] = round(total / 1000 * 24 * home_rate, 2)
    if counted and all_in_rate:
        out["all_in_usd_day"] = round(total / 1000 * 24 * all_in_rate, 2)
    return out


def emporia_circuit_readings(realtime) -> dict:
    """{"emporia:<circuit name>": reading} for Emporia branch CTs inside the sub-panel
    (channel 0 is the sub-panel mains, which the reconciliation already uses)."""
    if not realtime:
        return {}
    age = _age_s(realtime.get("measured_at"))
    fresh = age is not None and age <= MEASURED_MAX_AGE_S
    out = {}
    for c in realtime.get("circuits") or []:
        if str(c.get("channel")) in ("0", "None") or c.get("watts") is None or not c.get("name"):
            continue
        out[f"emporia:{c['name']}"] = {"watts": float(c["watts"]), "unit": "W", "fresh": fresh}
    return out


def _circuit_key(raw: str) -> str:
    return norm(raw.split(":", 1)[0]) + ":" + norm(raw.split(":", 1)[1]) if ":" in (raw or "") else norm(raw)


def _find_circuit(readings: dict, wanted: str):
    target = _circuit_key(wanted)
    for key, value in readings.items():
        if _circuit_key(key) == target:
            return key, value
    return None, None


def _rented_fraction(row) -> float:
    """Share of a rental row's cards that a renter has: from the card counts when known."""
    for extra in (row.get("detail") or {}).values():
        if isinstance(extra, dict) and extra.get("num_gpus") and isinstance(extra.get("rented_gpus"), (int, float)):
            return max(0.0, min(1.0, extra["rented_gpus"] / extra["num_gpus"]))
    status = (row.get("status") or "").lower()
    return 1.0 if "rented" in status and "not rented" not in status else 0.0


def _row_share(row, mates) -> float:
    """How much of one rig's power this row carries when the rig has several rows: the
    rental row takes the rented cards' share, the mining row the rest."""
    if len(mates) == 1:
        return 1.0
    rental = [m for m in mates if m.get("kind") == "rental_server"]
    others = [m for m in mates if m.get("kind") != "rental_server"]
    if not rental or not others:
        return 1 / len(mates)
    rented = _rented_fraction(rental[0])
    if row.get("kind") == "rental_server":
        return rented / len(rental)
    return (1 - rented) / len(others)


# Wall power of a GPU rig from what its cards report: the cards' own watts, the power
# supply's loss on top, plus the board, CPU, fans and drives.
CARD_POWER_MAX_AGE_S = 900
PSU_LOSS_FACTOR = 1.06
HOST_BASE_W = 160.0


def rig_draw_estimates(accounts, host_base_w=None) -> dict[str, float]:
    """{normalised rig name: estimated wall watts} for rigs whose cards report their power
    (gputemps:<name>, fresh). host_base_w overrides the board allowance per rig."""
    base = {norm(k): v for k, v in (host_base_w or {}).items() if isinstance(v, (int, float))}
    out = {}
    for a in accounts or []:
        if not a.get("account_key", "").startswith("gputemps:"):
            continue
        d = a.get("data") or {}
        watts = [w for w in d.get("power_w") or [] if isinstance(w, (int, float))]
        age = _age_s(a.get("fetched_at"))
        if d.get("error") or not watts or age is None or age > CARD_POWER_MAX_AGE_S:
            continue
        name = norm(d.get("name") or a["account_key"].split(":", 1)[1])
        out[name] = sum(watts) * PSU_LOSS_FACTOR + base.get(name, HOST_BASE_W)
    return out


def apply_pdu_circuits(rows, readings, circuits, home_rate, demand_rate, draw_estimates=None) -> list[dict]:
    """Replace nameplate watts with PDU-measured watts for machines on a mapped circuit.

    ``circuits`` comes from fleet_overheads.json: {"apc:Bank 1": ["Z11-1", "Z11-2"]}.
    A circuit's reading is split across its running machines by their current watts
    (nameplate), or equally when none are known. Machines reported off keep 0 W; if
    the circuit still draws power, that's listed as unassigned on the circuit.
    """
    info = []
    for circuit, names in (circuits or {}).items():
        if not isinstance(names, list):
            continue
        key, reading = _find_circuit(readings, circuit)
        entry = {"circuit": circuit, "machines": names, "watts": None, "unit": None,
                 "applied_to": [], "unassigned_w": 0, "state": "no reading"}
        info.append(entry)
        if not reading:
            continue
        entry.update(watts=round(reading["watts"]), unit=reading["unit"])
        if not reading["fresh"]:
            entry["state"] = "stale"
            continue
        wanted = {norm(n) for n in names}
        members = [r for r in rows if norm(r["name"]) in wanted
                   and r.get("kind") not in ("overhead", "unattributed", "non_mining")]
        drawing = [r for r in members if r.get("running") is not False]
        if not drawing:
            entry["state"] = "no running machine"
            entry["unassigned_w"] = round(reading["watts"])
            continue
        # A rig that is both rented and mining has two rows; it still draws its power once.
        by_machine: dict[str, list] = {}
        for r in drawing:
            by_machine.setdefault(norm(r["name"]), []).append(r)
        # A rig whose cards report their power is weighed by that (it follows the real
        # load, e.g. rented but idle); the others by their rated watts.
        estimates = draw_estimates or {}
        weights = {n: estimates.get(n) or max(r["watts"] or 0 for r in rs)
                   for n, rs in by_machine.items()}
        by_cards = any(n in estimates for n in by_machine)
        basis = sum(weights.values())
        for r in drawing:
            mates = by_machine[norm(r["name"])]
            share = weights[norm(r["name"])] / basis if basis else 1 / len(by_machine)
            share *= _row_share(r, mates)
            quality = f"measured (PDU {key}" + (", VA" if reading["unit"] == "VA" else "") + \
                      ((", split by card power" if by_cards else ", split by nameplate")
                       if len(by_machine) > 1 else "") + \
                      (", shared with this rig's other row by rented cards" if len(mates) > 1 else "") + ")"
            rate = r.get("rate_kwh")
            if rate is None and (r.get("location") or "").lower() == "home":
                rate = home_rate
            _apply_costs(r, reading["watts"] * share, quality, rate, demand_rate,
                         (r.get("location") or "").lower() == "home")
            entry["applied_to"].append(r["name"])
        entry["state"] = "applied"
    return info


def reconcile_home_power(rows, realtime, home_rate, demand_rate, overheads=None, readings=None):
    """Compare Emporia's measured crypto-circuit watts with the home machines we know.

    - within +/-15%: scale the estimated (nameplate) home machines so the total matches
      the meter; they become "allocated (Emporia crypto circuits)".
    - meter higher by more than 15%: leave machines as estimated and add one
      "Unattributed home mining power" row carrying the gap's cost, so net matches the bill.
    - meter lower: report only (some machines may be on unmonitored circuits).
    Returns the summary block; mutates and may append to rows.
    """
    # Every home machine on the metered sub-panel counts, rental servers included (the Clore
    # G481 is on it). Machines listed in fleet_overheads.json "off_meter" are on other circuits.
    off_meter = {norm(n) for n in (overheads or {}).get("off_meter") or []}
    home = [r for r in rows if (r.get("location") or "").lower() == "home"
            and r.get("kind") not in ("overhead", "unattributed", "non_mining")
            and norm(r["name"]) not in off_meter]
    accounted = sum(r["watts"] or 0 for r in home)
    info = {"measured_w": None, "accounted_w": round(accounted), "gap_w": None,
            "measured_at": None, "mode": "no meter",
            # Pool says these aren't hashing, so they're counted at 0 W. If they're still
            # powered on, their draw is inside the gap (and earning nothing).
            # Machines the owner marked inactive in inventory are known to be off.
            "assumed_off": [r["name"] for r in home if r.get("watts_quality") == "assumed off"
                            and not r.get("parked")]}
    if not realtime or realtime.get("crypto_mining_w") is None:
        return info
    age = _age_s(realtime.get("measured_at"))
    measured = float(realtime["crypto_mining_w"])
    info.update(measured_w=round(measured), measured_at=realtime.get("measured_at"),
                circuits=realtime.get("circuits") or [])
    if age is None or age > MEASURED_MAX_AGE_S:
        info["mode"] = "meter stale"
        return info
    gap = measured - accounted
    info["gap_w"] = round(gap)

    declared = (overheads or {}).get("home") or []
    loads = [declared] if isinstance(declared, dict) else [l for l in declared if isinstance(l, dict)]
    loads = [l for l in loads if l.get("label")]
    # A load with "pdu": "chatsworth:CB1" uses that circuit's reading instead of taking
    # a share of the gap. Measured loads are subtracted first, so the gap left for the
    # unmeasured ones (and for "unexplained") is as small as possible.
    for load in loads:
        load.pop("_measured", None)
        source = load.get("circuit") or load.get("pdu")   # "emporia:C6 Immersion" or "chatsworth:CB1"
        if source and readings:
            key, reading = _find_circuit(readings, source)
            if reading and reading["fresh"]:
                load["_measured"] = (key, reading)
    loads.sort(key=lambda l: "_measured" not in l)
    estimated = [r for r in home if r["watts"] and str(r.get("watts_quality") or "").startswith("estimated")]
    est_sum = sum(r["watts"] for r in estimated)
    fixed = accounted - est_sum
    def support_row(name, kind, status, basis, watts, quality):
        row = {
            "name": name, "sources": ["emporia"], "kind": kind, "location": "home",
            "model": None, "in_inventory": False, "running": None, "status": status,
            "algorithm": None, "hashrate_hs": None, "device_hashrate_hs": None,
            "rate_kwh": home_rate, "expected_usd_day": None, "expected_basis": basis,
            "stale_sources": [], "observed_at": realtime.get("measured_at"), "detail": {},
        }
        _apply_costs(row, watts, quality, home_rate, demand_rate, True)
        # Its net is just its cost: nothing earns from it
        if row["power_usd_day"] is not None:
            row["net_marginal_usd_day"] = -row["power_usd_day"]
            row["net_loaded_usd_day"] = -(row["power_usd_day"] + (row["demand_usd_day"] or 0))
        rows.append(row)
        return row

    unattributed_basis = ("Emporia crypto circuits minus every known home machine. Usually a "
                          "machine that is powered but not hashing, one not in inventory, or "
                          "miners drawing more than their nameplate watts.")
    if loads and (gap > 0 or any("_measured" in l for l in loads)):
        # Declared loads take the gap in order, each up to its rated maximum (max_w; no
        # max = whatever is left). Mining support loads (cooling) are charged to the
        # machines they serve; "mining": false loads (server, workshop) are shown but kept
        # out of the mining totals. Anything left over stays unattributed. Allocation
        # across nameplate estimates is skipped: it would spread these watts over miners.
        remaining = gap
        info.update(mode="overhead", loads=[])
        for load in loads:
            measured_load = load.get("_measured")
            if remaining <= 0 and not measured_load:
                break
            max_w = load.get("max_w")
            is_mining = load.get("mining", True) is not False
            if measured_load:
                key, reading = measured_load
                w = reading["watts"]
                quality = f"measured (PDU {key}" + (", VA" if reading["unit"] == "VA" else "") + ")"
                status = "measured (PDU)" if is_mining else "not mining"
                basis = (f"Measured on PDU circuit {key}."
                         + (" " + load["note"] if load.get("note") else "")
                         + ("" if is_mining else " Not mining: excluded from the mining totals."))
            else:
                w = min(remaining, float(max_w)) if max_w else remaining
                quality = ("measured (Emporia) minus miners"
                           + (", capped at rated max" if max_w and w >= float(max_w) else ""))
                status = "measured (meter minus miners)" if is_mining else "not mining"
                basis = ("Emporia crypto circuits minus every known home miner"
                         + (" and the loads above it" if info["loads"] else "") + "."
                         + (f" Capped at its rated max of {float(max_w):.0f} W." if max_w else
                            " Takes whatever is left, so it also absorbs any error in the miners' nameplate watts.")
                         + (" " + load["note"] if load.get("note") else "")
                         + ("" if is_mining else " Not mining: excluded from the mining totals."))
            remaining -= w
            row = support_row(load["label"], "overhead" if is_mining else "non_mining",
                              status, basis, w, quality)
            if is_mining:
                row["serves"] = _charge_overhead(rows, row, load.get("serves"))
                info.setdefault("overhead_label", load["label"])
                info.setdefault("overhead_w", round(w))
            else:
                row["net_marginal_usd_day"] = row["net_loaded_usd_day"] = None
                info["non_mining_w"] = info.get("non_mining_w", 0) + round(w)
            info["loads"].append({"label": load["label"], "watts": round(w), "mining": is_mining,
                                  "measured": bool(measured_load)})
            load.pop("_measured", None)
        info["unattributed_w"] = round(max(remaining, 0))
        if remaining > 50:
            support_row("Unattributed home mining power", "unattributed", "measured, no machine",
                        unattributed_basis + " This is what's left after the declared loads.",
                        remaining, "measured (Emporia) minus known")
    elif measured > 0 and abs(gap) / measured <= ALLOCATE_TOLERANCE and est_sum > 0 and measured > fixed:
        factor = (measured - fixed) / est_sum
        for r in estimated:
            _apply_costs(r, r["watts"] * factor, "allocated (Emporia crypto circuits)",
                         r.get("rate_kwh"), demand_rate, True)
        info["mode"] = "allocated"
        info["gap_w"] = 0
    elif gap > 0:
        support_row("Unattributed home mining power", "unattributed", "measured, no machine",
                    unattributed_basis, gap, "measured (Emporia) minus known")
        info["mode"] = "unattributed gap"
    else:
        info["mode"] = "meter below estimates"
    return info


def solar_summary(realtime, home_power, home_rate) -> dict | None:
    """Solar as the electricity dashboard sees it, and mining's share of its value.

    CORE nets kWh monthly at the retail rate (Sep bill: 5,928 used - 25 exported = 5,903
    billed), so solar doesn't change what the next mining kWh costs: every kWh still
    displaces a retail kWh. Fleet costs therefore stay at the marginal rate, and solar is
    shown as a separate credit: mining's share of house use x the solar it offset over the
    last 24 h x the marginal rate. Same proportional method as the Solar page.
    """
    if not realtime:
        return None
    out = {"solar_w": realtime.get("solar_w"), "house_w": realtime.get("house_w"),
           "net_grid_w": realtime.get("net_grid_w")}
    day = realtime.get("last24h") or {}
    if not day.get("house_kwh"):
        return out
    meter_w = home_power.get("measured_w") or 0
    non_mining_w = home_power.get("non_mining_w") or 0
    mining_fraction = (meter_w - non_mining_w) / meter_w if meter_w else 1.0
    mining_kwh = (day.get("crypto_kwh") or 0) * mining_fraction
    share = min(mining_kwh / day["house_kwh"], 1.0)
    offset_kwh = min(day.get("solar_kwh") or 0, day["house_kwh"])
    out.update(
        hours=day.get("hours"), solar_kwh_24h=day.get("solar_kwh"), house_kwh_24h=day["house_kwh"],
        mining_kwh_24h=round(mining_kwh, 1), mining_share=round(share, 3),
        mining_solar_credit_usd_day=(round(offset_kwh * share * home_rate, 2) if home_rate else None),
    )
    return out


# Warn when the projected clock-hour average comes within this of the month's peak
DEMAND_MARGIN_KW = 0.5


def demand_status(peak_kw, now_w, hour_points, now=None, margin_kw=DEMAND_MARGIN_KW):
    """CORE bills the month's highest clock-hour average grid import. Project the current
    hour from its 5-minute snapshots so far plus the live reading (assumed to hold for the
    rest of the hour) and compare with the month's peak so far."""
    now = now or datetime.now(timezone.utc)
    minutes = now.minute + now.second / 60
    seen = [p["net_grid_w"] for p in hour_points if isinstance(p.get("net_grid_w"), (int, float))]
    if now_w is None and not seen:
        return None
    so_far_w = sum(seen) / len(seen) if seen else now_w
    live_w = now_w if now_w is not None else so_far_w
    projected_w = (so_far_w * minutes + live_w * (60 - minutes)) / 60
    out = {"hour_avg_kw": round(so_far_w / 1000, 2), "live_kw": round(live_w / 1000, 2),
           "projected_kw": round(projected_w / 1000, 2), "minutes_into_hour": round(minutes),
           "peak_kw": peak_kw}
    if peak_kw:
        headroom = peak_kw - projected_w / 1000
        out["headroom_kw"] = round(headroom, 2)
        out["status"] = "over" if headroom < 0 else "close" if headroom < margin_kw else "ok"
    return out


def tariff_summary(period: dict | None) -> dict | None:
    """Rate-plan comparison for the current billing period (see fleet/tariff.py)."""
    if not period or not period.get("hours"):
        return None
    try:
        return tariff.summarize(settings.CORE_SCHEDULE, period["hours"], period.get("period_start_utc"),
                                period.get("hours_in_period"), period.get("wpca") or 0,
                                period.get("tax") or 0, peak_floor_kw=period.get("house_peak_kw"))
    except Exception as e:  # never let a rate-table problem break the page
        logger.warning("Tariff summary failed: %s", e)
        return None


def _demand_block(elec, realtime, demand_rate, tariff_info=None):
    """Watch every peak the current plan bills right now: the any-hour peak, and on CT/A the
    4-8 PM peak during that window (it is usually lower, so it is the one to protect)."""
    hour_start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0).isoformat()
    points = store.read_snapshots(hour_start)
    now_w = (realtime or {}).get("net_grid_w")
    tax = 1 + ((tariff_info or {}).get("tax") or 0)
    watched = [b for b in (tariff_info or {}).get("billed_peaks_now") or [] if b.get("peak_kw") is not None]
    if not watched:
        watched = [{"which": "any", "peak_kw": elec.get("house_peak_kw"), "rate": None}]
    best = None
    for b in watched:
        st = demand_status(b["peak_kw"], now_w, points)
        if st is None:
            return None
        st["which_peak"] = b["which"]
        st["demand_rate_kw_month"] = round(b["rate"] * tax, 2) if b.get("rate") else demand_rate
        if best is None or st.get("headroom_kw", 1e9) < best.get("headroom_kw", 1e9):
            best = st
    best["peak_basis"] = elec.get("peak_basis")
    best["bill"] = elec.get("bill")
    best["schedule"] = (tariff_info or {}).get("schedule")
    return best


def _quality_flags(rows):
    """Plain yes/no and one-word answers to "how far can this figure be trusted", so other
    programs (the home assistant) need not parse the wording of watts_quality/expected_basis.

    watts_measured: the watts come from a meter (a PDU circuit), not a nameplate or a guess.
    income_quality: actual (paid out) | pool (pool-side hashrate x today's pay rate) |
                    rental price (the renter's price, before any idle gaps) |
                    estimate (a typed-in price or rated hashrate) | None (no income figure).
    """
    for r in rows:
        r["watts_measured"] = str(r.get("watts_quality") or "").startswith("measured")
        basis = str(r.get("expected_basis") or "")
        if r.get("expected_usd_day") is None:
            r["income_quality"] = None
        elif basis.startswith("Vast earnings"):
            r["income_quality"] = "actual"
        elif basis.startswith("ESTIMATE"):
            r["income_quality"] = "estimate"
        elif basis.startswith("Clore"):
            r["income_quality"] = "rental price"
        else:
            r["income_quality"] = "pool"


# The short feed for other programs (GET /api/fleet/brief). These names are a contract:
# add fields freely, but never rename or remove one without telling its readers.
BRIEF_MACHINE_FIELDS = (
    "name", "kind", "location", "model", "running", "status", "parked", "algorithm",
    "watts", "watts_quality", "watts_measured", "rate_kwh",
    "expected_usd_day", "income_quality", "power_usd_day", "demand_usd_day", "overhead_usd_day",
    "net_marginal_usd_day", "net_loaded_usd_day", "net_incl_overhead_usd_day",
    "pool_mismatch", "pool_share", "stale_sources")
BRIEF_SUMMARY_FIELDS = (
    "machines", "running", "not_running", "unknown", "expected_usd_day", "power_usd_day",
    "demand_usd_day", "net_marginal_usd_day", "net_loaded_usd_day", "rows_missing_cost",
    "home_rate_kwh", "home_rate_source", "demand_rate_kw_month", "demand_rate_source", "btc_usd")


def brief(fleet: dict) -> dict:
    """build_fleet() cut down to what a reader of the numbers needs (about a tenth the size)."""
    sm = fleet.get("summary") or {}
    bp = sm.get("basement_power") or {}
    alerts_now = (sm.get("alerts") or {}).get("active") or []
    return {
        "generated_at": fleet.get("generated_at"),
        "machines": [{k: r.get(k) for k in BRIEF_MACHINE_FIELDS} for r in fleet.get("machines") or []],
        "summary": {
            **{k: sm.get(k) for k in BRIEF_SUMMARY_FIELDS},
            "basement_power": {k: bp.get(k) for k in ("total_w", "unit", "missing", "usd_day",
                                                      "all_in_usd_day")} if bp else None,
            "alerts": [a.get("message") for a in alerts_now if a.get("alerted")],
            "sources_failing": [s["source"] for s in fleet.get("sources") or []
                                if s.get("configured") and s.get("state") in ("error", "stale")],
        },
    }


def build_fleet(inventory_miners=None, inventory_locations=None) -> dict:
    data = store.read_all()
    intervals = _intervals()
    accounts = {a["account_key"]: a for a in data["accounts"]}
    payrates = (accounts.get("powerpool:payrates") or {}).get("data", {})
    rates = payrates.get("rates", {})
    prices = payrates.get("prices", {})
    btc_usd = prices.get("BTC")
    elec = (accounts.get("electricity:rates") or {}).get("data", {})
    # A rate of 0 means the dashboard had none: unknown, never "power is free"
    home_rate = elec.get("marginal_energy_rate") or None
    home_rate_source = "electricity dashboard settings" if home_rate else None
    bill_info = bills.summary(bills.load(bills.BILLS_PATH), settings.CORE_SCHEDULE)
    if bill_info and bill_info.get("marginal_kwh"):
        if home_rate:
            bill_info["dashboard_kwh"] = home_rate
        home_rate = bill_info["marginal_kwh"]
        home_rate_source = (f"schedule {bill_info['schedule']} energy + WPCA and tax from the "
                            f"{bill_info['rate_from_cycle']} bill")
    demand_rate = elec.get("demand_rate_with_tax") or None
    demand_rate_source = "electricity dashboard settings" if demand_rate else None
    if bill_info and bill_info.get("tax") is not None:
        # Same idea as the energy rate: today's schedule price (so new prices start on
        # their effective date) + the tax printed on the newest itemised bill. Schedules
        # without an any-hour demand charge keep the dashboard's figure.
        d_any = tariff.rates_for(bill_info["schedule"], datetime.now(timezone.utc))[1].get("d_any")
        if d_any:
            if demand_rate:
                bill_info["dashboard_demand_kw"] = demand_rate
            demand_rate = round(d_any * (1 + bill_info["tax"]), 4)
            demand_rate_source = (f"schedule {bill_info['schedule']} demand + tax from the "
                                  f"{bill_info['rate_from_cycle']} bill")
    kryptex_rates = (accounts.get("kryptex:rates") or {}).get("data", {}).get("rates", {})
    vast_earnings = (accounts.get("vast:earnings") or {}).get("data", {})
    clore_usd = (accounts.get("clore:wallets") or {}).get("data", {}).get("clore_usd")
    inventory =_inventory_index(inventory_miners, inventory_locations)
    matched_inventory_ids = set()
    health = source_health(data["sources"])
    healthy_sources = {s["source"] for s in health if s["state"] == "ok"}
    down_sources = {s["source"] for s in health if s["state"] in ("error", "stale")}

    # Group rows from different sources that describe the same machine (by name)
    groups: dict[str, list[dict]] = {}
    for m in data["machines"]:
        key = (f"{m['source']}:{m['name']}" if m["source"] in RENTAL_SOURCES else norm(m["name"]))
        owner = _match_inventory(inventory, m["name"])
        if owner is None and (_age_s(m.get("fetched_at")) or 0) > GHOST_AFTER_S:
            continue  # leftover name nobody reports any more
        if m["source"] not in RENTAL_SOURCES:
            if owner and owner.get("_prefixes"):
                key = "inv:" + norm(owner.get("name"))
        groups.setdefault(key, []).append(m)

    rows = []
    for key, members in groups.items():
        # One row per source. A source can report the same name twice (e.g. a Kryptex worker
        # left on an old coin after the rig switched coins): keep the fresh, working one, so a
        # stale leftover can't hide the live worker and raise a false "down" alert.
        if key.startswith("inv:"):
            members = _merge_workers(members, intervals,
                                     _match_inventory(inventory, members[0]["name"]).get("name"))
        members = _best_per_source(members, intervals)
        by_source = {m["source"]: m for m in members}
        device = next((by_source[s] for s in DEVICE_PRIORITY if s in by_source), None)
        pool = next((by_source[s] for s in POOL_SOURCES if s in by_source), None)
        primary = device or pool
        inv = _match_inventory(inventory, primary["name"])
        if inv:
            matched_inventory_ids.add(inv.get("id"))

        stale = []
        for m in members:
            age = _age_s(m.get("fetched_at"))
            if age is None or age > 3 * intervals.get(m["source"], 300):
                stale.append(m["source"])
        quiet_s = min((a for a in (_age_s(m.get("fetched_at")) for m in members) if a is not None),
                      default=None)
        lost = len(stale) == len(members) and quiet_s is not None and quiet_s > LOST_AFTER_S
        reader_down = (sorted(stale) if len(stale) == len(members) and set(stale) <= down_sources
                       else [])

        running = device.get("running") if device and device.get("running") is not None else (
            pool.get("running") if pool else None)
        if device and device["source"] in RENTAL_SOURCES:
            status = device.get("status")
        elif running is None:
            status = (device or pool).get("status") or "unknown"
        else:
            status = "running" if running else ((device or pool).get("status") or "not running")
        lost_running = lost and running is True
        if lost_running:
            running = None
            status = f"no data for {quiet_s / 3600:.0f} h"
            if reader_down:
                status = (f"last seen running; the {', '.join(reader_down)} reader has been down "
                          f"for {quiet_s / 3600:.0f} h")

        algorithm = None
        kryptex_coin = None
        if pool:
            algorithm = pool.get("algorithm")
            if pool["source"] == "kryptex":
                kryptex_coin = algorithm
                algorithm = KRYPTEX_COIN_ALGO.get(algorithm, algorithm)
        if not algorithm and inv:
            algorithm = norm_algo(inv.get("algorithm"))

        # Pool-side hashrate is what actually earns; device hashrate is shown alongside
        hashrate = (pool or {}).get("hashrate_hs")
        income_from_device = False
        if hashrate is None and device:
            hashrate = device.get("hashrate_hs")
            income_from_device = pool is None and bool(hashrate)
        # A miner can hash happily at the wrong pool, or under a wrong worker name: the miner
        # reports hashrate while our pool sees none (its worker is idle, or has dropped off
        # the pool's list while the pool itself answers fine). That earns nothing here.
        device_hashing = (device is not None and device["source"] not in RENTAL_SOURCES
                          and device["source"] not in stale and device.get("running") is True
                          and (device.get("hashrate_hs") or 0) > 0)
        pool_fresh = pool is not None and pool["source"] not in stale
        # Share of the miner's own hashrate that the pool is crediting (both in H/s)
        # The pool's "now" figure is a short window and swings by half from minute to minute
        # (seen on the L9s), so the steadier average counts too when the pool gives one.
        pool_extra = (pool or {}).get("extra") or {}
        pool_seen = max((pool or {}).get("hashrate_hs") or 0, pool_extra.get("hashrate_avg_hs") or 0,
                        pool_extra.get("avg_hashrate_24h_hs") or 0)
        pool_share = pool_seen / device["hashrate_hs"] if device_hashing and pool_fresh else None
        pool_mismatch = bool(device_hashing and pool is not None and (
            (pool_fresh and (pool.get("running") is not True or pool_share < POOL_SHARE_MIN))
            or (not pool_fresh and pool["source"] in healthy_sources)))
        if pool_mismatch and pool_fresh and pool.get("running") is True:
            # Part of the hashrate is going elsewhere (a fail-over pool, a bad board the
            # miner still counts): income stays at what the pool really credits.
            status = f"hashing, but the pool sees only {pool_share:.0%}"
        elif pool_mismatch:
            hashrate = 0.0
            status = "hashing, but the pool sees nothing"
        if lost_running:
            hashrate = None

        location = (device or {}).get("location") or (inv or {}).get("_location", {}).get("name")
        if device and device["source"] in RENTAL_SOURCES + ("foreman",):
            # Clore/Vast don't know where the box sits, and Foreman's fixed label may not
            # match the inventory's location name; the inventory decides (and sets the rate)
            location = ((inv or {}).get("_location", {}).get("name") or device.get("location")
                        or device["source"])
        is_home = (location or "").lower() == "home"

        watts, watts_quality = None, None
        if device and device.get("watts") is not None:
            watts, watts_quality = device["watts"], device.get("watts_quality") or "reported"
        elif running is False:
            watts, watts_quality = 0.0, "assumed off"
        elif inv and inv.get("wattage"):
            watts = float(inv["wattage"]) * (inv.get("quantity") or 1)
            watts_quality = "estimated (nameplate)"

        rate = home_rate if is_home else (inv or {}).get("_location", {}).get("electricity_cost_kwh")

        expected_usd = None
        expected_basis = None
        rate_info = rates.get(algorithm or "")
        kx_rate = kryptex_rates.get(kryptex_coin or "")
        if lost_running:
            expected_basis = (f"No data from {', '.join(sorted(by_source))} for "
                              f"{quiet_s / 3600:.0f} h: income not counted until it reports again")
            if reader_down:
                expected_basis = (f"The {', '.join(reader_down)} reader has been down for "
                                  f"{quiet_s / 3600:.0f} h; the machine was running when last seen. "
                                  "Income not counted until the reader is back")
        elif pool_mismatch and not hashrate:
            expected_basis = ("The miner reports hashrate but the pool sees none from this worker: "
                              "check the pool address and worker name on the miner")
        elif device and device["source"] == "clore":
            prices_by_ccy = (device.get("extra") or {}).get("rented_price_by_currency") or {}
            usd_price = next((v for k, v in prices_by_ccy.items() if k.upper().startswith("USD")), None)
            btc_price = next((v for k, v in prices_by_ccy.items() if "bitcoin" in k.lower() or k.upper() == "BTC"), None)
            clore_price = next((v for k, v in prices_by_ccy.items() if k.upper().startswith("CLORE")), None)
            # Host keeps 1 - base fee - extra fee. Extra applies to BTC/USD-stablecoin orders,
            # not CLORE ones. Owner's 2026-11-09/10 statement: $22 gross -> $1.10 base +
            # $3.30 extra -> $17.60 revenue, i.e. 5% + 15%.
            keep = 1 - CLORE_BASE_FEE - CLORE_EXTRA_FEE
            if usd_price is not None:
                # "USD-Blockchain" = stablecoin-settled order, priced in dollars per day
                expected_usd = float(usd_price) * keep
                expected_basis = (f"Clore renter price ${float(usd_price):.2f}/day minus host fees "
                                  f"({CLORE_BASE_FEE:.0%} base + {CLORE_EXTRA_FEE:.0%} extra on USD orders)")
            elif btc_price is not None and btc_usd:
                expected_usd = float(btc_price) * btc_usd * keep
                expected_basis = (f"Clore renter price in BTC x BTC price minus host fees "
                                  f"({CLORE_BASE_FEE:.0%} base + {CLORE_EXTRA_FEE:.0%} extra on BTC orders)")
            elif clore_price is not None and clore_usd:
                # CLORE-token orders pay only the base fee
                expected_usd = float(clore_price) * clore_usd * (1 - CLORE_BASE_FEE)
                expected_basis = (f"Clore renter price {float(clore_price):,.0f} CLORE/day x "
                                  f"${clore_usd:.5f} minus the {CLORE_BASE_FEE:.0%} host fee")
            elif prices_by_ccy:
                expected_basis = "rented, priced in " + ", ".join(prices_by_ccy) + " (no USD price for that currency)"
            else:
                expected_basis = "not rented right now"
        elif device and device["source"] == "vast":
            vast_id = str((device.get("extra") or {}).get("id"))
            earned_7d = (vast_earnings.get("per_machine_7d_usd") or {}).get(vast_id)
            est = (device.get("extra") or {}).get("est_usd_day")
            if earned_7d is not None:
                expected_usd = earned_7d / 7
                expected_basis = "Vast earnings, average of the last 7 days (actual, after Vast's fee)"
            elif est:
                x = device.get("extra") or {}
                expected_usd = est
                expected_basis = (f"ESTIMATE: listed ${x.get('price_gpu_hr'):.2f}/GPU-hr x "
                                  f"{x.get('rented_gpus') or x.get('num_gpus')} rented GPU x 24 h, before Vast's fee; a renter on a "
                                  "lower bid pays less. Add a Vast API key for actual earnings")
            else:
                expected_basis = "no Vast earnings breakdown for this machine yet"
        elif hashrate and kx_rate:
            # The coin actually mined, at Kryptex's network hashrate, emission, fee and price
            expected_usd = hashrate * kx_rate["usd_per_hs_day"]
            expected_basis = (f"Kryptex {kryptex_coin.upper()}: hashrate / network x daily emission"
                              f" x (1 - fee) x ${kx_rate['price_usd']:.4g}")
        elif hashrate and rate_info and btc_usd:
            expected_usd = hashrate * rate_info["btc_per_hs_day"] * btc_usd
            expected_basis = f"PowerPool pay rate ({rate_info['units']}) x pool hashrate"
            if income_from_device:
                expected_basis = ("ESTIMATE from the miner's own hashrate (no pool worker by this "
                                  f"name): PowerPool pay rate ({rate_info['units']}) x miner hashrate")

        power_usd = watts / 1000 * 24 * rate if watts is not None and rate is not None else None
        demand_usd = (watts / 1000 * demand_rate / DAYS_PER_MONTH
                      if is_home and watts and demand_rate else None)
        net_marginal = (expected_usd - power_usd
                        if expected_usd is not None and power_usd is not None else None)
        net_loaded = (net_marginal - (demand_usd or 0) if net_marginal is not None else None)

        parked = parked_label(inv)
        if (not parked and device and device["source"] == "clore" and running is not True
                and ((device.get("extra") or {}).get("visibility") or "").lower() == "hidden"):
            # Hidden on Clore = taken off the market on purpose (e.g. the rig moved to Vast)
            parked = "hidden on Clore"
        if (not parked and device and device["source"] == "clore" and running is not True
                and "clore" in healthy_sources
                and (_age_s(device.get("fetched_at")) or 0) > LOST_AFTER_S):
            parked = "no longer listed on Clore"
        if parked and running is not True:
            status = f"off ({parked})"

        rows.append({
            "name": primary["name"],
            "sources": sorted(by_source),
            "kind": (device or pool).get("kind") or "asic",
            "location": location,
            "model": ((device or {}).get("extra") or {}).get("model") or (inv or {}).get("model"),
            "in_inventory": inv is not None,
            "inventory_id": (inv or {}).get("id"),
            "inventory_status": (inv or {}).get("status"),
            "lifecycle": (inv or {}).get("lifecycle") or "active",
            "parked": parked,
            "running": running,
            "status": status,
            "algorithm": algorithm,
            "hashrate_hs": hashrate,
            "device_hashrate_hs": (device or {}).get("hashrate_hs"),
            "pool_mismatch": pool_mismatch,
            "pool_share": round(pool_share, 2) if pool_share is not None else None,
            "watts": watts,
            "watts_quality": watts_quality,
            "rate_kwh": rate,
            "expected_usd_day": expected_usd,
            "expected_basis": expected_basis,
            "power_usd_day": power_usd,
            "demand_usd_day": demand_usd,
            "net_marginal_usd_day": net_marginal,
            "net_loaded_usd_day": net_loaded,
            "stale_sources": stale,
            "reader_down": reader_down,
            "observed_at": (device or pool).get("observed_at"),
            "detail": {m["source"]: m.get("extra") for m in members},
        })

    # A rig that is rented out stops mining: hide its idle pool row while the rental runs
    # (Clore "running" only means online; the status says whether a renter has it)
    def _is_rented(r):
        st = (r.get("status") or "").lower()
        return "rented" in st and "not rented" not in st
    rented = {r["inventory_id"] for r in rows
              if r["inventory_id"] and r["kind"] == "rental_server" and _is_rented(r)}
    rows = [r for r in rows if not (r["inventory_id"] in rented and r["kind"] != "rental_server"
                                    and r["running"] is not True)]
    # ...and while it is not rented but mining (Clore background job), hide the idle listing
    mining = {r["inventory_id"] for r in rows
              if r["inventory_id"] and r["kind"] != "rental_server" and r["running"] is True}
    rows = [r for r in rows if not (r["inventory_id"] in mining and r["kind"] == "rental_server"
                                    and r["inventory_id"] not in rented)]
    rows.extend(_inventory_only_rows(inventory_miners, inventory_locations, matched_inventory_ids,
                                     rates, btc_usd, home_rate, demand_rate))
    realtime = (accounts.get("electricity:realtime") or {}).get("data")
    tariff_info = tariff_summary((accounts.get("electricity:period") or {}).get("data"))
    overheads = load_overheads()
    pdu_accounts = [a for a in data["accounts"] if a["account_key"].startswith("pdu:")]
    readings = pdu_circuit_readings(pdu_accounts)
    readings.update(emporia_circuit_readings(realtime))
    pdu_circuits = apply_pdu_circuits(rows, readings, overheads.get("pdu_circuits"),
                                      home_rate, demand_rate,
                                      rig_draw_estimates(data["accounts"], overheads.get("host_base_w")))
    home_power = reconcile_home_power(rows, realtime, home_rate, demand_rate, overheads, readings)
    support = ("unattributed", "overhead", "non_mining")
    _quality_flags(rows)
    rows.sort(key=lambda r: (r["location"] or "zzz", r["kind"] in support, r["name"].lower()))
    machine_rows = [r for r in rows if r["kind"] not in support]

    def total(field):
        # Non-mining loads (server, workshop) share the meter but not the mining P&L
        vals = [r[field] for r in rows if r[field] is not None and r["kind"] != "non_mining"]
        return round(sum(vals), 2) if vals else None

    summary = {
        "machines": len(machine_rows),
        "running": sum(1 for r in machine_rows if r["running"] is True),
        "not_running": sum(1 for r in machine_rows if r["running"] is False),
        "unknown": sum(1 for r in machine_rows if r["running"] is None),
        "expected_usd_day": total("expected_usd_day"),
        "power_usd_day": total("power_usd_day"),
        "demand_usd_day": total("demand_usd_day"),
        "net_marginal_usd_day": total("net_marginal_usd_day"),
        "net_loaded_usd_day": total("net_loaded_usd_day"),
        "rows_no_live_source": sum(1 for r in rows if r["sources"] == ["inventory"]),
        "rows_missing_cost": sum(1 for r in machine_rows
                                 if r["power_usd_day"] is None and r["kind"] != "rental_server"),
        "home_power": home_power,
        "solar": solar_summary(realtime, home_power, home_rate),
        "pdus": [{k: a["data"].get(k) for k in ("name", "host", "total_w", "power_kind", "peak_w",
                                                  "energy_kwh", "branches", "error", "sys_name")}
                 | {"fetched_at": a["fetched_at"]}
                 for a in pdu_accounts],
        "pdu_circuits": pdu_circuits,
        "basement_power": basement_power_total(pdu_accounts, home_rate,
                                               (bill_info or {}).get("all_in_kwh")),
        "electric_bills": bill_info,
        "home_rate_source": home_rate_source,
        "demand_rate_source": demand_rate_source,
        "fan_control": (accounts.get("fancontrol:basement") or {}).get("data"),
        "alerts": (accounts.get("alerts:active") or {}).get("data"),
        "demand": _demand_block(elec, realtime, demand_rate, tariff_info),
        "tariff": tariff_info,
        "climate": ((accounts.get("climate:basement") or {}).get("data") or None) and
                   {**accounts["climate:basement"]["data"], "fetched_at": accounts["climate:basement"]["fetched_at"]},
        "btc_usd": btc_usd,
        "home_rate_kwh": home_rate,
        "demand_rate_kw_month": demand_rate,
    }

    account_view = []
    for a in data["accounts"]:
        if (a["account_key"] in ("powerpool:payrates", "electricity:rates", "electricity:realtime",
                                 "kryptex:rates", "climate:basement", "fancontrol:basement",
                                 "alerts:active", "alerts:state", "alerts:log")
                or a["account_key"].startswith(("gputemps:", "pdu:"))):
            continue
        d = a["data"]
        item = {"account": a["account_key"], "source": a["source"], "fetched_at": a["fetched_at"], "data": d}
        if a["source"] == "kryptex":
            coin = (d.get("coin") or "").upper()
            last7 = sorted(d.get("daily_rewards") or [], key=lambda p: p.get("date") or 0)[-7:]
            reward7 = sum(p.get("reward") or 0 for p in last7)
            item["actual_last_7d_coin"] = reward7
            price = prices.get(coin) or (kryptex_rates.get(coin.lower()) or {}).get("price_usd")
            item["actual_last_7d_usd"] = reward7 * price if price else None
        account_view.append(item)

    return {
        "generated_at": store.utcnow(),
        "summary": summary,
        "machines": rows,
        "accounts": account_view,
        "sources": source_health(data["sources"]),
    }
