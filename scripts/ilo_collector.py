#!/usr/bin/env python3
"""Out-of-band HPE iLO 4 Redfish collector (Prometheus metrics + IML JSONL events)."""
import base64
import http.server
import json
import os
import ssl
import threading
import time
import urllib.request
from pathlib import Path

ILO_TARGETS = json.loads(os.environ["ILO_TARGETS_JSON"])
ILO_USER = os.environ["ILO_USER"]
ILO_PASSWORD = os.environ["ILO_PASSWORD"]
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT", "15"))
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9279"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data/ilo"))
STATE_FILE = DATA_DIR / "state.json"
EVENTS_FILE = DATA_DIR / "ilo-events.jsonl"
INITIAL_IML_TAIL = int(os.environ.get("INITIAL_IML_TAIL", "10"))

HEALTH_MAP = {"ok": 0, "warning": 1, "critical": 2}

metrics_lock = threading.Lock()
latest_metrics = "# waiting for initial iLO 4 Redfish poll\n"


def build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # HPE iLO 4 firmware on ProLiant Gen8 can negotiate legacy ciphers blocked by OpenSSL SECLEVEL=2.
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


SSL_CTX = build_ssl_context()
AUTH_HEADER = "Basic " + base64.b64encode(f"{ILO_USER}:{ILO_PASSWORD}".encode()).decode()


def redfish_get(ip: str, path: str) -> dict:
    req = urllib.request.Request(
        f"https://{ip}{path}",
        headers={"Authorization": AUTH_HEADER, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def esc(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def health_code(status_obj: dict | None) -> int:
    raw = str((status_obj or {}).get("Health") or "").strip().lower()
    return HEALTH_MAP.get(raw, -1)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def append_events(events: list[dict]) -> None:
    if not events:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with EVENTS_FILE.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def poll_once(state: dict) -> str:
    lines = [
        "# TYPE ilo_up gauge",
        "# TYPE ilo_system_health gauge",
        "# TYPE ilo_power_state gauge",
        "# TYPE ilo_power_watts gauge",
        "# TYPE ilo_power_capacity_watts gauge",
        "# TYPE ilo_temperature_celsius gauge",
        "# TYPE ilo_temperature_critical_celsius gauge",
        "# TYPE ilo_fan_percent gauge",
        "# TYPE ilo_fan_health gauge",
        "# TYPE ilo_psu_health gauge",
        "# TYPE ilo_psu_output_watts gauge",
        "# TYPE ilo_storage_health gauge",
    ]
    new_events: list[dict] = []

    for node, ip in ILO_TARGETS.items():
        base_lbl = f'target_node="{esc(node)}",ilo_ip="{esc(ip)}"'
        try:
            sys_data = redfish_get(ip, "/redfish/v1/Systems/1/")
        except Exception:
            lines.append(f"ilo_up{{{base_lbl}}} 0")
            continue

        lines.append(f"ilo_up{{{base_lbl}}} 1")
        sys_health = health_code(sys_data.get("Status"))
        if sys_health >= 0:
            lines.append(f"ilo_system_health{{{base_lbl}}} {sys_health}")
        power_on = 1 if str(sys_data.get("PowerState", "")).lower() == "on" else 0
        lines.append(f"ilo_power_state{{{base_lbl}}} {power_on}")

        try:
            thermal = redfish_get(ip, "/redfish/v1/Chassis/1/Thermal/")
            for temp in thermal.get("Temperatures", []):
                reading = temp.get("ReadingCelsius")
                if reading is None:
                    reading = temp.get("CurrentReading")
                if reading is None:
                    continue
                sensor = esc(temp.get("Name", f"temp-{temp.get('Number', 0)}"))
                lines.append(f'ilo_temperature_celsius{{{base_lbl},sensor="{sensor}"}} {reading}')
                crit = temp.get("UpperThresholdCritical")
                if isinstance(crit, (int, float)) and crit > 0:
                    lines.append(f'ilo_temperature_critical_celsius{{{base_lbl},sensor="{sensor}"}} {crit}')

            for fan in thermal.get("Fans", []):
                reading = fan.get("CurrentReading")
                if reading is None:
                    reading = fan.get("Reading")
                fan_name = esc(fan.get("FanName") or fan.get("Name") or "fan")
                if reading is not None:
                    lines.append(f'ilo_fan_percent{{{base_lbl},fan="{fan_name}"}} {reading}')
                f_health = health_code(fan.get("Status"))
                if f_health >= 0:
                    lines.append(f'ilo_fan_health{{{base_lbl},fan="{fan_name}"}} {f_health}')
        except Exception:
            pass

        try:
            power = redfish_get(ip, "/redfish/v1/Chassis/1/Power/")
            for ctrl in power.get("PowerControl", [])[:1]:
                watts = ctrl.get("PowerConsumedWatts")
                cap = ctrl.get("PowerCapacityWatts")
                if watts is not None:
                    lines.append(f"ilo_power_watts{{{base_lbl}}} {watts}")
                if cap is not None:
                    lines.append(f"ilo_power_capacity_watts{{{base_lbl}}} {cap}")

            for idx, psu in enumerate(power.get("PowerSupplies", []), start=1):
                hp_oem = (psu.get("Oem") or {}).get("Hp") or {}
                bay = esc(hp_oem.get("BayNumber", idx))
                psu_state = esc(
                    (hp_oem.get("PowerSupplyStatus") or {}).get("State")
                    or (psu.get("Status") or {}).get("State")
                    or "Unknown"
                )
                p_health = health_code(psu.get("Status"))
                if p_health >= 0:
                    lines.append(f'ilo_psu_health{{{base_lbl},bay="{bay}",state="{psu_state}"}} {p_health}')
                out_w = psu.get("LastPowerOutputWatts")
                if out_w is not None:
                    lines.append(f'ilo_psu_output_watts{{{base_lbl},bay="{bay}"}} {out_w}')
        except Exception:
            pass

        try:
            storage = redfish_get(ip, "/redfish/v1/Systems/1/SmartStorage/")
            s_health = health_code(storage.get("Status"))
            if s_health >= 0:
                lines.append(f"ilo_storage_health{{{base_lbl}}} {s_health}")
        except Exception:
            pass

        try:
            iml = redfish_get(ip, "/redfish/v1/Systems/1/LogServices/IML/Entries/")
            # HPE iLO 4 Redfish v1 uses "Items" rather than standard "Members".
            entries = iml.get("Items") or iml.get("Members") or []
            parsed = []
            for item in entries:
                try:
                    entry_id = int(item.get("Id", item.get("Number", 0)))
                except (TypeError, ValueError):
                    continue
                parsed.append((entry_id, item))
            parsed.sort(key=lambda pair: pair[0])

            last_id = state.get(node)
            if last_id is None:
                selected = parsed[-INITIAL_IML_TAIL:]
            else:
                selected = [pair for pair in parsed if pair[0] > int(last_id)]

            for entry_id, item in selected:
                hp_oem = (item.get("Oem") or {}).get("Hp") or {}
                # Keep hardware event time separate so Filebeat @timestamp reflects ingestion time
                # and historical IML entries do not generate outdated daily ES indices.
                new_events.append({
                    "event_time": hp_oem.get("Updated") or item.get("Created") or "",
                    "node": node,
                    "ilo_ip": ip,
                    "event_id": entry_id,
                    "severity": item.get("Severity", "Unknown"),
                    "class": hp_oem.get("Class"),
                    "message": item.get("Message", ""),
                    "source": "ilo4-iml",
                })
            if parsed:
                state[node] = parsed[-1][0]
        except Exception:
            pass

    append_events(new_events)
    save_state(state)
    return "\n".join(lines) + "\n"


def poll_loop() -> None:
    global latest_metrics
    state = load_state()
    while True:
        started = time.monotonic()
        output = poll_once(state)
        with metrics_lock:
            latest_metrics = output
        elapsed = time.monotonic() - started
        time.sleep(max(1.0, POLL_INTERVAL - elapsed))


class MetricsHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        with metrics_lock:
            body = latest_metrics.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


if __name__ == "__main__":
    threading.Thread(target=poll_loop, daemon=True).start()
    http.server.ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), MetricsHandler).serve_forever()
