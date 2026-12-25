"""GDL 90 output over UDP, for EFB apps such as iFly, ForeFlight and Garmin Pilot.

Used by adsb_decoder.py via --gdl90 IP [--gdl90-port 4000]."""
import socket
import sys
import time


def _crc_table():
    t = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
        t.append(crc & 0xFFFF)
    return t


GDL90_CRC = _crc_table()


def gdl90_frame(msg: bytes) -> bytes:
    crc = 0
    for b in msg:
        crc = GDL90_CRC[crc >> 8] ^ ((crc << 8) & 0xFFFF) ^ b
    data = msg + bytes([crc & 0xFF, crc >> 8])
    out = bytearray([0x7E])
    for b in data:
        if b in (0x7D, 0x7E):
            out += bytes([0x7D, b ^ 0x20])
        else:
            out.append(b)
    out.append(0x7E)
    return bytes(out)


def gdl90_heartbeat() -> bytes:
    t = time.gmtime()
    secs = t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec
    status1 = 0x81                      # GPS position valid, UAT initialized
    status2 = 0x01 | ((secs >> 16) & 1) << 7   # UTC OK + timestamp bit 16
    return gdl90_frame(bytes([0x00, status1, status2, secs & 0xFF, (secs >> 8) & 0xFF, 0, 0]))


def _s24(value, scale):
    v = int(round(value * scale)) & 0xFFFFFF
    return bytes([(v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF])


def gdl90_traffic(ac) -> bytes | None:
    if ac.get("lat") is None or ac.get("lon") is None:
        return None
    try:
        addr = int(ac["icao"], 16) & 0xFFFFFF
    except ValueError:  # e.g. demo ids
        addr = hash(ac["icao"]) & 0xFFFFFF
    alt = ac.get("altitude")
    alt_enc = 0xFFF if alt is None else max(0, min(0xFFE, int((alt + 1000) / 25)))
    misc = 0x9 if (alt or 0) > 0 else 0x1     # airborne flag + true-track heading
    spd = ac.get("speed")
    h_enc = 0xFFF if spd is None else max(0, min(0xFFE, int(spd)))
    vr = ac.get("vrate")
    v_enc = 0x800 if vr is None else (max(-510, min(510, int(vr / 64))) & 0xFFF)
    trk = int(((ac.get("heading") or 0) % 360) * 256 / 360) & 0xFF
    cs = (ac.get("callsign") or "").upper().encode("ascii", "replace")[:8].ljust(8, b" ")
    msg = bytearray([0x14, 0x00])                     # traffic report, ADS-B ICAO address
    msg += addr.to_bytes(3, "big")
    msg += _s24(ac["lat"], (1 << 23) / 180.0)
    msg += _s24(ac["lon"], (1 << 23) / 180.0)
    msg += bytes([(alt_enc >> 4) & 0xFF, ((alt_enc & 0xF) << 4) | misc])
    msg += bytes([0x88])                              # NIC 8, NACp 8
    msg += bytes([(h_enc >> 4) & 0xFF, ((h_enc & 0xF) << 4) | ((v_enc >> 8) & 0xF), v_enc & 0xFF])
    msg += bytes([trk, 0x01])                         # track, emitter category: light
    msg += cs + bytes([0x00])
    return gdl90_frame(bytes(msg))


def gdl90_sender(args, tracker):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    dest = (args.gdl90, args.gdl90_port)
    warned = False
    print(f"GDL90: sending to udp://{dest[0]}:{dest[1]}", file=sys.stderr)
    while True:
        try:
            sock.sendto(gdl90_heartbeat(), dest)
            for ac in tracker.snapshot():
                pkt = gdl90_traffic(ac)
                if pkt:
                    sock.sendto(pkt, dest)
        except OSError as e:
            if e.errno == 65 and not warned:  # EHOSTUNREACH
                warned = True
                print("GDL90: 'No route to host'. On macOS this usually means the app running Python\n"
                      "  (Terminal / VS Code) lacks Local Network permission: System Settings ->\n"
                      "  Privacy & Security -> Local Network, enable it, then restart that app.\n"
                      "  Or send to your subnet broadcast address instead (e.g. 192.168.1.255).",
                      file=sys.stderr)
            elif e.errno != 65:
                print(f"GDL90 send error: {e}", file=sys.stderr)
        time.sleep(1)
