"""Networked rack PDUs over SNMPv2c, read-only (never switches outlets).

Configure in fleet.env:  PDU_DEVICES=name=host[@community],name=host[@community]
(community defaults to PDU_SNMP_COMMUNITY, else "public"). SNMP has to be enabled on
each PDU's web UI with a read-only community first.

Vendors, by sysObjectID:
- Chatsworth eConnect (enterprise 30932, CPI-UNITY-MIB; OIDs per the netdata/Datadog
  chatsworth-pdu profile):
  * legacy scalars: branch active power W at .1.1.3.3.{1-6}.0 (XY1 YZ1 ZX1 XY2 YZ2 ZX2),
    current 1/100 A at .1.1.3.1.n.0, voltage 1/10 V at .1.1.3.2.n.0
  * newer table: branch power VA at .1.10.1.3.110.1.6, current 1/100 A at .110.1.3,
    voltage 1/10 V at .110.1.5; whole-PDU power VA at .1.10.1.2.10.1.16
  Active watts are preferred; VA is reported as apparent power when that's all there is.
- APC Switched Rack PDU 2G, e.g. AP8941 (enterprise 318, PowerNet-MIB rPDU2):
  rPDU2DeviceStatusPower .1.3.6.1.4.1.318.1.1.26.4.3.1.5 (1/100 kW),
  PeakPower .6 (1/100 kW), Energy .9 (1/10 kWh, resettable). -1 = unsupported.
  Per-bank current at rPDU2BankStatus .26.8.3.1.5 (1/10 A); there is no per-bank watts
  column, so banks are shown as VA (A x phase volts from .26.6.3.1.6).
- Older APC Rack PDUs with a gen-1 card, e.g. AP7811 (PowerNet-MIB rPDU, no rPDU2 tables):
  rPDULoadStatusLoad .1.3.6.1.4.1.318.1.1.12.2.3.1.1.2 (1/10 A), bank number at .5
  (0 = whole PDU). They measure amps only; .12.1.15.0 is the configured nominal line
  voltage (a setting, not a reading). So their VA uses volts measured by another PDU
  polled at the same time (same house supply), else that nominal setting.
"""

import logging
import os

from fleet import snmp
from fleet.adapters.base import Adapter

logger = logging.getLogger(__name__)

SYS_DESCR = "1.3.6.1.2.1.1.1.0"
SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
SYS_NAME = "1.3.6.1.2.1.1.5.0"

CPI = "1.3.6.1.4.1.30932"
CPI_LEGACY_BRANCHES = ("XY1", "YZ1", "ZX1", "XY2", "YZ2", "ZX2")
APC = "1.3.6.1.4.1.318"
APC_RPDU2_STATUS = "1.3.6.1.4.1.318.1.1.26.4.3.1"
APC_RPDU2_BANK = "1.3.6.1.4.1.318.1.1.26.8.3.1"          # .3 bank number, .5 current 1/10 A
APC_RPDU2_PHASE_VOLTS = "1.3.6.1.4.1.318.1.1.26.6.3.1.6"  # volts
APC_RPDU1_LOAD = "1.3.6.1.4.1.318.1.1.12.2.3.1.1"         # .2 load 1/10 A, .5 bank (0 = total)
APC_RPDU1_NOMINAL_VOLTS = "1.3.6.1.4.1.318.1.1.12.1.15.0"  # configured line voltage, volts


def parse_devices(raw: str, default_community: str) -> list[tuple[str, str, str]]:
    out = []
    for item in (raw or "").split(","):
        item = item.strip()
        if "=" not in item:
            continue
        name, target = item.split("=", 1)
        host, _, community = target.partition("@")
        out.append((name.strip(), host.strip(), community.strip() or default_community))
    return out


def read_chatsworth(host: str, community: str) -> dict:
    n = len(CPI_LEGACY_BRANCHES)
    legacy = snmp.get(host, community,
                      [f"{CPI}.1.1.3.3.{i}.0" for i in range(1, n + 1)]
                      + [f"{CPI}.1.1.3.1.{i}.0" for i in range(1, n + 1)]
                      + [f"{CPI}.1.1.3.2.{i}.0" for i in range(1, n + 1)])
    branches = []
    for i, label in enumerate(CPI_LEGACY_BRANCHES, start=1):
        w = legacy.get(f"{CPI}.1.1.3.3.{i}.0")
        if not isinstance(w, int) or w < 0:
            continue
        amps = legacy.get(f"{CPI}.1.1.3.1.{i}.0")
        volts = legacy.get(f"{CPI}.1.1.3.2.{i}.0")
        branches.append({"branch": label, "watts": w,
                         "amps": amps / 100 if isinstance(amps, int) and amps >= 0 else None,
                         "volts": volts / 10 if isinstance(volts, int) and volts >= 0 else None})
    if branches:
        return {"total_w": sum(b["watts"] for b in branches), "power_kind": "active (W)",
                "branches": branches, "mib": "CPI legacy"}

    # Newer firmware: tables in VA
    va = snmp.walk(host, community, f"{CPI}.1.10.1.3.110.1.6")
    amps = snmp.walk(host, community, f"{CPI}.1.10.1.3.110.1.3")
    volts = snmp.walk(host, community, f"{CPI}.1.10.1.3.110.1.5")
    for oid, value in va.items():
        idx = oid.rsplit(f"{CPI}.1.10.1.3.110.1.6.", 1)[-1]
        a = amps.get(f"{CPI}.1.10.1.3.110.1.3.{idx}")
        v = volts.get(f"{CPI}.1.10.1.3.110.1.5.{idx}")
        # Index is "<branch>.<len>.<PDU MAC as ASCII codes>" (daisy-chain key); the
        # first component is the breaker number the PDU's own UI shows as CB1, CB2, ...
        label = f"CB{idx.split('.', 1)[0]}"
        branches.append({"branch": label, "va": value,
                         "amps": a / 100 if isinstance(a, int) and a >= 0 else None,
                         "volts": v / 10 if isinstance(v, int) and v >= 0 else None})
    total = snmp.walk(host, community, f"{CPI}.1.10.1.2.10.1.16")
    total_va = sum(v for v in total.values() if isinstance(v, int) and v >= 0) if total else None
    if total_va is None and branches:
        total_va = sum(b["va"] for b in branches if isinstance(b.get("va"), int))
    return {"total_w": total_va, "power_kind": "apparent (VA)", "branches": branches,
            "mib": "CPI-UNITY"}


def read_apc_gen1(host: str, community: str) -> dict:
    """Gen-1 rPDU (AP78xx): amps only. volts/VA are filled in by fill_missing_volts()."""
    load = snmp.walk(host, community, APC_RPDU1_LOAD)
    nominal = snmp.get(host, community, [APC_RPDU1_NOMINAL_VOLTS]).get(APC_RPDU1_NOMINAL_VOLTS)
    total_a, branches = None, []
    for oid, value in sorted(load.items()):
        if not oid.startswith(f"{APC_RPDU1_LOAD}.2.") or not isinstance(value, int) or value < 0:
            continue
        idx = oid.rsplit(".", 1)[-1]
        number = load.get(f"{APC_RPDU1_LOAD}.5.{idx}")
        if number == 0:
            total_a = value / 10
        else:
            branches.append({"branch": f"Bank {number if number is not None else idx}",
                             "amps": value / 10, "volts": None, "va": None})
    if total_a is None and branches:
        total_a = sum(b["amps"] for b in branches)
    return {"total_w": None, "total_amps": total_a, "power_kind": "apparent (VA)",
            "branches": branches, "mib": "PowerNet rPDU (gen 1)",
            "nominal_volts": nominal if isinstance(nominal, int) and nominal > 0 else None}


def fill_missing_volts(accounts: dict) -> None:
    """PDUs that measure amps only get VA from volts another PDU measured this poll."""
    measured = next((b["volts"] for a in accounts.values()
                     if a.get("mib") != "PowerNet rPDU (gen 1)" for b in a.get("branches") or []
                     if isinstance(b.get("volts"), (int, float)) and b["volts"] > 0), None)
    for a in accounts.values():
        if a.get("mib") != "PowerNet rPDU (gen 1)":
            continue
        volts = measured or a.get("nominal_volts")
        if not volts:
            continue
        a["volts_source"] = "measured by another PDU" if measured else "nominal setting on the PDU"
        for b in a["branches"]:
            b["volts"] = volts
            b["va"] = round(b["amps"] * volts)
        if a.get("total_amps") is not None:
            a["total_w"] = round(a["total_amps"] * volts)


def read_apc(host: str, community: str) -> dict:
    values = snmp.walk(host, community, APC_RPDU2_STATUS)

    def col(c):
        return [v for o, v in values.items() if o.startswith(f"{APC_RPDU2_STATUS}.{c}.")
                and isinstance(v, int) and v >= 0]
    power, peak, energy = col(5), col(6), col(9)

    # Per-bank current (rPDU2BankStatus, 1/10 A) has no watts column, so bank load is
    # reported as VA = A x phase voltage (rPDU2PhaseStatusVoltage, whole volts).
    banks = snmp.walk(host, community, APC_RPDU2_BANK)
    if not values and not banks:
        return read_apc_gen1(host, community)
    phase_v = snmp.walk(host, community, APC_RPDU2_PHASE_VOLTS)
    volts = next((v for v in phase_v.values() if isinstance(v, int) and v > 0), None)
    branches = []
    for oid, value in sorted(banks.items()):
        if not oid.startswith(f"{APC_RPDU2_BANK}.5.") or not isinstance(value, int) or value < 0:
            continue
        idx = oid.rsplit(".", 1)[-1]
        number = banks.get(f"{APC_RPDU2_BANK}.3.{idx}", idx)
        amps = value / 10
        branches.append({"branch": f"Bank {number}", "amps": amps, "volts": volts,
                         "va": round(amps * volts) if volts else None})
    return {
        "total_w": sum(power) * 10 if power else None,          # 1/100 kW -> W
        "peak_w": max(peak) * 10 if peak else None,
        "energy_kwh": sum(energy) / 10 if energy else None,     # 1/10 kWh, resettable
        "power_kind": "active (W)", "branches": branches, "mib": "PowerNet rPDU2",
    }


class PduAdapter(Adapter):
    name = "pdu"
    interval_s = 60

    def __init__(self):
        self.devices = parse_devices(os.getenv("PDU_DEVICES", ""),
                                     os.getenv("PDU_SNMP_COMMUNITY", "") or "public")

    def is_configured(self) -> bool:
        return bool(self.devices)

    def poll(self) -> dict:
        accounts, failures = {}, []
        for name, host, community in self.devices:
            try:
                sysinfo = snmp.get(host, community, [SYS_DESCR, SYS_OBJECT_ID, SYS_NAME])
                oid = str(sysinfo.get(SYS_OBJECT_ID) or "")
                if oid.startswith(CPI):
                    data = read_chatsworth(host, community)
                elif oid.startswith(APC):
                    data = read_apc(host, community)
                else:
                    data = {"total_w": None, "power_kind": None, "branches": [],
                            "mib": f"unknown vendor {oid}"}
                accounts[f"pdu:{name}"] = {
                    "name": name, "host": host, "sys_descr": sysinfo.get(SYS_DESCR),
                    "sys_name": sysinfo.get(SYS_NAME), "sys_object_id": oid, **data,
                }
            except Exception as e:  # one PDU down must not hide the other
                logger.warning("PDU %s (%s) failed: %s", name, host, e)
                failures.append(f"{name}: {e}")
                accounts[f"pdu:{name}"] = {"name": name, "host": host, "error": str(e)[:200]}
        fill_missing_volts(accounts)
        if failures and len(failures) == len(self.devices):
            raise RuntimeError("; ".join(failures))
        return {"machines": [], "accounts": accounts}
