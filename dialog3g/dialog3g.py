"""Listen with rtl_433 25.12 and publish Dialog 3G gallon totals.

Protocol 260 does not emit bits for this meter's wide FSK. A Manchester
flex decoder does, once the dongle is tuned between the two tones and the
minmax pulse detector is on. A frame is kept only when the 40-bit checksum
matches. The count is 10 gallons.
"""
import argparse
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MASK40 = 0xFFFFFFFFFF
KEY = 0x3037889DD8
GEN39 = 0x00014013F8
GEN31 = 0x201080D890
GEN23 = 0x00018F36C8
SYNC_BITS = "".join(f"{b:08b}" for b in bytes.fromhex("3e690aec7ac8"))
CODE_RE = re.compile(r"\{(\d+)\}([0-9a-fA-F]+)")
RSSI_RE = re.compile(r'"rssi"\s*:\s*(-?\d+(?:\.\d+)?)|RSSI\s*:\s*(-?\d+(?:\.\d+)?)', re.I)

# Entity ids already on the Home Assistant dashboard.
KNOWN_OBJECTS = {
    9304243: "water_meter",
    9189897: "water_meter_09189897",
}

# Leave auto unless a frame's RSSI goes above 0 dB, which is rtl_433's
# clipping indication. 49.6 did not clip on this dongle. 40.2 is the
# step below that if 49.6 does.
CLIP_GAINS = (None, "49.6", "40.2")
# 916.121 and 916.483 MHz. At 916.0 the upper tone sits 17 kHz from Nyquist
# and the slicer never prints a code row.
METER_HZ = 916_302_000
CLIP_DIR = Path("/share/dialog3g")
CLIP_KEEP = 20

readings = {}
readings_lock = threading.Lock()


def lfsr_roll(key):
    nxt = (key << 1) & MASK40
    if key & (1 << 39):
        nxt ^= GEN39
    if key & (1 << 31):
        nxt ^= GEN31
    if key & (1 << 23):
        nxt ^= GEN23
    return nxt


def rtl_keys():
    keys = [0] * 88
    key = KEY
    for j in range(87, -1, -1):
        keys[j] = key
        key = lfsr_roll(key)
    return keys


RTL_KEYS = rtl_keys()


def rtl_check(payload):
    """Return (ok, corrections, corrected_bytes). Up to 2 payload bit flips."""
    b = bytearray(payload[:16])
    if len(b) < 16:
        return False, -1, b
    raw = 0
    for i in range(5):
        raw = (raw << 8) | b[11 + i]
    cal = 0
    for n in range(11):
        for i in range(8):
            if (b[n] >> (7 - i)) & 1:
                cal ^= RTL_KEYS[n * 8 + i]
    if raw == cal:
        return True, 0, bytes(b)
    syndrome = raw ^ cal
    for i in range(88):
        if RTL_KEYS[i] == syndrome:
            b[i // 8] ^= 1 << (7 - (i % 8))
            return True, 1, bytes(b)
    for i in range(88):
        for j in range(i + 1, 88):
            if (RTL_KEYS[i] ^ RTL_KEYS[j]) == syndrome:
                b[i // 8] ^= 1 << (7 - (i % 8))
                b[j // 8] ^= 1 << (7 - (j % 8))
                return True, 2, bytes(b)
    return False, -1, bytes(payload[:16])


def reading_from(fixed, nfix):
    serial = int.from_bytes(fixed[1:4], "little")
    count = int.from_bytes(fixed[6:9], "little")
    return {
        "serial": f"{serial:08d}",
        "serial_int": serial,
        "count": count,
        "gallons": count * 10,
        "corrections": nfix,
        "sync": 48,
        "suffix": "27",
    }


def bits_from_code(nbits, hexstr):
    padded = hexstr if len(hexstr) % 2 == 0 else hexstr + "0"
    try:
        raw = bytes.fromhex(padded)
    except ValueError:
        return ""
    bits = "".join(f"{b:08b}" for b in raw)
    return bits[:nbits]


def readings_in_code(nbits, hexstr):
    """Pull checksum-valid gallon readings out of one rtl_433 code row."""
    bits = bits_from_code(nbits, hexstr)
    if len(bits) < 48 + 128:
        return []
    found = []
    seen = set()
    for invert in (False, True):
        view = bits if not invert else bits.translate(str.maketrans("01", "10"))
        start = 0
        while True:
            i = view.find(SYNC_BITS, start)
            if i < 0:
                break
            start = i + 1
            payload_bits = view[i + 48 : i + 48 + 128]
            if len(payload_bits) < 128:
                continue
            raw = bytes(int(payload_bits[k : k + 8], 2) for k in range(0, 128, 8))
            ok, nfix, fixed = rtl_check(raw)
            if not ok or fixed[4] != 0x27 or fixed[5] != 0x00:
                continue
            reading = reading_from(fixed, nfix)
            key = (reading["serial"], reading["count"], reading["corrections"])
            if key in seen:
                continue
            seen.add(key)
            found.append(reading)
    return found


def readings_in_line(line):
    found = []
    for nbits, hexstr in CODE_RE.findall(line):
        found.extend(readings_in_code(int(nbits), hexstr))
    return found


def rssi_db(line):
    match = RSSI_RE.search(line)
    if not match:
        return None
    text = match.group(1) or match.group(2)
    try:
        return float(text)
    except ValueError:
        return None


def prune_clips(root=CLIP_DIR, keep=CLIP_KEEP):
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"cannot use {root} ({exc})", flush=True)
        return
    files = sorted(root.glob("*.cu8"), key=lambda path: path.stat().st_mtime)
    while len(files) > keep:
        old = files.pop(0)
        try:
            old.unlink()
        except OSError as exc:
            print(f"cannot remove {old.name} ({exc})", flush=True)
            break
        print(f"removed old clip {old.name}", flush=True)


def listen_hz(opts):
    hz = int(round(float(opts["frequency_mhz"]) * 1_000_000))
    if abs(hz - 916_000_000) <= 50_000:
        return METER_HZ
    return hz


def rtl_command(opts, gain):
    hz = listen_hz(opts)
    rate = int(opts["sample_rate"])
    cmd = [
        "rtl_433",
        "-f",
        str(hz),
        "-s",
        str(rate),
        "-Y",
        "minmax",
        "-R",
        "0",
        "-X",
        "n=dialog3g,m=FSK_MC_ZEROBIT,s=8.4,l=8.4,r=100",
        "-M",
        "level",
        "-M",
        "bits",
        "-M",
        "noise:30",
        "-F",
        "json",
        "-F",
        "log",
        "-vv",
        "-S",
        "known",
    ]
    if gain:
        cmd[1:1] = ["-g", gain]
    return cmd


def run_rtl(opts, pub, radio):
    """Run rtl_433 until it exits. A clipping RSSI moves radio to the next gain."""
    while True:
        gain = CLIP_GAINS[radio["gain_index"]]
        cmd = rtl_command(opts, gain)
        label = "auto" if gain is None else gain
        print(f"starting {' '.join(cmd)} gain={label}", flush=True)
        proc = subprocess.Popen(
            cmd,
            cwd=str(CLIP_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        restart_gain = False
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                print(line, flush=True)
                if ".cu8" in line:
                    prune_clips()
                for reading in readings_in_line(line):
                    pub.publish(reading)
                level = rssi_db(line)
                if level is not None and level > 0 and not radio["locked"]:
                    if radio["gain_index"] + 1 < len(CLIP_GAINS):
                        nxt = CLIP_GAINS[radio["gain_index"] + 1]
                        print(
                            f"rtl_433 RSSI {level:.1f} dB is clipping, leaving {label} for gain {nxt}",
                            flush=True,
                        )
                        radio["gain_index"] += 1
                        restart_gain = True
                        break
                    print(f"rtl_433 RSSI {level:.1f} dB still clips at gain {label}; holding", flush=True)
                    radio["locked"] = True
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        if restart_gain:
            continue
        code = proc.returncode
        raise RuntimeError(f"rtl_433 exited {code}")


class Publisher:
    def __init__(self):
        self.mqtt = None
        self.seen = set()

    def connect_mqtt(self):
        token = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN")
        if not token:
            names = sorted(k for k in os.environ if "TOKEN" in k.upper() or "SUPERVISOR" in k.upper())
            print(f"no supervisor token, MQTT discovery skipped (env {names or 'none'})", flush=True)
            return
        try:
            req_url = "http://supervisor/services/mqtt"
            import urllib.request

            req = urllib.request.Request(req_url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode())
            data = body.get("data", body)
            self.mqtt = Mqtt(data["host"], int(data["port"]), data.get("username") or "", data.get("password") or "")
            print(f"mqtt connected {data['host']}:{data['port']}", flush=True)
        except Exception as exc:
            print(f"mqtt unavailable ({exc}), HTTP /latest still serves readings", flush=True)
            self.mqtt = None

    def publish(self, reading):
        serial = reading["serial"]
        payload = {
            "serial": serial,
            "count": reading["count"],
            "gallons": reading["gallons"],
            "corrections": reading["corrections"],
            "suffix": reading["suffix"],
            "time": datetime.now(timezone.utc).isoformat(),
        }
        with readings_lock:
            readings[serial] = payload
        print(
            f"{serial} count={reading['count']} gallons={reading['gallons']} "
            f"corrections={reading['corrections']}",
            flush=True,
        )
        if not self.mqtt:
            return
        topic = f"dialog3g/{serial}/state"
        try:
            if serial not in self.seen:
                self.mqtt.publish(self.discovery_topic(reading), json.dumps(self.discovery(reading)), retain=True)
                self.seen.add(serial)
            self.mqtt.publish(topic, json.dumps(payload), retain=True)
        except Exception as exc:
            print(f"mqtt publish failed ({exc}), reconnecting", flush=True)
            self.mqtt = None
            self.seen.clear()
            self.connect_mqtt()

    def discovery_topic(self, reading):
        return f"homeassistant/sensor/dialog3g_{reading['serial']}/config"

    def discovery(self, reading):
        serial = reading["serial"]
        serial_int = reading["serial_int"]
        object_id = KNOWN_OBJECTS.get(serial_int, f"water_meter_{serial}")
        name = "Water meter" if serial_int == 9304243 else f"Water meter {serial}"
        return {
            "name": name,
            "object_id": object_id,
            "unique_id": f"dialog3g_{serial}_gallons",
            "state_topic": f"dialog3g/{serial}/state",
            "unit_of_measurement": "gal",
            "device_class": "water",
            "state_class": "total_increasing",
            "value_template": "{{ value_json.gallons }}",
            "json_attributes_topic": f"dialog3g/{serial}/state",
            "device": {
                "identifiers": [f"dialog3g_{serial}"],
                "manufacturer": "Master Meter",
                "model": "Dialog 3G DS",
                "name": f"Water meter {serial}",
            },
        }


def enc_rem(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def enc_str(s):
    b = s.encode()
    return struct.pack("!H", len(b)) + b


class Mqtt:
    def __init__(self, host, port, username, password):
        self.s = socket.create_connection((host, int(port)), 10)
        self.s.settimeout(10)
        client = "dialog3g"
        flags = 0xC2 if username else 0x02
        payload = enc_str("MQTT") + bytes([4, flags]) + struct.pack("!H", 60) + enc_str(client)
        if username:
            payload += enc_str(username) + enc_str(password)
        self.s.sendall(bytes([0x10]) + enc_rem(len(payload)) + payload)
        resp = self._read(4)
        if len(resp) < 4 or resp[0] != 0x20 or resp[3] != 0:
            raise RuntimeError(f"CONNECT rejected {resp!r}")

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.s.recv(n - len(buf))
            if not chunk:
                raise RuntimeError("mqtt socket closed")
            buf += chunk
        return buf

    def publish(self, topic, payload, retain=False):
        body = enc_str(topic) + payload.encode()
        header = 0x31 if retain else 0x30
        self.s.sendall(bytes([header]) + enc_rem(len(body)) + body)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] != "/latest":
            self.send_error(404)
            return
        with readings_lock:
            body = json.dumps(readings).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def serve_http(port):
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()


def load_options(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data.setdefault("frequency_mhz", 916.0)
    data.setdefault("sample_rate", 1_000_000)
    data.setdefault("gain", "auto")
    data.setdefault("debug", True)
    data.setdefault("save_bursts", True)
    return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--options", help="Home Assistant /data/options.json")
    parser.add_argument("--port", type=int, default=8434)
    args = parser.parse_args()
    opts = load_options(args.options) if args.options else {
        "frequency_mhz": 916.0,
        "sample_rate": 1_000_000,
    }
    prune_clips()
    pub = Publisher()
    pub.connect_mqtt()
    threading.Thread(target=serve_http, args=(args.port,), daemon=True).start()
    print(f"http://0.0.0.0:{args.port}/latest", flush=True)
    print(
        "gain starts at auto; a positive RSSI moves it to 49.6. "
        "916.0 is moved to 916.302 MHz. A single [R82XX] PLL not locked line is the tuner warning.",
        flush=True,
    )
    radio = {"gain_index": 0, "locked": False}
    while True:
        try:
            run_rtl(opts, pub, radio)
        except Exception as exc:
            print(f"radio stopped: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
