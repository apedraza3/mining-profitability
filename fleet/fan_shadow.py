"""Shadow (dry-run) fan law: PI room loop + hardware overrides. Computes and logs only.

From reports/Basement exhaust fan control.md (2026-12-08). It runs next to the live rule
in fan_control.tick() every ~60 s, simulates its own fan output, and is stored under
"shadow" in the fancontrol:basement account and in history snapshots. It NEVER writes to
the fans; switching it live is a separate, explicit change.

  T   = T + dt/90 s * (T_raw - T)                 smoothed hot-aisle air (°F)
  e   = T - SP                                    positive = too warm = more fan
  I  += Ki*e*dt          (only if |e| > 0.5 °F and not pushing further into a limit)
  I  += (u_prev - v)*dt/Tt                        anti-windup: track the simulated output
  u_room = clamp(Kp*e + I, MIN, MAX); T < SP_low -> MIN_cold; very dry air -> <= MIN+1
  u_ovr  = MIN + max(demand_i)*(MAX-MIN)          hardware overrides, near limits only
  target = max(u_room, u_ovr); emergency -> MAX_SAFE
  output: move only if >= 0.65 step away; up <= 2 steps per 2 min (overrides skip the
          wait); down 1 step per 10 min.
"""

import os

from fleet.view import _age_s


def _f(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


def config(main: dict) -> dict:
    return {
        "sp_f": _f("FAN_SHADOW_SP_F", "80"), "sp_low_f": _f("FAN_SHADOW_SP_LOW_F", "72"),
        "min": main["min"], "min_cold": _f("FAN_SHADOW_MIN_COLD", "1"),
        "max": main["max"], "max_safe": _f("FAN_SHADOW_MAX_SAFE", str(main["max"])),
        "kp": _f("FAN_SHADOW_KP", "0.7"), "ti_s": _f("FAN_SHADOW_TI_S", "900"),
        "tt_s": _f("FAN_SHADOW_TT_S", "600"), "deadband_f": 0.5, "filter_s": 90.0,
        "air_stale_s": 300, "emergency_air_f": 95.0,
        "up_wait_s": 120, "down_hold_s": main["down_hold_s"],
        # override ranges: start asking for fan near the limit, MAX a few degrees later
        "air_f": (86.0, 95.0), "gpu_c": (80.0, 86.0), "gpu_mem_c": (90.0, 98.0),
        "gpu_hot_c": (95.0, 102.0), "asic_c": main["asic_c"],
        "exclude": main["exclude"], "stale_s": main["stale_s"],
    }


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def decide(climate: dict, inputs: list[dict], cfg: dict, now: float, state: dict, current) -> dict:
    """One step of the shadow law. Pure apart from `state` (filter, integral, output)."""
    lo, hi = cfg["min"], cfg["max"]
    dt = _clamp(now - state["t"], 1.0, 600.0) if state.get("t") is not None else 60.0
    state["t"] = now
    u_prev = state.get("u")
    if u_prev is None:  # start where the real fans are (bumpless)
        u_prev = float(current) if isinstance(current, (int, float)) else float(lo)

    raw = climate.get("temp_f")
    # fetched_at = when we last read HA; measured_at only changes when the value changes
    age = _age_s(climate.get("fetched_at") or climate.get("measured_at"))
    air_ok = (isinstance(raw, (int, float)) and 30 <= raw <= 130
              and age is not None and age <= cfg["air_stale_s"])
    fresh = [i for i in inputs if not i["stale"] and i["demand"] is not None and i["kind"] != "air"]
    d_ovr = max((i["demand"] for i in fresh), default=0.0)
    drv = max(fresh, key=lambda i: i["demand"]) if fresh else None
    emergency = None

    e = None
    if air_ok:
        T = raw if state.get("T") is None else state["T"] + dt / cfg["filter_s"] * (raw - state["T"])
        state["T"] = T
        e = T - cfg["sp_f"]
        a_lo, a_hi = cfg["air_f"]
        d_air = _clamp((T - a_lo) / (a_hi - a_lo), 0, 1)
        if d_air > d_ovr:
            d_ovr, drv = d_air, {"name": climate.get("label") or "Hot aisle", "kind": "air",
                                 "value": round(T, 1), "unit": "°F", "demand": d_air}
        if T >= cfg["emergency_air_f"]:
            emergency = "hot air"
        I = state.get("I")
        if I is None:
            I = u_prev - cfg["kp"] * e
        v = cfg["kp"] * e + I
        pushing_high = u_prev >= hi and e > 0
        pushing_low = u_prev <= lo and e < 0
        if abs(e) > cfg["deadband_f"] and not (pushing_high or pushing_low):
            I += cfg["kp"] / cfg["ti_s"] * e * dt
        I += (u_prev - v) * dt / cfg["tt_s"]
        I = _clamp(I, -(hi - lo), hi)
        state["I"] = I
        u_room = _clamp(cfg["kp"] * e + I, lo, hi)
        reason = "room loop"
        if T < cfg["sp_low_f"]:
            u_room, reason = cfg["min_cold"], "below cold floor"
        dew = climate.get("dew_point_c")
        if isinstance(dew, (int, float)) and dew < -10 and e < 3:
            if u_room > lo + 1:
                u_room, reason = lo + 1, "very dry air: capped"
    else:
        u_room, reason = 5.0, "air probe stale: fallback 5"   # integral frozen
    if not fresh and not air_ok:
        u_room, reason = 5.0, "all sensors stale: fallback 5"

    u_ovr = lo + d_ovr * (hi - lo) if d_ovr > 0 else 0.0
    if any(i["demand"] >= 1.0 for i in fresh):
        emergency = emergency or "hardware at limit"
    tgt = max(u_room, u_ovr)
    if u_ovr > u_room:
        reason = "hardware override"
    if emergency:
        tgt, reason = cfg["max_safe"], f"emergency: {emergency}"

    # quantized output with fast-up / slow-down rate limits
    out = state.get("out")
    if out is None:  # first call: start at the real speed and count that as a change
        out = int(round(u_prev))
        state["changed"] = now
    since = now - state.get("changed", -1e9)
    override_up = bool(emergency) or u_ovr > u_room
    if tgt - out >= 0.65 and (since >= cfg["up_wait_s"] or override_up):
        out = int(min(out + (10 if emergency else 2), round(tgt)))
        state["changed"] = now
    elif out - tgt >= 0.65 and since >= cfg["down_hold_s"]:
        out -= 1
        state["changed"] = now
    out = int(_clamp(out, 0, max(hi, cfg["max_safe"])))
    state["out"], state["u"] = out, float(out)
    return {
        "target": out, "u_room": round(u_room, 2), "u_ovr": round(u_ovr, 2),
        "integral": round(state.get("I") or 0.0, 3), "air_f": round(state["T"], 1) if air_ok else None,
        "error_f": round(e, 2) if e is not None else None, "reason": reason,
        "driver": drv and {k: drv.get(k) for k in ("name", "kind", "value", "unit", "demand")},
        "sp_f": cfg["sp_f"], "sp_low_f": cfg["sp_low_f"],
    }
