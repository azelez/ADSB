#!/usr/bin/env python3
"""
ADS-B decoder -> JSON WebSocket streamer.

Sources (pick one with --source):
  rtlsdr   : runs `rtl_sdr` and demodulates raw IQ at 2 Msps (default)
  rawtcp   : connects to a dump1090-style raw feed (lines like *8D4840D6202CC371C32CE0576098;)
  stdin    : reads raw hex frames (one per line) from stdin
  demo     : synthesizes a few moving aircraft (no hardware needed)
  api      : polls the public adsb.lol API around --lat/--lon (internet, no hardware)

Output: WebSocket server (default ws://127.0.0.1:8765). Every message is JSON:
  {"type":"aircraft","icao":"4840D6","callsign":"KLM1023","lat":..,"lon":..,
   "altitude":38000,"speed":450,"heading":270,"vrate":0,"seen":<unix ts>}
  {"type":"snapshot","aircraft":[...]}      (sent once to each new client)
  {"type":"remove","icao":"4840D6"}         (aircraft timed out)
"""
import argparse
import asyncio
import json
import math
import random
import subprocess
import sys
import threading
import time

try:
    import numpy as np
except ImportError:
    np = None

import websockets

from gdl90 import gdl90_sender

# --------------------------------------------------------------------------- #
# Mode S CRC
# --------------------------------------------------------------------------- #
GENERATOR = 0xFFF409


def crc24(msg_bytes: bytes) -> int:
    """Remainder over the whole message; 0 means the CRC is valid (for DF17/18)."""
    crc = 0
    for b in msg_bytes[:-3]:
        crc ^= b << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= GENERATOR
    crc &= 0xFFFFFF
    parity = int.from_bytes(msg_bytes[-3:], "big")
    return crc ^ parity


# --------------------------------------------------------------------------- #
# Demodulator for 2 Msps RTL-SDR IQ (8-bit unsigned interleaved)
# --------------------------------------------------------------------------- #
class Demodulator:
    def __init__(self, on_frame):
        self.on_frame = on_frame
        self.tail = np.zeros(0, dtype=np.float32)
        # magnitude lookup for every possible (I,Q) byte pair
        i = np.arange(256, dtype=np.float32) - 127.5
        self.lut = np.sqrt(i[:, None] ** 2 + i[None, :] ** 2).astype(np.float32)

    def feed(self, raw: bytes):
        iq = np.frombuffer(raw, dtype=np.uint8)
        if len(iq) % 2:
            iq = iq[:-1]
        mag = self.lut[iq[0::2], iq[1::2]]
        m = np.concatenate([self.tail, mag])
        need = 16 + 112 * 2
        n = len(m) - need
        if n <= 0:
            self.tail = m
            return
        # preamble: pulses at 0, 2, 7, 9 (in 0.5us samples)
        p0, p2, p7, p9 = m[0:n], m[2:n + 2], m[7:n + 7], m[9:n + 9]
        lows = (m[1:n + 1] + m[3:n + 3] + m[4:n + 4] + m[5:n + 5] + m[6:n + 6]
                + m[8:n + 8]) / 6.0
        highs = np.minimum(np.minimum(p0, p2), np.minimum(p7, p9))
        noise = np.median(m) + 1e-3
        cand = np.nonzero((highs > lows * 2.0) & (highs > noise * 3.0))[0]
        last_end = -1
        for s in cand:
            if s < last_end:
                continue
            frame = self._bits(m, s + 16)
            if frame:
                self.on_frame(frame)
                last_end = s + 16 + len(frame) * 16
        self.tail = m[n:]

    @staticmethod
    def _bits(m, start):
        def read(nbits):
            seg = m[start:start + nbits * 2]
            bits = (seg[0::2] > seg[1::2]).astype(np.uint8)
            return np.packbits(bits).tobytes()
        first = read(8)
        df = first[0] >> 3
        if df in (17, 18):
            msg = read(112)
            if crc24(msg) == 0:
                return msg
        return None


# --------------------------------------------------------------------------- #
# ADS-B message decoding
# --------------------------------------------------------------------------- #
CHARSET = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"
NZ = 15


def nl(lat):
    if abs(lat) >= 87.0:
        return 1
    if lat == 0:
        return 59
    a = 1 - math.cos(math.pi / (2 * NZ))
    b = math.cos(math.pi / 180.0 * abs(lat)) ** 2
    return int(math.floor(2 * math.pi / math.acos(1 - a / b)))


def cpr_global(even, odd, latest_is_odd):
    """even/odd = (lat_cpr, lon_cpr) normalized to [0,1)."""
    dlat_e, dlat_o = 360.0 / 60, 360.0 / 59
    j = math.floor(59 * even[0] - 60 * odd[0] + 0.5)
    lat_e = dlat_e * (j % 60 + even[0])
    lat_o = dlat_o * (j % 59 + odd[0])
    if lat_e >= 270:
        lat_e -= 360
    if lat_o >= 270:
        lat_o -= 360
    if nl(lat_e) != nl(lat_o):
        return None
    if latest_is_odd:
        lat, ni, lon_cpr = lat_o, max(nl(lat_o) - 1, 1), odd[1]
    else:
        lat, ni, lon_cpr = lat_e, max(nl(lat_e), 1), even[1]
    m = math.floor(even[1] * (nl(lat) - 1) - odd[1] * nl(lat) + 0.5)
    lon = (360.0 / ni) * (m % ni + lon_cpr)
    if lon >= 180:
        lon -= 360
    return lat, lon


def decode_altitude(me):
    ac = (me >> 36) & 0xFFF
    if ac & 0x10:  # Q bit -> 25 ft increments
        n = ((ac & 0xFE0) >> 1) | (ac & 0x0F)
        return n * 25 - 1000
    return None  # Gillham (100 ft) not handled


class Tracker:
    def __init__(self, timeout=60):
        self.aircraft = {}
        self.timeout = timeout
        self.lock = threading.Lock()

    def handle(self, msg: bytes):
        """Decode one 14-byte DF17/18 message. Returns the updated aircraft dict or None."""
        icao = msg[1:4].hex().upper()
        me = int.from_bytes(msg[4:11], "big")
        tc = me >> 51
        now = time.time()
        with self.lock:
            ac = self.aircraft.setdefault(icao, {"icao": icao})
            ac["seen"] = now
            if 1 <= tc <= 4:
                cs = "".join(CHARSET[(me >> (42 - 6 * i)) & 0x3F] for i in range(8))
                ac["callsign"] = cs.replace("#", "").strip()
            elif 9 <= tc <= 18:
                alt = decode_altitude(me)
                if alt is not None:
                    ac["altitude"] = alt
                odd = (me >> 34) & 1
                lat_cpr = ((me >> 17) & 0x1FFFF) / 131072.0
                lon_cpr = (me & 0x1FFFF) / 131072.0
                ac["cpr_odd" if odd else "cpr_even"] = (lat_cpr, lon_cpr, now)
                e, o = ac.get("cpr_even"), ac.get("cpr_odd")
                if e and o and abs(e[2] - o[2]) < 10:
                    pos = cpr_global(e[:2], o[:2], bool(odd))
                    if pos:
                        ac["lat"], ac["lon"] = round(pos[0], 5), round(pos[1], 5)
            elif tc == 19:
                st = (me >> 48) & 0x7
                if st in (1, 2):
                    s_ew = (me >> 42) & 1
                    v_ew = ((me >> 32) & 0x3FF) - 1
                    s_ns = (me >> 31) & 1
                    v_ns = ((me >> 21) & 0x3FF) - 1
                    if v_ew >= 0 and v_ns >= 0:
                        vx = -v_ew if s_ew else v_ew
                        vy = -v_ns if s_ns else v_ns
                        ac["speed"] = round(math.hypot(vx, vy))
                        ac["heading"] = round(math.degrees(math.atan2(vx, vy)) % 360)
                elif st in (3, 4) and (me >> 42) & 1:
                    ac["heading"] = round(((me >> 32) & 0x3FF) * 360 / 1024)
                vr_sign = (me >> 19) & 1
                vr = ((me >> 10) & 0x1FF) - 1
                if vr >= 0:
                    ac["vrate"] = (-vr if vr_sign else vr) * 64
            else:
                return None
            return public(ac)

    def expire(self):
        now = time.time()
        with self.lock:
            gone = [k for k, v in self.aircraft.items() if now - v["seen"] > self.timeout]
            for k in gone:
                del self.aircraft[k]
        return gone

    def snapshot(self):
        with self.lock:
            return [public(a) for a in self.aircraft.values()]


def public(ac):
    return {"type": "aircraft", **{k: v for k, v in ac.items() if not k.startswith("cpr")}}


# --------------------------------------------------------------------------- #
# Sources (run in background threads, push frames via callback)
# --------------------------------------------------------------------------- #
def hex_to_frame(line):
    line = line.strip().strip("*;@")
    if len(line) != 28:
        return None
    try:
        msg = bytes.fromhex(line)
    except ValueError:
        return None
    if (msg[0] >> 3) in (17, 18) and crc24(msg) == 0:
        return msg
    return None


def source_rtlsdr(args, on_frame):
    if np is None:
        sys.exit("numpy is required for --source rtlsdr (pip install numpy)")
    cmd = ["rtl_sdr", "-f", "1090000000", "-s", "2000000", "-g", str(args.gain)]
    if args.device is not None:
        cmd += ["-d", str(args.device)]
    cmd.append("-")
    print("Starting:", " ".join(cmd), file=sys.stderr)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    demod = Demodulator(on_frame)
    while True:
        chunk = proc.stdout.read(256 * 1024)
        if not chunk:
            sys.exit("rtl_sdr exited (is the dongle plugged in?)")
        demod.feed(chunk)


def source_rawtcp(args, on_frame):
    import socket
    host, port = args.raw_host.rsplit(":", 1)
    while True:
        try:
            with socket.create_connection((host, int(port))) as s:
                print(f"Connected to raw feed {args.raw_host}", file=sys.stderr)
                for line in s.makefile("r"):
                    f = hex_to_frame(line)
                    if f:
                        on_frame(f)
        except OSError as e:
            print(f"raw feed error: {e}; retrying in 3s", file=sys.stderr)
            time.sleep(3)


def source_stdin(args, on_frame):
    for line in sys.stdin:
        f = hex_to_frame(line)
        if f:
            on_frame(f)


def source_demo(args, on_frame):
    """Fake aircraft: pushes already-decoded state directly (bypasses the bit decoder)."""
    planes = []
    for i in range(6):
        planes.append({
            "icao": f"DEMO{i:02X}", "callsign": f"TEST{100 + i}",
            "lat": args.lat + random.uniform(-0.25, 0.25), "lon": args.lon + random.uniform(-0.35, 0.35),
            "altitude": random.randrange(5000, 40000, 100),
            "speed": random.randint(250, 480), "heading": random.randint(0, 359), "vrate": 0,
        })
    while True:
        for p in planes:
            d = p["speed"] / 3600 / 60  # deg per second approx
            p["lat"] += d * math.cos(math.radians(p["heading"]))
            p["lon"] += d * math.sin(math.radians(p["heading"])) / max(math.cos(math.radians(p["lat"])), 0.1)
            p["heading"] = (p["heading"] + random.uniform(-2, 2)) % 360
            on_frame({**p, "lat": round(p["lat"], 5), "lon": round(p["lon"], 5),
                      "heading": round(p["heading"]), "seen": time.time()})
        time.sleep(1)


def source_api(args, on_frame):
    """Poll the free adsb.lol API for aircraft around --lat/--lon (already decoded JSON)."""
    import urllib.request
    url = f"https://api.adsb.lol/v2/point/{args.lat}/{args.lon}/{args.radius}"
    print(f"Polling {url} every {args.interval}s", file=sys.stderr)
    while True:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "adsb-local-viewer"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.load(r)
            now = time.time()
            for a in data.get("ac", []):
                if "lat" not in a or "lon" not in a:
                    continue
                alt = a.get("alt_baro")
                on_frame({k: v for k, v in {
                    "icao": a["hex"].upper(),
                    "callsign": (a.get("flight") or "").strip() or None,
                    "lat": a["lat"], "lon": a["lon"],
                    "altitude": 0 if alt == "ground" else alt,
                    "speed": round(a["gs"]) if "gs" in a else None,
                    "heading": round(a["track"]) if "track" in a else None,
                    "vrate": a.get("baro_rate"),
                    "seen": now - a.get("seen", 0),
                }.items() if v is not None})
        except Exception as e:
            print(f"api error: {e}", file=sys.stderr)
        time.sleep(args.interval)


SOURCES = {"rtlsdr": source_rtlsdr, "rawtcp": source_rawtcp, "stdin": source_stdin,
           "demo": source_demo, "api": source_api}


# --------------------------------------------------------------------------- #
# WebSocket server
# --------------------------------------------------------------------------- #
async def main(args):
    tracker = Tracker(timeout=args.timeout)
    clients = set()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def on_frame(frame):
        if isinstance(frame, dict):  # demo source
            with tracker.lock:
                tracker.aircraft[frame["icao"]] = dict(frame)
            update = public(frame)
        else:
            if args.verbose:
                print(frame.hex().upper(), file=sys.stderr)
            update = tracker.handle(frame)
        if update:
            loop.call_soon_threadsafe(queue.put_nowait, update)

    async def handler(ws):
        clients.add(ws)
        print(f"client connected ({len(clients)} total)", file=sys.stderr)
        try:
            await ws.send(json.dumps({"type": "snapshot", "aircraft": tracker.snapshot()}))
            await ws.wait_closed()
        finally:
            clients.discard(ws)

    async def broadcaster():
        while True:
            msg = json.dumps(await queue.get())
            if clients:
                websockets.broadcast(clients, msg)

    async def reaper():
        while True:
            await asyncio.sleep(5)
            for icao in tracker.expire():
                websockets.broadcast(clients, json.dumps({"type": "remove", "icao": icao}))

    threading.Thread(target=SOURCES[args.source], args=(args, on_frame), daemon=True).start()
    if args.gdl90:
        threading.Thread(target=gdl90_sender, args=(args, tracker), daemon=True).start()
    async with websockets.serve(handler, args.host, args.port):
        print(f"Streaming on ws://{args.host}:{args.port}  (source={args.source})", file=sys.stderr)
        await asyncio.gather(broadcaster(), reaper())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ADS-B decoder -> WebSocket JSON stream")
    ap.add_argument("--source", choices=SOURCES, default="rtlsdr")
    ap.add_argument("--host", default="127.0.0.1", help="WebSocket bind address")
    ap.add_argument("--port", type=int, default=8765, help="WebSocket port")
    ap.add_argument("--gain", default="40", help="RTL-SDR gain in dB")
    ap.add_argument("--device", type=int, default=None, help="RTL-SDR device index")
    ap.add_argument("--raw-host", default="127.0.0.1:30002", help="host:port for --source rawtcp")
    ap.add_argument("--timeout", type=int, default=60, help="seconds before an aircraft is dropped")
    ap.add_argument("--lat", type=float, default=47.908, help="center latitude (default: Harvey Field, S43)")
    ap.add_argument("--lon", type=float, default=-122.105, help="center longitude (default: Harvey Field, S43)")
    ap.add_argument("--radius", type=int, default=25, help="--source api: radius in nautical miles (max 250)")
    ap.add_argument("--interval", type=float, default=5, help="--source api: seconds between polls")
    ap.add_argument("--gdl90", metavar="IP", default=None,
                    help="also send GDL90 over UDP to this IP (tablet IP, or broadcast e.g. 192.168.1.255)")
    ap.add_argument("--gdl90-port", type=int, default=4000, help="GDL90 UDP port (default 4000)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every valid frame")
    try:
        asyncio.run(main(ap.parse_args()))
    except KeyboardInterrupt:
        pass
