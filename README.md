# ADS-B receiver + live map

Two independent pieces that talk over a WebSocket:

```
source (RTL-SDR / adsb.lol / demo) ──> decoder/adsb_decoder.py ──(ws://127.0.0.1:8765, JSON)──> viewer/index.html (browser)
```

## One-time setup (macOS)

```sh
cd ~/dev/ADSB
brew install python@3.14 librtlsdr       # librtlsdr provides rtl_sdr (only needed for the radio)
python3.14 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r decoder/requirements.txt
```

## Running it

You need **two terminals**, both in the project folder with the venv active (`source .venv/bin/activate`).

**Terminal 1: start the decoder** (choose one source)

| What you want | Command |
|---|---|
| Real traffic from the internet (adsb.lol), no hardware | `python decoder/adsb_decoder.py --source api` |
| Your USB RTL-SDR dongle | `python decoder/adsb_decoder.py` |
| Fake planes over Harvey Field (S43) | `python decoder/adsb_decoder.py --source demo` |
| Raw feed from a running dump1090 | `python decoder/adsb_decoder.py --source rawtcp --raw-host 127.0.0.1:30002` |

You should see `Streaming on ws://127.0.0.1:8765`.

**Terminal 2: serve the map**

```sh
python3 -m http.server 8000 --directory viewer
```

Then open **http://localhost:8000**. The sidebar should say `connected · N aircraft` and the planes move as updates arrive.

To stop, press `Ctrl+C` in each terminal. Only one decoder can use port 8765 at a time, so stop the old one before switching sources.

## Options

| Flag | Default | Applies to | Meaning |
|---|---|---|---|
| `--host` | `127.0.0.1` | all | WebSocket bind address (`0.0.0.0` lets other devices connect) |
| `--port` | `8765` | all | WebSocket port (change the URL box in the viewer to match) |
| `--timeout` | `60` | all | seconds without updates before a plane is removed |
| `--lat` / `--lon` | `47.908` / `-122.105` | api, demo | center point (Harvey Field, S43, in the Pacific Northwest) |
| `--radius` | `25` | api | search radius in nautical miles (max 250) |
| `--interval` | `5` | api | seconds between API polls (don't go much below 1) |
| `--gain` | `40` | rtlsdr | tuner gain in dB |
| `--device` | first | rtlsdr | dongle index if you have several |
| `--raw-host` | `127.0.0.1:30002` | rawtcp | host:port of the raw feed |
| `--gdl90` | off | all | also send GDL 90 traffic over UDP to this IP (tablet IP or broadcast address) |
| `--gdl90-port` | `4000` | all | GDL 90 UDP port |
| `-v` | off | rtlsdr, rawtcp, stdin | print every valid frame |

Example: a wider area, updated every 2 s:

```sh
python decoder/adsb_decoder.py --source api --radius 60 --interval 2
```

## Streaming to a tablet EFB (iFly, ForeFlight, Garmin Pilot…)

The decoder can also send traffic in **GDL 90** format (the same format Stratux-style receivers use) over UDP. This is for fun on the ground only: never use it for traffic avoidance in flight.

1. Put the Mac and the tablet on the **same Wi-Fi**.
2. Find your network's broadcast address on the Mac: `ifconfig en0 | grep broadcast` (e.g. `192.168.1.255`). Or use the tablet's own IP.
3. Run any source with `--gdl90`:
   ```sh
   python decoder/adsb_decoder.py --source api --gdl90 192.168.1.255
   ```
4. In iFly, enable the external ADS-B / GDL 90 receiver (UDP port 4000). Traffic should appear on the map; your own position still comes from the tablet's GPS.

The browser map keeps working at the same time. If nothing shows up, allow Python through the macOS firewall (System Settings → Network → Firewall), and check that the tablet isn't on a guest network that blocks devices from seeing each other.

## Troubleshooting

- **Map is blank:** make sure Terminal 2 is running and you opened http://localhost:8000. Opening the HTML file directly can also work.
- **"disconnected" in the sidebar:** the decoder isn't running, or its port doesn't match the URL box. Fix it and click *Connect*.
- **`address already in use`:** another decoder is already on port 8765. Stop it, or pass `--port 8766`.
- **`rtl_sdr not found` / no planes from the radio:** run `brew install librtlsdr`, then `rtl_test` should report `Found 1 device(s)`. 1090 MHz is line-of-sight, so put the antenna near a window or outside.

## Message format

```json
{"type":"aircraft","icao":"4840D6","callsign":"KLM1023","lat":52.25,"lon":3.92,
 "altitude":38000,"speed":450,"heading":270,"vrate":-64,"seen":1765550000.1}
{"type":"snapshot","aircraft":[ ... ]}
{"type":"remove","icao":"4840D6"}
```

A `snapshot` is sent once when a browser connects, then `aircraft` updates stream in.

## Notes

- The radio decoder handles DF17/18 extended squitter: callsign, airborne position, altitude and velocity. A position appears only after an even and an odd position frame arrive within 10 s.
- The `api` source uses the free public adsb.lol API and needs an internet connection.
