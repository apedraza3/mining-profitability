"""GPU temperatures from the home GPU rigs over SSH, read-only.

Each rig's authorized_keys pins this key to ONE command and to the VM's address, e.g.
  from="192.168.1.129",command="nvidia-smi --query-gpu=index,temperature.gpu,temperature.memory,
  power.draw,memory.used,memory.total --format=csv,noheader,nounits",no-port-forwarding,no-X11-forwarding,
  no-agent-forwarding,no-pty ssh-ed25519 ... fleet-temps@mining-dashboard
so whatever the client asks for, the rig only ever prints its temperatures.

fleet.env: GPU_TEMP_HOSTS=name=user@host:format,...   format = nvidia | hiveos
  nvidia: the nvidia-smi CSV above
  hiveos: HiveOS's /run/hive/gpu-stats.json ({"temp": [...], "power": [...], "brand": [...]})
The key and pinned host keys live in ./fleet-ssh (gitignored, never in the image), mounted
read-only into the poller only. Unknown or changed host keys are refused.
"""

import json
import subprocess

from fleet import settings
from fleet.adapters.base import Adapter, SourceError

KEY_DIR = "/app/fleet-ssh"


def parse_hosts(raw: str) -> list[tuple[str, str, str]]:
    out = []
    for item in (raw or "").split(","):
        name, _, target = item.strip().partition("=")
        login, _, fmt = target.rpartition(":")
        if name and login:
            out.append((name.strip(), login.strip(), (fmt or "nvidia").strip().lower()))
    return out


def _num(v):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_nvidia(text: str) -> dict:
    """index, temperature.gpu, temperature.memory, power.draw[, memory.used, memory.total].
    The two memory columns are optional (older forced commands don't send them); a rental
    container holding VRAM is the only sign of a renter when the GPU is otherwise idle."""
    temps, mem, power, used, total = [], [], [], [], []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        col = lambda i: _num(parts[i]) if len(parts) > i else None  # noqa: E731
        temps.append(col(1))
        mem.append(col(2))
        power.append(col(3))
        used.append(col(4))
        total.append(col(5))
    out = {"temps_c": temps, "mem_temps_c": mem, "power_w": power}
    if any(v is not None for v in used):
        out["mem_used_mib"], out["mem_total_mib"] = used, total
    return out


def parse_hiveos(text: str) -> dict:
    data = json.loads(text[text.index("{"):]) if "{" in text else {}
    brands = data.get("brand") or []
    keep = [i for i, b in enumerate(brands) if str(b).lower() in ("nvidia", "amd")] or \
        list(range(len(data.get("temp") or [])))

    def pick(key):
        vals = data.get(key) or []
        return [_num(vals[i]) if i < len(vals) else None for i in keep]
    # "mtemp" = memory temperature; "jtemp" = GPU hotspot/junction. On the CMP 100-210s jtemp
    # reads ~20 C over the core (86-96 C) while nvidia-smi temperature.memory (HBM) is 63-73 C.
    return {"temps_c": pick("temp"), "mem_temps_c": pick("mtemp"), "hotspot_temps_c": pick("jtemp"),
            "power_w": pick("power")}


class GpuTempsAdapter(Adapter):
    name = "gputemps"
    interval_s = 60

    def __init__(self):
        self.hosts = parse_hosts(settings.GPU_TEMP_HOSTS)

    def is_configured(self) -> bool:
        return bool(self.hosts)

    def _run(self, login: str) -> str:
        cmd = ["ssh", "-i", f"{KEY_DIR}/id_ed25519", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KEY_DIR}/known_hosts",
               "-o", "ConnectTimeout=8", "-T", login]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            raise SourceError((res.stderr or f"ssh exit {res.returncode}").strip()[:200])
        return res.stdout

    def poll(self) -> dict:
        accounts, failures = {}, []
        for name, login, fmt in self.hosts:
            try:
                parsed = (parse_hiveos if fmt == "hiveos" else parse_nvidia)(self._run(login))
                temps = [t for t in parsed["temps_c"] if t is not None]
                accounts[f"gputemps:{name}"] = {"name": name, "format": fmt, **parsed,
                                                "max_temp_c": max(temps) if temps else None,
                                                "gpus": len(parsed["temps_c"])}
            except Exception as e:  # one rig down must not hide the others
                failures.append(f"{name}: {e}")
                accounts[f"gputemps:{name}"] = {"name": name, "error": str(e)[:200]}
        if failures and len(failures) == len(self.hosts):
            raise SourceError("; ".join(failures))
        return {"machines": [], "accounts": accounts}
