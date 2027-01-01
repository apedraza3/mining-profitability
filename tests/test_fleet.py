"""Fleet Now math and parsers. Run: python -m unittest discover -s tests

Stdlib unittest only, so it runs in the app image without extra packages.
"""

import copy
import os
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# Point the store at a throwaway DB before anything imports settings
_TMP = tempfile.mkdtemp()
os.environ["FLEET_DB"] = str(Path(_TMP) / "telemetry.db")
os.environ["FLEET_OVERHEADS"] = str(Path(_TMP) / "none.json")

from fleet import alerts, fan_control, fan_shadow, history, snmp, store, tariff, view  # noqa: E402
from fleet.adapters import foreman, gpu_temps, homeassistant, kryptex, lan_asic, pdu, powerpool, vast  # noqa: E402
from fleet.units import pay_rate_per_hs, to_hs  # noqa: E402


def iso(seconds_ago=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).replace(microsecond=0).isoformat()


def machine(name, watts, quality="estimated (nameplate)", running=True, location="home", expected=10.0):
    row = {"name": name, "kind": "asic", "location": location, "running": running, "rate_kwh": 0.1,
           "expected_usd_day": expected, "watts": watts, "watts_quality": quality}
    view._apply_costs(row, watts, quality, 0.1, 16.41, location == "home")
    return row


class Units(unittest.TestCase):
    def test_to_hs(self):
        self.assertEqual(to_hs(114, "KH/s"), 114e3)
        self.assertEqual(to_hs(420, "KSol/s"), 420e3)
        self.assertEqual(to_hs(200, "TH/s"), 200e12)
        self.assertIsNone(to_hs(1, "furlongs"))

    def test_pay_rate(self):
        self.assertAlmostEqual(pay_rate_per_hs(45.0, "BTC/EH/s"), 45.0 / 1e18)


class LanAsic(unittest.TestCase):
    def test_equihash_ghs_label_is_sols(self):
        # Bitmain Z11/Z15 firmware labels Sol/s as "GHS": 420000 means 420 KSol/s, not 420 TSol/s
        self.assertEqual(lan_asic.parse_hashrate({"GHS 5s": 420000.0}, "Antminer Z15"), 420000.0)

    def test_sha256_ghs(self):
        self.assertEqual(lan_asic.parse_hashrate({"GHS 5s": 200000.0}, "Antminer S21"), 200000e9)


class Kryptex(unittest.TestCase):
    def test_usd_per_hs_day(self):
        v = kryptex.usd_per_hs_day({"net_hashrate": 1e12, "fee": 0.01}, {"daily_emission": 1000}, 2.0)
        self.assertAlmostEqual(v, 1000 / 1e12 * 0.99 * 2.0)
        self.assertIsNone(kryptex.usd_per_hs_day({}, {"daily_emission": 1}, 1.0))


class Foreman(unittest.TestCase):
    def test_miner_watts(self):
        self.assertEqual(foreman.miner_watts({"powerDraw": "4424"}), 4424.0)
        self.assertEqual(foreman.miner_watts({"metricInfo": {"power": 3399}}), 3399.0)
        self.assertIsNone(foreman.miner_watts({"name": "x", "power": 0}))

    def test_worker_name_merges_with_pool(self):
        self.assertEqual(foreman.pool_worker_name({"pools": [{"url": "u", "worker": "ATPTECHNOLOGY.L9Hosted1"}]}),
                         "L9Hosted1")
        self.assertIsNone(foreman.pool_worker_name({"pools": []}))


class HomeAssistantClimate(unittest.TestCase):
    def test_units_and_dew_point(self):
        self.assertAlmostEqual(homeassistant.to_celsius(84.974, "°F"), 29.43, places=2)
        self.assertEqual(homeassistant.to_celsius(20.0, "°C"), 20.0)
        self.assertAlmostEqual(homeassistant.dew_point_c(20.0, 50.0), 9.3, places=1)
        self.assertIsNone(homeassistant.dew_point_c(20.0, 0))

    def test_poll(self):
        states = {
            "sensor.new_device_temperature": {"state": "84.974", "attributes": {"unit_of_measurement": "°F"},
                                              "last_updated": "2026-11-10T22:00:00+00:00"},
            "sensor.new_device_humidity": {"state": "13.66"},
            "sensor.new_device_port_1_current_power": {"state": "6"},
            "select.new_device_port_1_active_mode": {"state": "On"},
            "binary_sensor.new_device_port_1_status": {"state": "on"},
        }
        with mock.patch.object(homeassistant.settings, "HA_TOKEN", "t"),                 mock.patch.object(homeassistant.settings, "HA_FAN_PORTS", "1:S8 A,2:S8 B"),                 mock.patch.object(homeassistant.HomeAssistantAdapter, "_state",
                                  side_effect=lambda eid: states[eid] if eid in states else (_ for _ in ()).throw(KeyError(eid))):
            out = homeassistant.HomeAssistantAdapter().poll()
        c = out["accounts"]["climate:basement"]
        self.assertEqual((c["temp_f"], c["humidity_pct"]), (85.0, 13.7))
        self.assertEqual(c["fans"][0], {"port": 1, "label": "S8 A", "speed": 6.0, "mode": "On", "online": True})
        self.assertEqual(c["fans"][1]["online"], False)  # port 2 missing -> offline, not an error
        self.assertIsNone(c["outdoor_temp_f"])  # no weather entity -> blank, not an error

    def test_poll_reads_outdoor_weather(self):
        states = {
            "sensor.new_device_temperature": {"state": "68.5", "attributes": {"unit_of_measurement": "°F"}},
            "weather.forecast_home": {"state": "clear-night", "last_updated": "2026-12-08T23:51:57+00:00",
                                      "attributes": {"temperature": 6.7, "temperature_unit": "°C",
                                                     "humidity": 58}},
        }
        with mock.patch.object(homeassistant.settings, "HA_TOKEN", "t"), \
                mock.patch.object(homeassistant.settings, "HA_FAN_PORTS", ""), \
                mock.patch.object(homeassistant.HomeAssistantAdapter, "_state",
                                  side_effect=lambda eid: states[eid] if eid in states else (_ for _ in ()).throw(KeyError(eid))):
            c = homeassistant.HomeAssistantAdapter().poll()["accounts"]["climate:basement"]
        self.assertEqual((c["outdoor_temp_f"], c["outdoor_humidity_pct"], c["outdoor_condition"]),
                         (44.1, 58.0, "clear-night"))
        fleet = {"summary": {"climate": c}, "machines": []}
        self.assertEqual(history.compact(fleet)["outdoor_temp_f"], 44.1)


class GpuTemps(unittest.TestCase):
    def test_parse_hosts(self):
        self.assertEqual(gpu_temps.parse_hosts("atp-gpu01=alex@192.168.1.226:nvidia, rig58FCFE=user@192.168.1.119:hiveos"),
                         [("atp-gpu01", "alex@192.168.1.226", "nvidia"), ("rig58FCFE", "user@192.168.1.119", "hiveos")])

    def test_parse_nvidia(self):
        p = gpu_temps.parse_nvidia("0, 74, 69, 176.80\n1, 78, 70, 180.56\n")
        self.assertEqual((p["temps_c"], p["mem_temps_c"], p["power_w"]), ([74.0, 78.0], [69.0, 70.0], [176.8, 180.56]))

    def test_parse_hiveos_skips_intel_igpu(self):
        p = gpu_temps.parse_hiveos('{"temp":["0","73","77"],"power":["0","118","114"],'
                                   '"brand":["cpu","nvidia","nvidia"],"jtemp":["0","92","96"]}')
        self.assertEqual(p["temps_c"], [73.0, 77.0])
        self.assertEqual(p["hotspot_temps_c"], [92.0, 96.0])   # jtemp is hotspot, not memory
        self.assertEqual(p["mem_temps_c"], [None, None])

    def test_fan_control_uses_gputemps_and_flags_failed_reads(self):
        snap = {"machines": [], "accounts": [
            {"account_key": "gputemps:atp-gpu01", "fetched_at": iso(10),
             "data": {"name": "atp-gpu01", "temps_c": [74, 78], "mem_temps_c": [90, 96],
                      "hotspot_temps_c": [95, 99]}},
            {"account_key": "gputemps:rig58FCFE", "fetched_at": iso(10), "data": {"name": "rig58FCFE", "error": "timeout"}}]}
        inputs = {i["name"]: i for i in fan_control.collect_inputs(snap, FanControl.CFG)}
        self.assertEqual(inputs["atp-gpu01"]["value"], 78)
        self.assertEqual(inputs["atp-gpu01 memory"]["value"], 96)
        self.assertAlmostEqual(inputs["atp-gpu01 memory"]["demand"], 11 / 13)
        self.assertAlmostEqual(inputs["atp-gpu01 hotspot"]["demand"], 9 / 15)
        self.assertTrue(inputs["rig58FCFE"]["stale"])


class Vast(unittest.TestCase):
    def test_occupancy_and_totals(self):
        self.assertEqual(vast.rented_gpus("D D x x"), 2)
        self.assertEqual(vast.rented_gpus("x x"), 0)
        self.assertIsNone(vast.rented_gpus(None))
        self.assertEqual(vast.earning_total({"gpu_earn": 1.5, "sto_earn": 0.25, "machine_id": 7}), 1.75)
        self.assertEqual(vast.earning_total({"Total": "3.0", "gpu_earn": 1}), 3.0)

    def test_poll_parses_machines_and_earnings(self):
        responses = {
            "/machines": {"machines": [{"id": 7, "hostname": "gpu-box", "num_gpus": 4,
                                        "gpu_occupancy": "D x x x", "listed_gpu_cost": 0.3}]},
            "/users/me/machine-earnings": {
                "per_machine": [{"machine_id": 7, "gpu_earn": 14.0}],
                "per_day": [{"day": 1, "gpu_earn": 2.0}, {"day": 2, "gpu_earn": 3.0}]},
        }
        with mock.patch.object(vast.settings, "VAST_API_KEY", "k"), \
                mock.patch.object(vast.VastAdapter, "_get", side_effect=lambda path, params: responses[path]):
            out = vast.VastAdapter().poll()
        m = out["machines"][0]
        self.assertEqual((m["machine_key"], m["name"], m["status"]), ("vast:7", "gpu-box", "1/4 GPUs rented"))
        acct = out["accounts"]["vast:earnings"]
        self.assertEqual(acct["last_7d_usd"], 5.0)
        self.assertEqual(acct["per_machine_7d_usd"], {"7": 14.0})


class Snmp(unittest.TestCase):
    def test_oid_roundtrip(self):
        oid = "1.3.6.1.4.1.30932.1.10.1.3.110.1.6.1.12.48"
        tlv = snmp._oid(oid)
        tag, body, _ = snmp._read(tlv, 0)
        self.assertEqual(tag, 0x06)
        self.assertEqual(snmp._decode_oid(body), oid)

    def test_get_against_fake_agent(self):
        """Full request/response over UDP: the client must parse a real GetResponse."""
        agent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        agent.bind(("127.0.0.1", 0))
        port = agent.getsockname()[1]

        def serve():
            data, addr = agent.recvfrom(4096)
            _, top, _ = snmp._read(data, 0)
            i = 0
            _, _, i = snmp._read(top, i)
            _, _, i = snmp._read(top, i)
            _, pdu_body, _ = snmp._read(top, i)
            _, rid, _ = snmp._read(pdu_body, 0)
            vb = snmp._tlv(0x30, snmp._oid("1.3.6.1.2.1.1.5.0") + snmp._tlv(0x04, b"PDU-104-R"))
            vb += snmp._tlv(0x30, snmp._oid("1.3.6.1.4.1.318.1.1.26.4.3.1.5.1") + snmp._tlv(0x42, (270).to_bytes(2, "big")))
            resp_pdu = snmp._tlv(0xA2, snmp._tlv(0x02, rid) + snmp._int(0) + snmp._int(0) + snmp._tlv(0x30, vb))
            agent.sendto(snmp._tlv(0x30, snmp._int(1) + snmp._tlv(0x04, b"public") + resp_pdu), addr)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        out =snmp._send("127.0.0.1", "public", 0xA0, ["1.3.6.1.2.1.1.5.0"], 2.0, port=port)
        t.join(2)
        agent.close()
        self.assertEqual(dict(out), {"1.3.6.1.2.1.1.5.0": "PDU-104-R",
                                     "1.3.6.1.4.1.318.1.1.26.4.3.1.5.1": 270})


class Pdu(unittest.TestCase):
    def test_parse_devices(self):
        self.assertEqual(pdu.parse_devices("chatsworth=192.168.1.78@secret, apc=192.168.1.30", "public"),
                         [("chatsworth", "192.168.1.78", "secret"), ("apc", "192.168.1.30", "public")])

    def test_read_apc_banks(self):
        base, bank, volts = pdu.APC_RPDU2_STATUS, pdu.APC_RPDU2_BANK, pdu.APC_RPDU2_PHASE_VOLTS
        tables = {
            base: {f"{base}.5.1": 270, f"{base}.6.1": 603, f"{base}.9.1": 1032452},
            bank: {f"{bank}.3.1": 1, f"{bank}.3.2": 2, f"{bank}.5.1": 65, f"{bank}.5.2": 44},
            volts: {f"{volts}.1": 246},
        }
        with mock.patch.object(pdu.snmp, "walk", side_effect=lambda h, c, b: tables.get(b, {})):
            r = pdu.read_apc("x", "public")
        self.assertEqual(r["total_w"], 2700)
        self.assertEqual(r["peak_w"], 6030)
        self.assertAlmostEqual(r["energy_kwh"], 103245.2)
        self.assertEqual([(b["branch"], b["va"]) for b in r["branches"]], [("Bank 1", 1599), ("Bank 2", 1082)])

    def test_read_apc_gen1_ap7811_borrows_measured_volts(self):
        load = pdu.APC_RPDU1_LOAD
        tables = {load: {f"{load}.2.1": 108, f"{load}.2.2": 51, f"{load}.2.3": 60,
                         f"{load}.5.1": 0, f"{load}.5.2": 1, f"{load}.5.3": 2}}
        with mock.patch.object(pdu.snmp, "walk", side_effect=lambda h, c, b: tables.get(b, {})), \
                mock.patch.object(pdu.snmp, "get", return_value={pdu.APC_RPDU1_NOMINAL_VOLTS: 208}):
            r = pdu.read_apc("x", "public")
        self.assertEqual(r["mib"], "PowerNet rPDU (gen 1)")
        self.assertEqual(r["total_amps"], 10.8)
        self.assertEqual([(b["branch"], b["amps"]) for b in r["branches"]], [("Bank 1", 5.1), ("Bank 2", 6.0)])
        accounts = {"pdu:apc7811": copy.deepcopy(r),
                    "pdu:apc": {"mib": "PowerNet rPDU2", "branches": [{"branch": "Bank 1", "volts": 246}]}}
        pdu.fill_missing_volts(accounts)
        a = accounts["pdu:apc7811"]
        self.assertEqual(a["total_w"], round(10.8 * 246))
        self.assertEqual([b["va"] for b in a["branches"]], [round(5.1 * 246), round(6.0 * 246)])
        self.assertEqual(a["volts_source"], "measured by another PDU")
        # Alone, it falls back to its nominal setting
        alone = {"pdu:apc7811": copy.deepcopy(r)}
        pdu.fill_missing_volts(alone)
        self.assertEqual(alone["pdu:apc7811"]["total_w"], round(10.8 * 208))

    def test_read_chatsworth_unity_labels_breakers(self):
        cpi = pdu.CPI
        mac = "12.48.48.48"
        va = {f"{cpi}.1.10.1.3.110.1.6.1.{mac}": 877, f"{cpi}.1.10.1.3.110.1.6.2.{mac}": 2984}
        amps = {f"{cpi}.1.10.1.3.110.1.3.1.{mac}": 358}

        def walk(h, c, b):
            return {f"{cpi}.1.10.1.3.110.1.6": va, f"{cpi}.1.10.1.3.110.1.3": amps}.get(b, {})
        with mock.patch.object(pdu.snmp, "get", return_value={}), \
                mock.patch.object(pdu.snmp, "walk", side_effect=walk):
            r = pdu.read_chatsworth("x", "c")
        self.assertEqual([b["branch"] for b in r["branches"]], ["CB1", "CB2"])
        self.assertEqual(r["total_w"], 3861)
        self.assertEqual(r["branches"][0]["amps"], 3.58)


class InventoryMatch(unittest.TestCase):
    def test_containment(self):
        index = view._inventory_index([{"id": 1, "name": "S21Hosted"}], [])
        self.assertEqual(view._match_inventory(index, "S21Hosted1")["id"], 1)
        self.assertIsNone(view._match_inventory(index, "S21"))  # too short a match


class Reconcile(unittest.TestCase):
    def realtime(self, w, age=10):
        return {"crypto_mining_w": w, "measured_at": iso(age)}

    def test_allocated_within_tolerance(self):
        rows = [machine("A", 1000), machine("B", 1000)]
        info = view.reconcile_home_power(rows, self.realtime(2100), 0.1, 16.41)
        self.assertEqual(info["mode"], "allocated")
        self.assertAlmostEqual(sum(r["watts"] for r in rows), 2100)

    def test_stale_meter_is_ignored(self):
        rows = [machine("A", 1000)]
        info = view.reconcile_home_power(rows, self.realtime(5000, age=3600), 0.1, 16.41)
        self.assertEqual(info["mode"], "meter stale")
        self.assertEqual(len(rows), 1)

    def test_declared_loads_cap_and_non_mining(self):
        rows = [machine("Z15", 1500), machine("Z11", 3500)]
        overheads = {"home": [{"label": "C6 cooling", "serves": ["Z15"], "max_w": 2500},
                              {"label": "Server + workshop", "mining": False}]}
        info = view.reconcile_home_power(rows, self.realtime(9000), 0.1, 16.41, overheads)
        self.assertEqual(info["mode"], "overhead")
        self.assertEqual([(l["label"], l["watts"]) for l in info["loads"]],
                         [("C6 cooling", 2500), ("Server + workshop", 1500)])
        self.assertEqual(info["non_mining_w"], 1500)
        z15 = next(r for r in rows if r["name"] == "Z15")
        cooling_cost = 2.5 * 24 * 0.1 + 2.5 * 16.41 / 30.4
        self.assertAlmostEqual(z15["overhead_usd_day"], cooling_cost)
        server = next(r for r in rows if r["name"] == "Server + workshop")
        self.assertIsNone(server["net_loaded_usd_day"])  # kept out of the mining P&L

    def test_home_rental_server_counts_against_the_meter(self):
        rental = machine("G481", 2500, quality="estimated (nameplate)")
        rental["kind"] = "rental_server"
        rows = [machine("Z15", 1500), rental]
        overheads = {"home": [{"label": "C6", "serves": ["Z15"], "max_w": 2500},
                              {"label": "Server", "mining": False}]}
        info = view.reconcile_home_power(rows, self.realtime(5000), 0.1, 16.41, overheads)
        self.assertEqual(info["accounted_w"], 4000)
        self.assertEqual([(l["label"], l["watts"]) for l in info["loads"]], [("C6", 1000)])

    def test_emporia_branch_ct_measures_a_load(self):
        realtime = {"crypto_mining_w": 9878, "measured_at": iso(10), "circuits": [
            {"channel": 0, "name": "Crypto Sub-Panel", "watts": 9878},
            {"channel": "1", "name": "C6 Immersion", "watts": 1150}]}
        readings = view.emporia_circuit_readings(realtime)
        self.assertEqual(list(readings), ["emporia:C6 Immersion"])
        rows = [machine("Z15", 1500)]
        overheads = {"home": [{"label": "C6", "serves": ["Z15"], "max_w": 2500, "circuit": "emporia:C6 Immersion"},
                              {"label": "Server", "mining": False}]}
        info = view.reconcile_home_power(rows, realtime, 0.1, 16.41, overheads, readings)
        self.assertEqual([(l["label"], l["watts"], l["measured"]) for l in info["loads"]],
                         [("C6", 1150, True), ("Server", 7228, False)])

    def test_off_meter_machines_are_excluded(self):
        rows = [machine("Z15", 1500), machine("Garage rig", 3000)]
        info = view.reconcile_home_power(rows, self.realtime(1500), 0.1, 16.41,
                                         {"off_meter": ["Garage rig"]})
        self.assertEqual(info["accounted_w"], 1500)

    def test_pdu_measured_load_replaces_gap_share(self):
        rows = [machine("Z15", 1500)]
        overheads = {"home": [{"label": "C6 cooling", "serves": ["Z15"], "pdu": "chatsworth:CB1"},
                              {"label": "Server", "mining": False}]}
        readings = {"chatsworth:CB1": {"watts": 900.0, "unit": "VA", "fresh": True}}
        info = view.reconcile_home_power(rows, self.realtime(4000), 0.1, 16.41, overheads, readings)
        self.assertEqual([(l["label"], l["watts"], l["measured"]) for l in info["loads"]],
                         [("C6 cooling", 900, True), ("Server", 1600, False)])


class BasementPower(unittest.TestCase):
    def test_sums_all_pdus_and_flags_missing(self):
        now = datetime.now(timezone.utc).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        accts = [
            {"account_key": "pdu:apc", "fetched_at": now, "data": {"name": "apc", "total_w": 3410, "power_kind": "active (W)"}},
            {"account_key": "pdu:chatsworth", "fetched_at": now, "data": {"name": "chatsworth", "total_w": 3867, "power_kind": "apparent (VA)"}},
            {"account_key": "pdu:apc7811", "fetched_at": now, "data": {"name": "apc7811", "total_w": 2655, "power_kind": "apparent (VA)"}},
        ]
        r = view.basement_power_total(accts, home_rate=0.10)
        self.assertEqual((r["total_w"], r["unit"], r["missing"]), (9932, "VA", []))
        self.assertAlmostEqual(r["usd_day"], round(9.932 * 24 * 0.10, 2))
        accts[2]["fetched_at"] = old
        accts[1]["data"] = {"name": "chatsworth", "error": "timeout"}
        r = view.basement_power_total(accts)
        self.assertEqual((r["total_w"], r["pdus"], r["missing"]), (3410, ["apc"], ["chatsworth", "apc7811"]))
        self.assertIsNone(view.basement_power_total([]))


class ElectricBills(unittest.TestCase):
    def test_rate_from_newest_itemised_bill_and_all_in_average(self):
        from fleet import bills
        path = Path(_TMP) / "bills.csv"
        path.write_text(
            "cycle,start,end,kwh,peak_kw,total_usd,wpca,city_tax,franchise,source\n"
            "A,2026-08-01,2026-09-01,6000,15.0,800.00,0.00706,0.042,0.030,pdf\n"
            "B,2026-09-01,2026-10-01,5000,18.0,700.00,0.00379,0.042,0.025,pdf\n"
            "C,2026-11-01,2026-12-01,7000,,1000.00,,,,books\n", encoding="utf-8")
        rows = bills.load(path)
        when = datetime(2026, 12, 26, 18, tzinfo=timezone.utc)
        s = bills.summary(rows, "C", when)
        self.assertEqual(s["rate_from_cycle"], "B")                 # C has no itemisation
        self.assertAlmostEqual(s["marginal_kwh"], round((0.08907 + 0.00379) * 1.067, 5))
        self.assertAlmostEqual(s["all_in_kwh"], round((800 + 700 + 1000) / (6000 + 5000 + 7000), 5))
        # On Jan 1 the 2027 energy rate applies with the same bill adders
        s27 = bills.summary(rows, "C", datetime(2027, 1, 2, 18, tzinfo=timezone.utc))
        self.assertAlmostEqual(s27["marginal_kwh"], round((0.09597 + 0.00379) * 1.067, 5))
        self.assertIsNone(bills.summary([]))
        self.assertEqual(bills.load(Path(_TMP) / "missing.csv"), [])


class PduCircuits(unittest.TestCase):
    def test_readings_and_split(self):
        accounts = [{"fetched_at": iso(30), "data": {
            "name": "apc", "total_w": 2700, "power_kind": "active (W)",
            "branches": [{"branch": "Bank 1", "va": 1600}, {"branch": "Bank 2", "va": 1100}]}}]
        readings = view.pdu_circuit_readings(accounts)
        self.assertEqual(readings["apc:total"], {"watts": 2700.0, "unit": "W", "fresh": True})
        rows = [machine("Z11-1", 1200), machine("Z11-2", 400), machine("Off", 1000, running=False)]
        info = view.apply_pdu_circuits(rows, readings, {"APC:bank 1": ["Z11-1", "Z11-2"],
                                                        "apc:Bank 2": ["Off"]}, 0.1, 16.41)
        self.assertEqual(rows[0]["watts"], 1200)  # 1600 x 1200/1600
        self.assertEqual(rows[1]["watts"], 400)
        self.assertTrue(rows[0]["watts_quality"].startswith("measured (PDU apc:Bank 1, VA"))
        self.assertEqual(info[0]["state"], "applied")
        self.assertEqual(info[1]["state"], "no running machine")
        self.assertEqual(info[1]["unassigned_w"], 1100)

    def _two_row_rig(self, rented_gpus):
        rental = machine("RigC", 900)
        rental.update(kind="rental_server", status=f"{rented_gpus}/4 GPUs rented",
                      detail={"vast": {"num_gpus": 4, "rented_gpus": rented_gpus}})
        rows = [rental, machine("RigC", 900), machine("RigD", 300)]
        readings = {"apc:total": {"watts": 2400.0, "unit": "W", "fresh": True}}
        view.apply_pdu_circuits(rows, readings, {"apc:total": ["RigC", "RigD"]}, 0.1, 16.41)
        return rows

    def test_rig_with_a_rental_and_a_mining_row_draws_its_power_once(self):
        rental, mining, other = self._two_row_rig(3)
        self.assertAlmostEqual(rental["watts"] + mining["watts"], 1800)   # 2400 x 900/1200
        self.assertAlmostEqual(other["watts"], 600)
        self.assertAlmostEqual(rental["watts"], 1350)                     # 3 of 4 cards
        self.assertAlmostEqual(mining["watts"], 450)

    def test_fully_rented_rig_charges_nothing_to_its_mining_row(self):
        rental, mining, _ = self._two_row_rig(4)
        self.assertAlmostEqual(rental["watts"], 1800)
        self.assertEqual(mining["watts"], 0)

    def test_shared_breaker_is_split_by_what_the_cards_draw(self):
        # An idle rented rig (4 cards at 40 W) shares a breaker with an ASIC rated 1,500 W.
        accounts = [{"account_key": "gputemps:atp-v100", "fetched_at": iso(30),
                     "data": {"name": "atp-v100", "power_w": [40, 40, 40, 40]}}]
        est = view.rig_draw_estimates(accounts, {"atp-v100": 170})
        self.assertAlmostEqual(est["atpv100"], 160 * 1.06 + 170)
        rows = [machine("Z11-2", 1500), machine("atp-v100", 850)]
        readings = {"chatsworth:CB2": {"watts": 1806.0, "unit": "VA", "fresh": True}}
        view.apply_pdu_circuits(rows, readings, {"chatsworth:CB2": ["Z11-2", "atp-v100"]}, 0.1, 16.41, est)
        self.assertAlmostEqual(rows[0]["watts"] + rows[1]["watts"], 1806)
        self.assertAlmostEqual(rows[1]["watts"], 1806 * 339.6 / 1839.6, places=1)
        self.assertIn("split by card power", rows[0]["watts_quality"])

    def test_old_or_failed_card_readings_fall_back_to_rated_watts(self):
        stale = [{"account_key": "gputemps:a", "fetched_at": iso(3600), "data": {"name": "a", "power_w": [100]}},
                 {"account_key": "gputemps:b", "fetched_at": iso(30), "data": {"name": "b", "error": "ssh", "power_w": [100]}}]
        self.assertEqual(view.rig_draw_estimates(stale), {})

    def test_stale_reading_not_applied(self):
        accounts = [{"fetched_at": iso(3600), "data": {"name": "apc", "total_w": 2700, "branches": []}}]
        rows = [machine("A", 1000)]
        info = view.apply_pdu_circuits(rows, view.pdu_circuit_readings(accounts), {"apc:total": ["A"]}, 0.1, 1)
        self.assertEqual(info[0]["state"], "stale")
        self.assertEqual(rows[0]["watts"], 1000)


class RentalRows(unittest.TestCase):
    """Clore/Vast rows through build_fleet, with the inventory supplying location and watts."""

    def test_build_fleet_rental_income_and_location(self):
        state = {
            "sources": [],
            "machines": [
                {"machine_key": "vast:7", "source": "vast", "name": "gpu-box", "kind": "rental_server",
                 "location": None, "running": None, "status": "1/4 GPUs rented",
                 "extra": {"id": 7}, "fetched_at": iso(10)},
                {"machine_key": "clore:rig", "source": "clore", "name": "rig", "kind": "rental_server",
                 "location": "clore", "running": True, "status": "fully rented",
                 "extra": {"rented_price_by_currency": {"bitcoin": 0.0001}}, "fetched_at": iso(10)},
                {"machine_key": "clore:usdrig", "source": "clore", "name": "usdrig", "kind": "rental_server",
                 "location": "clore", "running": True, "status": "fully rented",
                 "extra": {"rented_price_by_currency": {"USD-Blockchain": 22}}, "fetched_at": iso(10)},
            ],
            "accounts": [
                {"account_key": "powerpool:payrates", "source": "powerpool", "fetched_at": iso(10),
                 "data": {"rates": {}, "prices": {"BTC": 100000}}},
                {"account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
                 "data": {"marginal_energy_rate": 0.1, "demand_rate_with_tax": 16.41}},
                {"account_key": "vast:earnings", "source": "vast", "fetched_at": iso(10),
                 "data": {"per_machine_7d_usd": {"7": 14.0}}},
            ],
        }
        inventory = [{"id": 1, "name": "gpu-box", "location_id": "h", "wattage": 1000, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inventory, [{"id": "h", "name": "home"}])
        rows = {r["name"]: r for r in f["machines"]}
        box = rows["gpu-box"]
        self.assertEqual(box["location"], "home")
        self.assertAlmostEqual(box["expected_usd_day"], 2.0)
        self.assertAlmostEqual(box["power_usd_day"], 1.0 * 24 * 0.1)
        self.assertAlmostEqual(rows["rig"]["expected_usd_day"], 8.0)  # 10 x (1 - 5% - 15%)
        self.assertEqual(rows["rig"]["location"], "clore")
        self.assertAlmostEqual(rows["usdrig"]["expected_usd_day"], 17.6)  # matches the Clore statement

    def test_rented_rig_hides_its_idle_mining_row(self):
        state = {
            "sources": [],
            "machines": [
                {"machine_key": "clore:gpu01-170hx", "source": "clore", "name": "gpu01-170hx",
                 "kind": "rental_server", "location": "clore", "running": True, "status": "fully rented",
                 "extra": {"rented_price_by_currency": {"USD-Blockchain": 10}}, "fetched_at": iso(10)},
                {"machine_key": "kryptex:prl:gpu01", "source": "kryptex", "name": "gpu01", "kind": "asic",
                 "location": None, "running": False, "status": "offline", "hashrate_hs": 0,
                 "extra": {}, "fetched_at": iso(10)},
            ],
            "accounts": [
                {"account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
                 "data": {"marginal_energy_rate": 0.1, "demand_rate_with_tax": 16.41}},
            ],
        }
        inventory = [{"id": 9, "name": "gpu01", "aliases": ["gpu01-170hx"], "location_id": "h",
                      "wattage": 860, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inventory, [{"id": "h", "name": "home"}])
        rows = [r for r in f["machines"] if r["kind"] not in ("overhead", "unattributed", "non_mining")]
        self.assertEqual([r["name"] for r in rows], ["gpu01-170hx"])
        self.assertEqual(rows[0]["location"], "home")
        self.assertEqual(rows[0]["watts"], 860)

    def test_idle_listing_hidden_while_background_job_mines(self):
        state = {"sources": [], "machines": [
            {"machine_key": "clore:box", "source": "clore", "name": "box", "kind": "rental_server",
             "location": "clore", "running": True, "status": "online, not rented", "extra": {},
             "fetched_at": iso(10)},
            {"machine_key": "kryptex:prl:bx", "source": "kryptex", "name": "bx", "kind": "asic",
             "location": None, "running": True, "status": "running", "hashrate_hs": 1e15,
             "extra": {}, "fetched_at": iso(10)}],
            "accounts": [{"account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
                          "data": {"marginal_energy_rate": 0.1, "demand_rate_with_tax": 16.41}}]}
        inventory = [{"id": 5, "name": "box", "aliases": ["bx"], "location_id": "h", "wattage": 2300,
                      "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inventory, [{"id": "h", "name": "home"}])
        rows = [r for r in f["machines"] if r["kind"] not in ("overhead", "unattributed", "non_mining")]
        self.assertEqual([r["name"] for r in rows], ["bx"])

    def test_clore_token_rental_priced_with_base_fee_only(self):
        state = {"sources": [], "machines": [
            {"machine_key": "clore:c", "source": "clore", "name": "c", "kind": "rental_server",
             "location": "clore", "running": True, "status": "fully rented",
             "extra": {"rented_price_by_currency": {"CLORE-Blockchain": 10000}}, "fetched_at": iso(10)}],
            "accounts": [{"account_key": "clore:wallets", "source": "clore", "fetched_at": iso(10),
                          "data": {"wallets": [], "clore_usd": 0.002}}]}
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet([], [])
        row = next(r for r in f["machines"] if r["name"] == "c")
        self.assertAlmostEqual(row["expected_usd_day"], 10000 * 0.002 * 0.95)


class MultiWorkerMachine(unittest.TestCase):
    """A server whose pool workers are named per GPU (inventory alias "box-*") is one row."""

    def _state(self):
        def w(name, hs, running=True, age=10):
            return {"machine_key": f"kryptex:qtc:{name}", "source": "kryptex", "name": name,
                    "algorithm": "qtc", "running": running, "status": "hashing" if running else "offline",
                    "hashrate_hs": hs, "extra": {}, "fetched_at": iso(age)}
        return {"sources": [], "machines": [
            w("box-aaa111", 300.0), w("box-bbb222", 200.0),
            w("box-old999", 500.0, age=100000),          # stale leftover from an earlier container
            w("box", 0.0, running=False, age=100000),    # the old single worker name, long offline
            w("other", 50.0)],
            "accounts": [
                {"account_key": "kryptex:rates", "source": "kryptex", "fetched_at": iso(10),
                 "data": {"rates": {"qtc": {"usd_per_hs_day": 0.01, "price_usd": 1.0}}}},
                {"account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
                 "data": {"marginal_energy_rate": 0.1, "demand_rate_with_tax": 16.41}}]}

    def test_workers_merge_into_one_costed_row(self):
        inv = [{"id": 1, "name": "box", "location_id": "h", "wattage": 850, "status": "active",
                "aliases": ["box-*"]}]
        with mock.patch.object(view.store, "read_all", return_value=self._state()):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        rows = {r["name"]: r for r in f["machines"]}
        self.assertEqual(sorted(rows), ["box", "other"])
        box = rows["box"]
        self.assertEqual(box["hashrate_hs"], 500.0)                  # 300 + 200, stale ones left out
        self.assertAlmostEqual(box["expected_usd_day"], 5.0)
        self.assertEqual((box["running"], box["watts"], box["in_inventory"]), (True, 850.0, True))
        self.assertAlmostEqual(box["power_usd_day"], 0.85 * 24 * 0.1)
        self.assertEqual(len(box["detail"]["kryptex"]["workers"]), 2)
        self.assertEqual(f["summary"]["rows_missing_cost"], 1)       # only "other" (not in inventory)

    def test_without_the_prefix_alias_nothing_changes(self):
        inv = [{"id": 1, "name": "box", "location_id": "h", "wattage": 850, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=self._state()):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        self.assertEqual(len([r for r in f["machines"] if r["name"].startswith("box")]), 4)


class DemandRateFromBills(unittest.TestCase):
    def test_demand_rate_follows_the_rate_table(self):
        state = {"sources": [], "machines": [], "accounts": [
            {"account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
             "data": {"marginal_energy_rate": 0.09908, "demand_rate_with_tax": 16.4105}}]}
        bill = {"schedule": "C", "rate_from_cycle": "X", "tax": 0.067, "wpca": 0.00379, "marginal_kwh": 0.1}

        class Jan(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 1, 2, 18, tzinfo=timezone.utc)

        class Dec(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 20, 18, tzinfo=timezone.utc)
        with mock.patch.object(view.store, "read_all", return_value=state), \
                mock.patch.object(view.bills, "summary", return_value=dict(bill)):
            with mock.patch.object(view, "datetime", Dec):
                now = view.build_fleet([], [])["summary"]
            with mock.patch.object(view, "datetime", Jan):
                jan = view.build_fleet([], [])["summary"]
        self.assertAlmostEqual(now["demand_rate_kw_month"], round(15.38 * 1.067, 4))
        self.assertAlmostEqual(jan["demand_rate_kw_month"], round(16.57 * 1.067, 4))
        self.assertIn("schedule C demand", now["demand_rate_source"])
        with mock.patch.object(view.store, "read_all", return_value=state), \
                mock.patch.object(view.bills, "summary", return_value=None):
            self.assertEqual(view.build_fleet([], [])["summary"]["demand_rate_kw_month"], 16.4105)


class FanControl(unittest.TestCase):
    CFG = {"min": 4, "max": 10, "air_f": (80.0, 95.0), "asic_c": (70.0, 85.0), "gpu_c": (70.0, 83.0),
           "gpu_mem_c": (85.0, 98.0), "gpu_hot_c": (90.0, 105.0),
           "exclude": ["Z15"], "stale_s": 600, "down_hold_s": 600}

    def snapshot(self, air_f=85.0, z11=75.0, z15=95.0, gpus=None, age=10):
        machines = [
            {"name": "Z11-1", "source": "lan", "location": "home", "running": True, "temp_max": z11,
             "extra": {}, "fetched_at": iso(age)},
            {"name": "Z15", "source": "lan", "location": "home", "running": True, "temp_max": z15,
             "extra": {}, "fetched_at": iso(age)},
        ]
        if gpus:
            machines.append({"name": "atp-gpu01", "source": "kryptex", "location": "home", "running": True,
                             "temp_max": None, "extra": {"gpu_temps_c": gpus}, "fetched_at": iso(age)})
        return {"machines": machines, "accounts": [
            {"account_key": "climate:basement", "fetched_at": iso(age), "data": {"label": "Hot aisle", "temp_f": air_f}}]}

    def test_inputs_exclude_immersion_and_take_hottest_gpu(self):
        inputs = fan_control.collect_inputs(self.snapshot(gpus=[74, 79, 76]), self.CFG)
        names = {i["name"]: i for i in inputs}
        self.assertNotIn("Z15", names)
        self.assertEqual(names["atp-gpu01"]["value"], 79)
        self.assertAlmostEqual(names["Hot aisle"]["demand"], 1 / 3)

    def _tick(self, speeds, air_f, failing=(), ticks=1):
        snap = self.snapshot(air_f=air_f)
        snap["accounts"][0]["data"]["fans"] = [
            {"port": p, "online": True, "mode": "On", "speed": s} for p, s in speeds.items()]
        calls, saved = [], {}

        def set_speed(port, speed):
            calls.append((port, speed))
            if port in failing:
                raise TimeoutError("Read timed out")

        with mock.patch.object(fan_control.store, "read_all", return_value=snap), \
                mock.patch.object(fan_control.store, "upsert_account",
                                  side_effect=lambda k, s, d: saved.update(d)), \
                mock.patch.object(fan_control, "_set_speed", side_effect=set_speed), \
                mock.patch.object(fan_control, "config", return_value={**self.CFG, "mode": "on"}), \
                mock.patch.object(fan_control.settings, "HA_TOKEN", "t"), \
                mock.patch.object(fan_control.settings, "HA_FAN_PORTS", "1:a,2:b"), \
                mock.patch.dict(fan_control._state, {"lower_since": None, "retry_at": {}}):
            for _ in range(ticks):
                fan_control.tick()
        return calls, saved

    def test_failed_fan_write_waits_before_the_next_try(self):
        calls, saved = self._tick({1: 4.0, 2: 10.0}, air_f=95.0, failing={1}, ticks=3)
        self.assertEqual(calls, [(1, 10)])
        self.assertIn("retrying every 5 min", saved["error"])

    def test_fan_stuck_alert_fires_only_after_repeated_failures(self):
        _, saved = self._tick({1: 4.0, 2: 10.0}, air_f=95.0, failing={1}, ticks=2)
        snap = {"machines": [], "accounts": [{"account_key": "fancontrol:basement", "data": saved}]}
        problems = alerts._problems({"machines": [], "sources": [], "summary": {}}, snap)
        self.assertEqual([k for k, _, _ in problems], ["fan:write"])
        self.assertIn("speed 10", problems[0][2])
        st = {}
        self.assertEqual(alerts.evaluate(problems, 0, st, alerts.HOLD, 3600)[0], [])
        self.assertEqual(alerts.evaluate(problems, 2 * fan_control.WRITE_RETRY_S, st, alerts.HOLD, 3600)[0], [])
        self.assertEqual(len(alerts.evaluate(problems, 3 * fan_control.WRITE_RETRY_S, st, alerts.HOLD, 3600)[0]), 1)

    def test_one_fan_failing_does_not_block_the_other(self):
        calls, saved = self._tick({1: 4.0, 2: 4.0}, air_f=95.0, failing={1})
        self.assertEqual(calls, [(1, 10), (2, 10)])
        self.assertEqual(saved["wrote_ports"], [2])
        self.assertIn("timed out", saved["error"])

    def test_fan_left_behind_is_brought_to_target(self):
        calls, saved = self._tick({1: 9.0, 2: 10.0}, air_f=95.0)
        self.assertEqual(calls, [(1, 10)])
        self.assertEqual(saved["wrote_ports"], [1])

    def test_hottest_input_drives_and_raises_immediately(self):
        st = {"lower_since": None}
        inputs = fan_control.collect_inputs(self.snapshot(air_f=85.0, gpus=[82]), self.CFG)
        target, driver, _ = fan_control.decide(inputs, 6, self.CFG, 0, st)
        self.assertEqual(driver["name"], "atp-gpu01")   # 82 C -> demand 12/13
        self.assertEqual(target, 10)

    def test_lowers_one_step_only_after_hold(self):
        st = {"lower_since": None}
        inputs = fan_control.collect_inputs(self.snapshot(air_f=80.0, z11=70.0), self.CFG)
        self.assertEqual(fan_control.decide(inputs, 8, self.CFG, 0, st)[0], 8)      # starts holding
        self.assertEqual(fan_control.decide(inputs, 8, self.CFG, 300, st)[0], 8)    # still holding
        self.assertEqual(fan_control.decide(inputs, 8, self.CFG, 601, st)[0], 7)    # one step down

    def test_fail_safe_when_everything_is_stale(self):
        inputs = fan_control.collect_inputs(self.snapshot(age=3600), self.CFG)
        target, driver, reason = fan_control.decide(inputs, 5, self.CFG, 0, {"lower_since": None})
        self.assertEqual((target, driver), (10, None))
        self.assertIn("fail safe", reason)


class Alerts(unittest.TestCase):
    def test_hold_remind_resolve(self):
        st, hold = {}, {"down": 600}
        p = [("down:Z11-1", "down", "Z11-1 is not running")]
        self.assertEqual(alerts.evaluate(p, 0, st, hold, 3600)[0], [])          # just started
        self.assertEqual(alerts.evaluate(p, 599, st, hold, 3600)[0], [])        # still holding
        self.assertEqual(alerts.evaluate(p, 600, st, hold, 3600)[0], ["⚠️ Z11-1 is not running"])
        self.assertEqual(alerts.evaluate(p, 900, st, hold, 3600)[0], [])        # no repeat yet
        self.assertEqual(alerts.evaluate(p, 4200, st, hold, 3600)[0], ["⏰ still: Z11-1 is not running"])
        msgs, active = alerts.evaluate([], 4300, st, hold, 3600)
        self.assertEqual((msgs, active), (["✅ resolved: Z11-1 is not running"], []))

    def test_blip_never_alerts(self):
        st = {}
        alerts.evaluate([("down:x", "down", "x down")], 0, st, {"down": 600}, 3600)
        self.assertEqual(alerts.evaluate([], 120, st, {"down": 600}, 3600)[0], [])  # cleared before hold

    def test_problems(self):
        fleet = {"machines": [
            {"name": "Z11-1", "kind": "asic", "running": False, "status": "dead", "sources": ["lan"], "stale_sources": []},
            {"name": "DG1", "kind": "asic", "running": False, "status": "off", "sources": ["powerpool"],
             "stale_sources": [], "inventory_status": "inactive"},
            {"name": "LINUX_1c62", "kind": "rental_server", "running": True, "status": "online, not rented",
             "sources": ["clore"], "stale_sources": []}],
            "sources": [{"source": "pdu", "configured": 1, "state": "error", "last_error": "timed out"}]}
        snap = {"machines": [], "accounts": [
            {"account_key": "gputemps:rig58FCFE", "data": {"name": "rig58FCFE", "temps_c": [77, 80],
                                                          "hotspot_temps_c": [96, 103]}}]}
        keys = {k for k, _, _ in alerts._problems(fleet, snap)}
        self.assertEqual(keys, {"down:Z11-1", "rental:LINUX_1c62", "source:pdu", "temp:rig58FCFE:hotspot"})
        fleet["summary"] = {"basement_power": {"missing": ["apc"], "pdus": ["chatsworth"]}}
        keys = {k for k, _, _ in alerts._problems(fleet, snap)}
        self.assertIn("pdu:apc", keys)
        self.assertNotIn("pdu:chatsworth", keys)


class Demand(unittest.TestCase):
    def test_projection_and_status(self):
        t = datetime(2026, 11, 11, 3, 30, tzinfo=timezone.utc)   # half way through the hour
        pts = [{"net_grid_w": 14000}, {"net_grid_w": 14000}]
        ok = view.demand_status(15.28, 14000, pts, now=t)
        self.assertEqual((ok["projected_kw"], ok["status"]), (14.0, "ok"))
        close = view.demand_status(15.28, 15600, pts, now=t)    # (14 + 15.6) / 2 = 14.8, 0.48 kW left
        self.assertEqual((close["projected_kw"], close["status"]), (14.8, "close"))
        over = view.demand_status(15.28, 17000, pts, now=t)     # 15.5 > peak
        self.assertEqual(over["status"], "over")
        self.assertIsNone(view.demand_status(15.0, None, [], now=t))

    def test_alert_needs_ten_minutes_into_the_hour(self):
        def fleet(minutes):
            return {"machines": [], "sources": [], "summary": {"demand": {
                "status": "over", "minutes_into_hour": minutes, "projected_kw": 16, "peak_kw": 15}}}
        snap = {"machines": [], "accounts": []}
        self.assertEqual(alerts._problems(fleet(3), snap), [])
        self.assertEqual([k for k, _, _ in alerts._problems(fleet(20), snap)], ["demand:hour"])


class Solar(unittest.TestCase):
    def test_credit_uses_mining_share_of_house(self):
        realtime = {"solar_w": 3000, "house_w": 11000, "net_grid_w": 8000,
                    "last24h": {"hours": 24, "house_kwh": 250, "crypto_kwh": 216, "solar_kwh": 48}}
        # meter 9 kW of which 1.5 kW is not mining -> mining is 5/6 of the crypto circuits
        s = view.solar_summary(realtime, {"measured_w": 9000, "non_mining_w": 1500}, 0.1)
        self.assertAlmostEqual(s["mining_kwh_24h"], 180.0)
        self.assertAlmostEqual(s["mining_share"], 0.72)
        self.assertAlmostEqual(s["mining_solar_credit_usd_day"], round(48 * 0.72 * 0.1, 2))


class History(unittest.TestCase):
    def test_fan_rule_in_force_is_kept_with_each_reading(self):
        fleet = {"summary": {"fan_control": {"limits": {"air_f": [74.0, 80.0], "min": 2, "max": 7}}}}
        self.assertEqual(history.compact(fleet)["fan_limits"],
                         {"air_start_f": 74.0, "air_full_f": 80.0, "min": 2, "max": 7})
        self.assertEqual(history.compact({"summary": {}})["fan_limits"], {})

    def test_compact_and_store(self):
        store.init_db()
        fleet = {"summary": {"running": 3, "machines": 4, "expected_usd_day": 80.123, "power_usd_day": 50,
                             "demand_usd_day": 4, "net_loaded_usd_day": 26.1,
                             "home_power": {"measured_w": 9000, "accounted_w": 5000, "non_mining_w": 1500},
                             "solar": {"solar_w": 3000, "house_w": 11000, "mining_solar_credit_usd_day": 3.2},
                             "pdus": [{"name": "apc", "total_w": 2700}, {"name": "bad", "error": "timeout"}],
                             "fan_control": {"target": 8, "driver": {"name": "Z11-2"},
                                             "inputs": [{"name": "Z11-2", "value": 79.0, "stale": False},
                                                        {"name": "rig", "value": 70.0, "stale": True}]}},
                 "machines": [{"kind": "asic", "running": True, "algorithm": "scrypt", "hashrate_hs": 5e9},
                              {"kind": "asic", "running": True, "algorithm": "scrypt", "hashrate_hs": 1e9},
                              {"kind": "overhead", "running": None}]}
        c = history.compact(fleet)
        self.assertEqual(c["expected_usd_day"], 80.12)
        self.assertEqual(c["pdus_w"], {"apc": 2700})
        self.assertEqual(c["hashrate_hs"], {"scrypt": 6e9})
        self.assertEqual((c["fan_target"], c["fan_driver"], c["temps"]), (8, "Z11-2", {"Z11-2": 79.0}))
        store.record_snapshot(c, ts=iso(60))
        pts = history.series(1)["points"]
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0]["meter_w"], 9000)

    def test_rig_temps_keep_fan_excluded_rigs_and_drop_stale(self):
        snap = {"accounts": [
                    {"account_key": "gputemps:rig58FCFE", "fetched_at": iso(60),
                     "data": {"name": "rig58FCFE", "temps_c": [69.0, 73.0, None],
                              "hotspot_temps_c": [88.0, 93.0], "mem_temps_c": [None]}},
                    {"account_key": "gputemps:atp-gpu01", "fetched_at": iso(3600 * 24),
                     "data": {"name": "atp-gpu01", "temps_c": [70.0]}},
                    {"account_key": "gputemps:bad", "fetched_at": iso(60),
                     "data": {"name": "bad", "temps_c": [50.0], "error": "ssh failed"}}],
                "machines": [{"name": "Z15", "temp_max": 84.0, "fetched_at": iso(60)},
                             {"name": "old", "temp_max": 60.0, "fetched_at": iso(3600)},
                             {"name": "rig58FCFE", "temp_max": 10.0, "fetched_at": iso(60)}]}
        self.assertEqual(history.rig_temps(snap),
                         {"rig58FCFE": 73.0, "rig58FCFE hotspot": 93.0, "Z15": 84.0})

    def test_hourly_rollup_keeps_rig_temp_averages_and_peaks(self):
        store.init_db()
        base = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
        for i, t in enumerate((70.0, 82.0, 74.0)):
            store.record_snapshot({"meter_w": 9000, "rig_temps": {"rig58FCFE": t}},
                                  ts=(base + timedelta(minutes=5 * i)).isoformat())
        history.rollup(now=base + timedelta(hours=1, minutes=5))
        row = store.read_hourly(base.isoformat())[0]
        data = row["data"] if "data" in row else row
        self.assertEqual(data["rig_temps"], {"rig58FCFE": 75.33})
        self.assertEqual(data["rig_temps_max"], {"rig58FCFE": 82.0})

    def test_hourly_rollup_backfills_and_is_permanent(self):
        store.init_db()
        base = datetime(2026, 11, 9, 10, tzinfo=timezone.utc)
        for i in range(30):  # 10:00-12:25 every 5 min
            store.record_snapshot({"meter_w": 9000 + 100 * (i % 12), "net_loaded_usd_day": 20.0},
                                  ts=(base + timedelta(minutes=5 * i)).isoformat())
        with store.connect() as c:
            c.execute("INSERT INTO samples VALUES (?,?,?,?,?)",
                      ("lan:Z11-1", (base + timedelta(minutes=7)).isoformat(), 1.1e5, 1246, 1))
        self.assertEqual(history.rollup(now=base + timedelta(hours=2, minutes=30)), 2)  # 12:00 still open
        h10 = [h for h in store.read_hourly("0000") if h["ts"].startswith("2026-11-09T10")][0]
        self.assertEqual(h10["points"], 12)
        self.assertEqual((h10["meter_w_max"], h10["meter_w_min"]), (10100, 9000))
        self.assertAlmostEqual(h10["meter_kwh"], 9.55)
        self.assertEqual(h10["machines"]["lan:Z11-1"]["watts"], 1246)
        self.assertEqual(history.rollup(now=base + timedelta(hours=2, minutes=30)), 0)  # idempotent

    def test_bucket_average(self):
        t0 = datetime(2026, 11, 9, tzinfo=timezone.utc)
        pts = [{"ts": (t0 + timedelta(minutes=5 * i)).isoformat(), "meter_w": 1000 * i,
                "pdus_w": {"apc": 100 * i}} for i in range(4)]
        out = history._bucket_avg(pts, 600)  # two 10-minute buckets
        self.assertEqual([p["meter_w"] for p in out], [500, 2500])
        self.assertEqual(out[1]["pdus_w"], {"apc": 250})


class Tariff(unittest.TestCase):
    START = "2026-11-01T06:00:00"  # Nov 1 00:00 Denver (MDT -> MST on Nov 1, still 06:00Z at midnight)

    def hours(self, n, kw=10.0, bump=None):
        """n hourly rows from the period start; bump = {utc hour index: kW}."""
        base = datetime(2026, 11, 1, 6, tzinfo=timezone.utc)
        out = []
        for i in range(n):
            t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:00:00")
            out.append([t, (bump or {}).get(i, kw) * 1000])
        return out

    def test_onpeak_uses_denver_time(self):
        # 23:00Z on Nov 2 is 16:00 MST (on-peak); 22:00Z is 15:00 (off)
        self.assertTrue(tariff.is_onpeak(datetime(2026, 11, 2, 23, tzinfo=timezone.utc)))
        self.assertFalse(tariff.is_onpeak(datetime(2026, 11, 2, 22, tzinfo=timezone.utc)))

    def test_peaks_split_any_and_onpeak(self):
        rows = self.hours(48, bump={7: 15.0, 41: 12.0})  # 13:00Z Nov1 (07:00 local), 23:00Z Nov2 (16:00)
        pk = tariff.peaks(tariff.parse_hours(rows))
        self.assertEqual(pk["any"]["kw"], 15.0)
        self.assertEqual(pk["onpeak"]["kw"], 12.0)

    def test_ct_never_costs_more_than_c(self):
        for bump in ({7: 15.0, 41: 12.0}, {41: 15.0}, {}):
            info = tariff.summarize("C", self.hours(72, bump=bump), self.START, 720, 0.00379, 0.067,
                                    now=datetime(2026, 11, 4, tzinfo=timezone.utc))
            by = {p["code"]: p for p in info["plans"]}
            self.assertLessEqual(by["CT"]["month_usd"], by["C"]["month_usd"] + 0.01)
        # Peak outside 4-8 PM: CT saves 7.53 x (15 - 12) x 1.067
        info = tariff.summarize("C", self.hours(72, bump={7: 15.0, 41: 12.0}), self.START, 720, 0, 0.067,
                                now=datetime(2026, 11, 4, tzinfo=timezone.utc))
        by = {p["code"]: p for p in info["plans"]}
        self.assertAlmostEqual(by["C"]["month_usd"] - by["CT"]["month_usd"], 7.53 * 3 * 1.067, places=1)

    def test_flat_load_matches_hand_calc_on_c(self):
        info = tariff.summarize("C", self.hours(720, kw=10.0), self.START, 720, 0.00379, 0.067,
                                now=datetime(2026, 12, 1, tzinfo=timezone.utc))
        c = next(p for p in info["plans"] if p["code"] == "C")
        expect = (20 + 7200 * 0.08907 + 10 * 15.38 + 7200 * 0.00379) * 1.067
        self.assertAlmostEqual(c["month_usd"], expect, places=1)
        self.assertEqual(info["schedule"], "C")
        self.assertEqual(info["plans"][0]["code"], info["cheapest"])

    def test_unfinished_hour_cannot_set_the_peak(self):
        start = datetime.fromisoformat(self.START).replace(tzinfo=timezone.utc)
        rows = self.hours(72, bump={71: 17.0, 40: 14.6})
        info = tariff.summarize("C", rows, self.START, 720, 0, 0, now=start + timedelta(hours=71, minutes=5))
        self.assertEqual(info["peaks"]["any"]["kw"], 14.6)
        info = tariff.summarize("C", rows, self.START, 720, 0, 0, now=start + timedelta(hours=72))
        self.assertEqual(info["peaks"]["any"]["kw"], 17.0)

    def test_projection_and_floor_peak(self):
        # 72 of 720 hours seen -> energy x10; an earlier 16 kW peak from the dashboard is honoured
        info = tariff.summarize("C", self.hours(72, kw=10.0), self.START, 720, 0, 0, peak_floor_kw=16.0,
                                now=datetime(2026, 11, 4, tzinfo=timezone.utc))
        c = next(p for p in info["plans"] if p["code"] == "C")
        self.assertEqual(c["kwh"], 7200)
        self.assertAlmostEqual(c["demand_usd"], 16.0 * 15.38, places=1)
        self.assertEqual(info["peaks"]["any"]["kw"], 16.0)

    def test_2027_rates_apply_by_period_date(self):
        jan = datetime(2027, 1, 1, 7, tzinfo=timezone.utc)
        self.assertEqual(tariff.rates_for("C", jan)[1]["d_any"], 16.57)
        self.assertEqual(tariff.rates_for("C", jan - timedelta(hours=8))[1]["d_any"], 15.38)

    def test_billed_peaks_now_ct_adds_onpeak_in_window(self):
        pk = {"any": {"kw": 15.0}, "onpeak": {"kw": 12.0}}
        on = datetime(2026, 11, 2, 23, 30, tzinfo=timezone.utc)
        off = datetime(2026, 11, 2, 18, tzinfo=timezone.utc)
        self.assertEqual([b["which"] for b in tariff.billed_peaks_now("CT", on, pk)], ["any", "onpeak"])
        self.assertEqual([b["which"] for b in tariff.billed_peaks_now("CT", off, pk)], ["any"])
        self.assertEqual([b["which"] for b in tariff.billed_peaks_now("A", off, pk)], [])
        self.assertGreater(tariff.marginal_kwh("AT", on, 0, 0), tariff.marginal_kwh("AT", off, 0, 0))


if __name__ == "__main__":
    unittest.main()


class Books(unittest.TestCase):
    """Money and history that must survive: ledger, daily account copies, machine events."""

    def setUp(self):
        store.init_db()

    def test_powerpool_earnings_to_ledger(self):
        raw = {"earnings": [
            {"earning_timestamp": "2026-11-20", "usd_value": 50.98,
             "coins": [{"coin_ticker": "USDC", "coin_balance": 25.49},
                       {"coin_ticker": "BTC", "coin_balance": 0.00042}]},
            {"earning_timestamp": None, "coins": []}]}
        rows = powerpool.earnings_to_ledger(raw)
        self.assertEqual([r["entry_id"] for r in rows], ["2026-11-20:USDC", "2026-11-20:BTC"])
        self.assertAlmostEqual(sum(r["usd"] for r in rows), 50.98)
        self.assertEqual(powerpool.earnings_to_ledger(None), [])
        self.assertEqual(powerpool.earnings_to_ledger(["bad"]), [])

    def test_ledger_upsert_is_idempotent(self):
        e = {"source": "test", "entry_id": "d1", "ts": "2026-01-01", "kind": "earning",
             "coin": "BTC", "amount": 1.0, "usd": 10.0}
        store.add_ledger([e])
        store.add_ledger([{**e, "usd": 12.0}])
        rows = [r for r in store.read_ledger() if r["source"] == "test"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["usd"], 12.0)

    def test_account_daily_keeps_last_copy_per_day(self):
        store.upsert_account("t:acct", "t", {"balance": 1})
        store.upsert_account("t:acct", "t", {"balance": 2})
        with store.connect(readonly=True) as conn:
            rows = conn.execute("SELECT data FROM account_daily WHERE account_key='t:acct'").fetchall()
        self.assertEqual([r["data"] for r in rows], ['{"balance": 2}'])

    def test_machine_events_only_on_change(self):
        m = {"machine_key": "t:m1", "source": "t", "name": "m1", "running": True, "status": "hashing"}
        store.upsert_machines([m])
        with mock.patch.object(store, "utcnow", return_value="2099-01-01T00:00:01+00:00"):
            store.upsert_machines([m])                                   # unchanged: no event
        with mock.patch.object(store, "utcnow", return_value="2099-01-01T00:00:02+00:00"):
            store.upsert_machines([{**m, "running": False, "status": "offline"}])
        ev = [e for e in store.read_machine_events() if e["machine_key"] == "t:m1"]
        self.assertEqual([(e["running"], e["prev_running"]) for e in ev], [(1, None), (0, 1)])


class Parked(unittest.TestCase):
    def test_labels(self):
        self.assertIsNone(view.parked_label(None))
        self.assertIsNone(view.parked_label({"status": "active"}))
        self.assertEqual(view.parked_label({"lifecycle": "for_sale"}), "for sale")
        self.assertEqual(view.parked_label({"status": "inactive"}), "marked inactive")

    def test_parked_rig_no_alert_and_labelled(self):
        state = {"sources": [], "accounts": [], "machines": [
            {"machine_key": "clore:x", "source": "clore", "name": "LINUX_abc", "kind": "rental_server",
             "location": "clore", "running": False, "status": "offline", "extra": {},
             "fetched_at": iso(10)}]}
        inv = [{"id": 9, "name": "atp-gpu01", "aliases": ["LINUX_abc"], "location_id": "h",
                "wattage": 1000, "status": "active", "lifecycle": "for_sale"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        row = f["machines"][0]
        self.assertEqual(row["status"], "off (for sale)")
        self.assertEqual(alerts._problems(f, {"machines": [], "accounts": []}), [])

    def test_hidden_clore_server_is_parked_not_alerted(self):
        # Rig moved to Vast; its old Clore server is hidden and offline on purpose
        state = {"sources": [], "accounts": [], "machines": [
            {"machine_key": "clore:y", "source": "clore", "name": "LINUX_old", "kind": "rental_server",
             "location": "clore", "running": False, "status": "offline",
             "extra": {"visibility": "hidden"}, "fetched_at": iso(10)}]}
        inv = [{"id": 3, "name": "rig-c", "aliases": ["LINUX_old"], "location_id": "h",
                "wattage": 1000, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        row = f["machines"][0]
        self.assertEqual(row["parked"], "hidden on Clore")
        self.assertEqual(alerts._problems(f, {"machines": [], "accounts": []}), [])

    def test_server_clore_stopped_listing_is_parked_not_alerted(self):
        state = {"sources": [{"source": "clore", "configured": 1, "last_success": iso(10),
                              "last_attempt": iso(10), "last_error": None, "consecutive_failures": 0}],
                 "accounts": [], "machines": [
            {"machine_key": "clore:z", "source": "clore", "name": "LINUX_gone", "kind": "rental_server",
             "location": "clore", "running": False, "status": "offline", "extra": {},
             "fetched_at": iso(13 * 3600)}]}
        inv = [{"id": 4, "name": "rig-c", "aliases": ["LINUX_gone"], "location_id": "h",
                "wattage": 1000, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        row = f["machines"][0]
        self.assertEqual(row["parked"], "no longer listed on Clore")
        self.assertEqual(alerts._problems(f, {"machines": [], "accounts": []}), [])

    def test_clore_server_offline_while_still_listed_alerts(self):
        state = {"sources": [{"source": "clore", "configured": 1, "last_success": iso(10),
                              "last_attempt": iso(10), "last_error": None, "consecutive_failures": 0}],
                 "accounts": [], "machines": [
            {"machine_key": "clore:w", "source": "clore", "name": "LINUX_live", "kind": "rental_server",
             "location": "clore", "running": False, "status": "offline", "extra": {},
             "fetched_at": iso(10)}]}
        inv = [{"id": 5, "name": "rig-x", "aliases": ["LINUX_live"], "location_id": "h",
                "wattage": 1000, "status": "active"}]
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet(inv, [{"id": "h", "name": "home"}])
        self.assertIsNone(f["machines"][0]["parked"])
        self.assertTrue(alerts._problems(f, {"machines": [], "accounts": []}))

    def test_stale_worker_on_old_coin_does_not_hide_live_worker(self):
        # Same worker name on two Kryptex coins: an old PRL entry (stale, zero) and the live QTC one
        state = {"sources": [], "accounts": [], "machines": [
            {"machine_key": "kryptex:qtc:rig58", "source": "kryptex", "name": "rig58", "kind": "asic",
             "location": None, "running": True, "status": "online", "algorithm": "qtc",
             "hashrate_hs": 2.7e9, "extra": {"agent": "SRBMiner-MULTI/3.9.3"}, "fetched_at": iso(10)},
            {"machine_key": "kryptex:prl:rig58", "source": "kryptex", "name": "rig58", "kind": "asic",
             "location": None, "running": False, "status": "online", "algorithm": "prl",
             "hashrate_hs": 0.0, "extra": {"agent": "SRBMiner-MULTI/3.5.4"}, "fetched_at": iso(10 ** 6)}]}
        with mock.patch.object(view.store, "read_all", return_value=state):
            f = view.build_fleet([], [])
        row = next(r for r in f["machines"] if r["name"] == "rig58")
        self.assertTrue(row["running"])
        self.assertEqual(row["hashrate_hs"], 2.7e9)
        self.assertEqual(row["stale_sources"], [])
        self.assertEqual(row["detail"]["kryptex"]["agent"], "SRBMiner-MULTI/3.9.3")
        self.assertEqual(alerts._problems(f, {"machines": [], "accounts": []}), [])


class Prices(unittest.TestCase):
    def test_parse_chart_last_point_per_day_wins(self):
        from fleet import prices
        day_ms = 1795219200000  # 2026-11-21 00:00 UTC
        got = prices.parse_chart([[day_ms, 1.0], [day_ms + 3600_000, 2.0], ["bad"], [day_ms + 86400_000, 3]])
        self.assertEqual(got, {"2026-11-21": 2.0, "2026-11-22": 3.0})

    def test_save_and_price_on(self):
        from fleet import prices
        prices.save("TST", {"2026-11-01": 5.0, "2026-11-03": 7.0})
        self.assertEqual(prices.price_on("TST", "2026-11-02"), 5.0)   # nearest earlier day
        self.assertEqual(prices.price_on("TST", "2026-11-03"), 7.0)
        self.assertIsNone(prices.price_on("TST", "2026-10-01"))


class ManualLedger(unittest.TestCase):
    def test_parse_rows(self):
        from fleet.adapters import manual
        rows = [{"entry_id": "a", "ts": "2026-11-30", "kind": "Summary", "coin": "clore",
                 "amount": "110,995.20", "usd": "", "note": "x"},
                {"entry_id": "#comment", "ts": "", "kind": ""},
                {"entry_id": "b", "ts": "", "kind": "fee"},
                {"entry_id": "c", "ts": "2026-01-01", "kind": "gift"}]
        entries, errors = manual.parse_rows(rows)
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["coin"], entries[0]["amount"], entries[0]["usd"]), ("CLORE", 110995.2, None))
        self.assertEqual(len(errors), 2)


class VastPublic(unittest.TestCase):
    def test_parse_and_classify(self):
        self.assertEqual(vast.parse_public_machines("atp-gpu04=158441:1.00:1, bad, x=abc"),
                         [{"name": "atp-gpu04", "id": 158441, "price_gpu_hr": 1.0, "gpus": 1}])
        self.assertTrue(vast.gpu_memory_busy({"mem_used_mib": [90446], "mem_total_mib": [97887]}))
        self.assertFalse(vast.gpu_memory_busy({"mem_used_mib": [500], "mem_total_mib": [97887]}))
        self.assertIsNone(vast.gpu_memory_busy({"temps_c": [50]}))
        self.assertEqual(vast.classify_public(True, True)[:2], ("listed and not rented", True))
        self.assertTrue(vast.classify_public(False, True)[2])
        status, running, rented = vast.classify_public(False, False)
        self.assertEqual((running, rented), (True, True))
        self.assertIn("cards idle", status)
        self.assertIsNone(vast.classify_public(False, None)[1])
        self.assertEqual(vast.classify_public(True, True, 4, 4)[0], "listed and not rented")
        partial = vast.classify_public(True, True, 1, 4)
        self.assertTrue(partial[0].startswith("3/4 GPUs rented"))
        self.assertEqual(partial[1:], (True, True))

    def test_free_gpus_counts_distinct_cards(self):
        a = vast.VastAdapter()
        offers = [{"num_gpus": 1, "gpu_ids": [3]}, {"num_gpus": 2, "gpu_ids": [1, 2]},
                  {"num_gpus": 4, "gpu_ids": [1, 2, 3, 4]}]
        with mock.patch.object(a, "get_json", side_effect=[{"offers": offers}, {"offers": []}]):
            self.assertEqual(a._free_gpus(161892), 4)
        with mock.patch.object(a, "get_json", side_effect=[{"offers": []}, None]):
            self.assertEqual(a._free_gpus(161892), 0)

    def test_partly_rented_rig_counts_only_rented_cards(self):
        a = vast.VastAdapter()
        with mock.patch.object(vast.settings, "VAST_API_KEY", ""), \
             mock.patch.object(vast.settings, "VAST_PUBLIC_MACHINES", "atp-gpu03=159562:0.15:4"), \
             mock.patch.object(a, "_free_gpus", return_value=1), \
             mock.patch.object(vast.store, "read_account", return_value=None):
            m = a.poll()["machines"][0]
        self.assertTrue(m["status"].startswith("3/4 GPUs rented"))
        self.assertAlmostEqual(m["extra"]["est_usd_day"], 0.15 * 3 * 24)
        self.assertEqual(m["extra"]["rented_gpus"], 3)

    def test_parse_nvidia_memory_columns(self):
        got = gpu_temps.parse_nvidia("0, 47, N/A, 25.26, 90446, 97887\n")
        self.assertEqual((got["mem_used_mib"], got["mem_total_mib"]), ([90446.0], [97887.0]))
        self.assertNotIn("mem_used_mib", gpu_temps.parse_nvidia("0, 47, N/A, 25.26\n"))

    def _poll(self, listed, temps):
        a = vast.VastAdapter()
        with mock.patch.object(vast.settings, "VAST_API_KEY", ""), \
             mock.patch.object(vast.settings, "VAST_PUBLIC_MACHINES", "atp-gpu04=158441:1.00:1"), \
             mock.patch.object(a, "_free_gpus", return_value=1 if listed else 0), \
             mock.patch.object(vast.store, "read_account", return_value=temps):
            return a.poll()["machines"][0]

    def test_status_before_the_bracket_has_no_comma(self):
        # Home Assistant joins rigs with ", "; a comma inside one rig's status breaks readers.
        for args in [(True, True), (True, True, 1, 4), (True, True, 4, 4), (False, True),
                     (False, False), (False, None)]:
            self.assertNotIn(",", vast.classify_public(*args)[0].split(" (")[0])

    def test_one_reading_of_a_freed_card_does_not_count(self):
        self.assertEqual(vast.steady_free(1, None, None), 1)      # first reading
        self.assertEqual(vast.steady_free(0, 1, 1), 0)            # more rented: at once
        self.assertEqual(vast.steady_free(4, 0, 0), 0)            # freed once: wait
        self.assertEqual(vast.steady_free(4, 4, 0), 4)            # freed twice in a row: real
        self.assertEqual(vast.steady_free(1, 4, 0), 1)

    def test_public_poll(self):
        m = self._poll(False, {"mem_used_mib": [90446], "mem_total_mib": [97887]})
        self.assertTrue(m["status"].startswith("rented"))
        self.assertEqual(m["extra"]["est_usd_day"], 24.0)
        m = self._poll(True, None)
        self.assertEqual((m["status"], m["extra"]["est_usd_day"]), ("listed and not rented", None))


class FanShadow(unittest.TestCase):
    MAIN = {"min": 2, "max": 7, "down_hold_s": 600, "asic_c": (70.0, 85.0), "exclude": [], "stale_s": 600}

    def run_law(self, temps_f, gpu_c=None, start=6, air_fresh=True, step_s=60):
        cfg, state, out = fan_shadow.config(self.MAIN), {}, None
        for n, t in enumerate(temps_f):
            climate = {"temp_f": t, "dew_point_c": 5.0, "fetched_at": iso(30 if air_fresh else 3600)}
            inputs = []
            if gpu_c is not None:
                inputs = [{"name": "rig", "kind": "gpu", "value": gpu_c, "unit": "°C", "stale": False,
                           "demand": fan_control.ramp(gpu_c, *cfg["gpu_c"])}]
            out = fan_shadow.decide(climate, inputs, cfg, n * step_s, state, start)
        return out

    def test_cold_room_steps_down_slowly_to_cold_minimum(self):
        r = self.run_law([66.0] * 5)
        self.assertEqual((r["target"], r["reason"]), (6, "below cold floor"))  # holding 10 min
        r = self.run_law([66.0] * 80)
        self.assertEqual(r["target"], 1)

    def test_warm_room_ramps_up_limited_rate(self):
        r = self.run_law([86.0] * 3, start=2)
        self.assertLessEqual(r["target"], 4)          # +2 per 2 min at most
        r = self.run_law([86.0] * 30, start=2)
        self.assertEqual(r["target"], 7)

    def test_gpu_near_limit_overrides_cold_room(self):
        r = self.run_law([66.0] * 2, gpu_c=86.0, start=2)
        self.assertEqual((r["target"], r["reason"]), (7, "emergency: hardware at limit"))
        r = self.run_law([66.0] * 2, gpu_c=83.0, start=2)
        self.assertEqual(r["reason"], "hardware override")
        self.assertGreaterEqual(r["target"], 4)

    def test_hot_air_emergency_and_stale_probe_fallback(self):
        self.assertEqual(self.run_law([96.0], start=2)["target"], 7)
        r = self.run_law([66.0] * 30, air_fresh=False, start=2)
        self.assertEqual((r["target"], r["reason"]), (5, "all sensors stale: fallback 5"))


class ReviewFixes(unittest.TestCase):
    """2026-12-26 code review, items 6 and 8 to 14."""

    RATES = {"account_key": "powerpool:payrates", "source": "powerpool", "fetched_at": iso(10),
             "data": {"rates": {"equihash": {"btc_per_hs_day": 1e-9, "units": "BTC/GSol/s"}},
                      "prices": {"BTC": 50000.0}}}
    OK = [{"source": "powerpool", "configured": 1, "consecutive_failures": 0, "last_success": iso(10)},
          {"source": "lan", "configured": 1, "consecutive_failures": 0, "last_success": iso(10)}]

    def lan(self, age=10):
        return {"machine_key": "lan:Z9", "source": "lan", "name": "Z9", "kind": "asic", "location": "home",
                "running": True, "status": "hashing", "hashrate_hs": 100000.0, "watts": 1000.0,
                "extra": {}, "fetched_at": iso(age)}

    def pool(self, hs=95000.0, age=10):
        return {"machine_key": "powerpool:Z9:equihash", "source": "powerpool", "name": "Z9", "kind": "asic",
                "algorithm": "equihash", "running": hs > 0, "status": "hashing" if hs else "no hashrate",
                "hashrate_hs": hs, "extra": {}, "fetched_at": iso(age)}

    def build(self, machines, sources=None, inv=None):
        state = {"sources": self.OK if sources is None else sources, "accounts": [self.RATES],
                 "machines": machines}
        with mock.patch.object(view.store, "read_all", return_value=state), \
                mock.patch.object(view.bills, "summary", return_value=None):
            return view.build_fleet(inv or [], [{"id": "h", "name": "home"}])

    # 6: wrong pool
    def test_healthy_miner_earns_from_pool_hashrate(self):
        row = self.build([self.lan(), self.pool()])["machines"][0]
        self.assertFalse(row["pool_mismatch"])
        self.assertAlmostEqual(row["expected_usd_day"], 95000 * 1e-9 * 50000)
        self.assertEqual(row["income_quality"], "pool")

    def test_miner_hashing_but_pool_sees_nothing(self):
        f = self.build([self.lan(), self.pool(hs=0.0)])
        row = f["machines"][0]
        self.assertTrue(row["pool_mismatch"])
        self.assertEqual(row["status"], "hashing, but the pool sees nothing")
        self.assertIsNone(row["expected_usd_day"])
        self.assertIn("pool:Z9", {k for k, _, _ in alerts._problems(f, {"machines": [], "accounts": []})})

    def test_pool_crediting_under_half_is_flagged_and_income_is_what_the_pool_sees(self):
        row = self.build([self.lan(), self.pool(hs=40000.0)])["machines"][0]
        self.assertTrue(row["pool_mismatch"])
        self.assertEqual(row["status"], "hashing, but the pool sees only 40%")
        self.assertAlmostEqual(row["expected_usd_day"], 40000 * 1e-9 * 50000)
        self.assertFalse(self.build([self.lan(), self.pool(hs=60000.0)])["machines"][0]["pool_mismatch"])
        dip = {**self.pool(hs=40000.0), "extra": {"hashrate_avg_hs": 96000.0}}   # a short dip, average fine
        self.assertFalse(self.build([self.lan(), dip])["machines"][0]["pool_mismatch"])

    def test_worker_dropped_off_a_healthy_pool_is_a_mismatch_but_a_pool_outage_is_not(self):
        gone = [self.lan(), self.pool(age=7200)]
        self.assertTrue(self.build(gone)["machines"][0]["pool_mismatch"])
        down = [{"source": "powerpool", "configured": 1, "consecutive_failures": 3, "last_success": iso(7200)}]
        self.assertFalse(self.build(gone, down)["machines"][0]["pool_mismatch"])

    def test_no_pool_worker_at_all_is_labelled_an_estimate(self):
        inv = [{"id": 1, "name": "Z9", "algorithm": "equihash", "location_id": "h", "status": "active"}]
        row = self.build([self.lan()], inv=inv)["machines"][0]
        self.assertEqual(row["income_quality"], "estimate")
        self.assertTrue(row["expected_basis"].startswith("ESTIMATE"))
        self.assertFalse(row["pool_mismatch"])

    # 8: dead readings
    def test_leftover_name_is_dropped_but_inventory_machines_stay(self):
        old = self.pool(age=8 * 86400)
        self.assertEqual(self.build([old])["machines"], [])
        inv = [{"id": 1, "name": "Z9", "location_id": "h", "status": "active"}]
        self.assertEqual([r["name"] for r in self.build([old], inv=inv)["machines"]], ["Z9"])

    def test_running_machine_with_no_data_for_hours_is_unknown_and_earns_nothing(self):
        f = self.build([self.pool(age=3 * 3600)], sources=[])
        row = f["machines"][0]
        self.assertIsNone(row["running"])
        self.assertEqual(row["status"], "no data for 3 h")
        self.assertIsNone(row["expected_usd_day"])
        self.assertIsNone(f["summary"]["expected_usd_day"])
        self.assertIn("down:Z9", {k for k, _, _ in alerts._problems(f, {"machines": [], "accounts": []})})
        short = self.build([self.pool(age=1200)], sources=[])["machines"][0]   # a short gap still counts
        self.assertTrue(short["running"])
        self.assertIsNotNone(short["expected_usd_day"])

    def test_reader_outage_is_not_a_machine_fault(self):
        down = [{"source": "powerpool", "configured": 1, "consecutive_failures": 4,
                 "last_success": iso(3 * 3600), "last_error": "HTTP 502"}]
        f = self.build([self.pool(age=3 * 3600)], sources=down)
        row = f["machines"][0]
        self.assertEqual(row["reader_down"], ["powerpool"])
        self.assertEqual(row["status"], "last seen running; the powerpool reader has been down for 3 h")
        self.assertIsNone(row["expected_usd_day"])
        problems = {k: m for k, _, m in alerts._problems(f, {"machines": [], "accounts": []})}
        self.assertNotIn("down:Z9", problems)
        self.assertIn("Not a machine fault: Z9 was running when last seen", problems["source:powerpool"])
        early = self.build([self.pool(age=1200)], sources=down)
        self.assertEqual(early["machines"][0]["reader_down"], ["powerpool"])
        self.assertNotIn("down:Z9", {k for k, _, _ in alerts._problems(early, {"machines": [], "accounts": []})})
        healthy = self.build([self.pool(age=3 * 3600)])["machines"][0]
        self.assertEqual(healthy["reader_down"], [])
        self.assertEqual(healthy["status"], "no data for 3 h")

    def test_alert_messages_are_kept_with_their_times(self):
        saved = {}
        with mock.patch.object(alerts.store, "read_account", side_effect=lambda k: saved.get(k)), \
                mock.patch.object(alerts.store, "upsert_account",
                                  side_effect=lambda k, s, d: saved.__setitem__(k, d)):
            alerts.record(["a"], 0)
            alerts.record(["b"] * (alerts.LOG_KEEP + 5), 60)
        events = saved["alerts:log"]["events"]
        self.assertEqual(len(events), alerts.LOG_KEEP)
        self.assertEqual(events[-1], {"at": "1970-01-01T00:01:00Z", "text": "b"})

    # 9: Kryptex
    def test_kryptex_keeps_last_good_rate_for_a_day(self):
        now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
        good = {"usd_per_hs_day": 1e-9, "price_usd": 2.0, "as_of": "2026-12-26T06:00:00+00:00"}
        kept = kryptex.keep_last_good({}, {"qtc": good}, {"qtc"}, now)
        self.assertEqual((kept["qtc"]["usd_per_hs_day"], kept["qtc"]["kept"]), (1e-9, True))
        old = {**good, "as_of": "2026-12-25T06:00:00+00:00"}
        self.assertEqual(kryptex.keep_last_good({}, {"qtc": old}, {"qtc"}, now), {})
        fresh = {"qtc": {"usd_per_hs_day": 2e-9}}
        self.assertEqual(kryptex.keep_last_good(fresh, {"qtc": good}, {"qtc"}, now), fresh)
        self.assertEqual(kryptex.keep_last_good({}, {"prl": good}, {"qtc"}, now), {})  # coin no longer mined

    # 10: fans
    def test_fans_hold_while_a_working_rig_cannot_be_read(self):
        def snap(running):
            return {"machines": [{"name": "atp-v100-ab12cd", "source": "kryptex", "location": None,
                                  "running": running, "temp_max": None, "extra": {}, "fetched_at": iso(10)}],
                    "accounts": [
                {"account_key": "climate:basement", "fetched_at": iso(10), "data": {"temp_f": 70.0}},
                {"account_key": "gputemps:atp-v100", "fetched_at": iso(10),
                 "data": {"name": "atp-v100", "error": "timeout"}},
                {"account_key": "gputemps:gone", "fetched_at": iso(9 * 86400),
                 "data": {"name": "gone", "temps_c": [99]}}]}
        cfg = FanControl.CFG
        inputs = fan_control.collect_inputs(snap(True), cfg)
        self.assertNotIn("gone", {i["name"] for i in inputs})
        st = {"lower_since": None}
        for t in (0, 700, 1400):
            target, _, reason = fan_control.decide(inputs, 8, cfg, t, st)
            self.assertEqual(target, 8)
        self.assertIn("can't read atp-v100", reason)
        off = fan_control.collect_inputs(snap(False), cfg)       # rig is off: nothing to protect
        st = {"lower_since": None}
        fan_control.decide(off, 8, cfg, 0, st)
        self.assertEqual(fan_control.decide(off, 8, cfg, 700, st)[0], 7)

    def test_fan_inputs_survive_a_malformed_temperature_list(self):
        snap = {"accounts": [], "machines": [{"name": "rigx", "source": "kryptex", "location": "home",
                                              "running": True, "temp_max": None,
                                              "extra": {"gpu_temps_c": [None, "n/a"]}, "fetched_at": iso(10)}]}
        self.assertEqual(fan_control.collect_inputs(snap, FanControl.CFG), [])

    # 11 and 13: alerts
    def test_alert_state_survives_a_restart(self):
        store.init_db()
        down = {"machines": [{"name": "Z9", "kind": "asic", "running": False, "status": "dead",
                              "sources": ["lan"], "stale_sources": []}]}
        with mock.patch.object(alerts, "_state", {}), mock.patch.object(alerts, "_loaded", False), \
                mock.patch.object(alerts, "channels", return_value=[]):
            alerts.tick(down)
            since = alerts._state["down:Z9"]["since"]
        with mock.patch.object(alerts, "_state", {}), mock.patch.object(alerts, "_loaded", False), \
                mock.patch.object(alerts, "channels", return_value=[]):
            alerts.tick(down)                                    # "restarted": memory is empty
            self.assertEqual(alerts._state["down:Z9"]["since"], since)

    def test_send_errors_never_carry_the_webhook_address(self):
        err = alerts.scrub("404 Client Error: Not Found for url: https://example.invalid/hook/made-up-key")
        self.assertNotIn("made-up-key", err)
        self.assertIn("404", err)

    # 12: a bill period across a price change
    def test_period_across_jan_1_is_prorated_by_hours(self):
        start = datetime(2026, 12, 2, 7, tzinfo=timezone.utc)           # Dec 2 00:00 Denver
        hours = [(start + timedelta(hours=i), 10.0) for i in range(100)]
        n = 34 * 24                                                      # Dec 2 to Jan 5
        bill = tariff.plan_bill("C", hours, start, n, 0, 0)
        dec = 30 * 24 / n
        expect = (dec * 20 + (1 - dec) * 21.55 + 10 * n * (dec * 0.08907 + (1 - dec) * 0.09597)
                  + 10 * (dec * 15.38 + (1 - dec) * 16.57))
        self.assertAlmostEqual(bill["month_usd"], expect, places=1)
        self.assertEqual([e for e, _ in bill["rate_shares"]], ["2026-01-01", "2027-01-01"])
        one = tariff.plan_bill("C", hours, start, 24 * 20, 0, 0)        # ends before Jan 1
        self.assertIsNone(one["rate_shares"])
        self.assertEqual(one["rates_effective"], "2026-01-01")

    # 14 and the short feed
    def test_zero_dashboard_rate_means_unknown_not_free(self):
        state = {"sources": [], "machines": [self.lan()], "accounts": [self.RATES, {
            "account_key": "electricity:rates", "source": "electricity", "fetched_at": iso(10),
            "data": {"marginal_energy_rate": 0.0, "demand_rate_with_tax": 0.0}}]}
        with mock.patch.object(view.store, "read_all", return_value=state), \
                mock.patch.object(view.bills, "summary", return_value=None):
            f = view.build_fleet([{"id": 1, "name": "Z9", "location_id": "h", "status": "active"}],
                                 [{"id": "h", "name": "home"}])
        self.assertIsNone(f["machines"][0]["power_usd_day"])
        self.assertIsNone(f["summary"]["home_rate_kwh"])

    def test_brief_feed_keeps_its_field_names(self):
        full = self.build([self.lan(), self.pool()])
        self.assertNotIn("alerts:state", [a["account"] for a in full["accounts"]])
        b = view.brief(full)
        self.assertEqual(set(b), {"generated_at", "machines", "summary"})
        m = b["machines"][0]
        for k in ("name", "kind", "location", "running", "status", "watts", "watts_quality", "watts_measured",
                  "expected_usd_day", "income_quality", "power_usd_day", "net_marginal_usd_day",
                  "net_loaded_usd_day", "net_incl_overhead_usd_day", "rate_kwh", "pool_mismatch"):
            self.assertIn(k, m)
        self.assertNotIn("detail", m)
        self.assertEqual(b["summary"]["alerts"], [])
        row = machine("Z15", 1450, "measured (PDU apc7811:Bank 2, VA)")
        view._quality_flags([row])
        self.assertTrue(row["watts_measured"])


class GridMeterAlert(unittest.TestCase):
    def rt(self, net=4000.0, age=30):
        return {"account_key": "electricity:realtime", "fetched_at": iso(10),
                "data": {"net_grid_w": net, "crypto_mining_w": 9000.0, "measured_at": iso(age)}}

    def keys(self, realtime, configured=True):
        fleet = {"machines": [], "sources": [{"source": "electricity", "configured": int(configured), "state": "ok"}]}
        snap = {"machines": [], "accounts": [realtime] if realtime else []}
        return {k for k, _, _ in alerts._problems(fleet, snap)}

    def test_fresh_grid_reading_is_quiet(self):
        self.assertEqual(self.keys(self.rt()), set())

    def test_meter_silent_while_mining_power_still_reads(self):
        self.assertEqual(self.keys(self.rt(net=None)), {"grid:meter"})

    def test_stale_or_missing_reading(self):
        self.assertEqual(self.keys(self.rt(age=3600)), {"grid:meter"})
        self.assertEqual(self.keys(None), {"grid:meter"})

    def test_not_configured_never_alerts(self):
        self.assertEqual(self.keys(None, configured=False), set())
