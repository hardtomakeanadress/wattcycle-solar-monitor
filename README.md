# WattCycle Solar Monitor — Raspberry Pi RS485 / Modbus dashboard

A lightweight **WattCycle solar charge controller monitor** for
**Raspberry Pi and Linux**, using a **USB RS485 adapter** and **Modbus RTU**.
Read battery voltage, charging power, solar panel voltage, temperatures, and
daily energy generation in a web dashboard, and keep your readings in SQLite
for years.

Tested with a **WattCycle 30 A MPPT controller reporting model `M-2430N`**
(marketed as M2430), a CH340 USB serial adapter, and a **Raspberry Pi 2 Model B**.
The collector and dashboard use only the Python standard library. No pip
packages, Docker, Home Assistant, MQTT broker, or Node.js runtime are needed.

> Looking for a “Watcycle controller” RS485 or Modbus reader? The brand spelling
> is **WattCycle**; this project targets the M2430 / M-2430N controller described
> below.

```mermaid
flowchart LR
    Controller[WattCycle MPPT controller] -->|RS485 / Modbus RTU| USB[USB RS485 adapter]
    USB --> Pi[Raspberry Pi: Python reader]
    Pi -->|Every five minutes| DB[(SQLite history)]
    Pi --> Web[Local web dashboard]
    Web --> Browser[Phone or computer]
```

## Features

- **Live dashboard:** charge watts/current, battery and PV voltage, daily Wh,
  daily peak watts, charge stage, controller temperature, battery temperature
  field, load state, and raw fault bits.
- **Five-minute collection:** one background reader regardless of browser count;
  each cycle commits pending solar and climate readings in one SQLite transaction.
- **Long-term storage:** every saved reading is retained indefinitely,
  meeting a minimum five-year retention target subject to available storage.
- **History for every measured metric:** 18 solar measurement/status charts plus optional climate history, with
  charging power, battery voltage, and solar input voltage shown by default.
  Browse 15 minutes, an hour, 6 hours, 24 hours, 7 days, 30 days, a year, all
  history, or custom local dates. Zoom to five-minute windows, step backward
  and forward, and inspect readings by moving across or tapping a chart.
- **Fast manual LOAD control over SSH:** commands share serial access with
  monitoring, verify the resulting state, and update the dashboard immediately.
  No charging setpoints are written.
- **Battery enclosure heating:** authenticated dashboard arming, temperature-based
  LOAD control and visible fault alarms. Installation is currently locked and disabled.
  See [heating behavior and WattCycle guidance](docs/heating.md).
- **Reliable framing:** Modbus CRC, slave ID, response length, and model checks.
- **Failure visibility:** stale readings, serial failures, and storage failures
  are shown on the page; polling and failed storage transactions retry on the next cycle.
- **Small footprint:** works on the tested 32-bit Raspberry Pi 2; responsive,
  self-contained HTML with no CDN, external fonts, or analytics.
- **Automatic startup:** optional systemd user service.
- **LiTime S2 and S3** provide optional, read-only Bluetooth monitoring for
  BT-LTMPPT2430 controllers. The dashboard shows each string separately and
  combines fresh output readings. [Configure LiTime](dashboard/README.md#litime-s2-and-s3).
- **Optional Xiaomi climate panel:** live LYWSD03MMC temperature, humidity,
  battery voltage, independent freshness, and saved temperature/humidity history.
  Uses the host's existing BlueZ `gatttool` and `stdbuf` commands; no Python packages.
- **Optional Victron battery panel:** real SmartShunt state of charge, voltage,
  signed current, calculated net power, consumed Ah, estimated time remaining and
  alarms. Five-second live updates with clear stale/unknown states; existing
  BlueZ and Linux AES support, with no new packages. See
  [configuration and limits](dashboard/README.md).
- **Battery timers:** smoothed net-current charging estimates and native shunt
  time to discharge floor, displayed in days, hours and minutes with freshness
  and synchronization notices.
- **Important Pi faults:** durable, bounded event history, live kernel-error
  forwarding and optional outbound Home Assistant delivery with replay.
- **Bounded Pi recovery:** service restart attempts and persistent reboot backoff,
  separate from the hardware watchdog. This is Cabana-specific; review the
  [installation and maintenance instructions](docs/deployment.md#cabana-recovery-and-home-assistant-events)
  before enabling it elsewhere.
- **JSON endpoints:** `/api/status`, `/api/system`, `/api/events`,
  `/api/history/range`, and the compatible legacy `/api/history` endpoint.

## Hardware and compatibility

The Cabana bank contains **six WattCycle 12 V, 100 Ah LiFePO4 batteries with non-communicating BMSs**. The owner
plans to put the existing Bluetooth sensor inside the battery enclosure and use
**two 24 V, 75 W truck light bulbs in parallel** for heating. See
[battery enclosure requirements](docs/hardware.md#battery-enclosure-and-planned-heating)
for confirmed facts, outstanding specifications, and the automation's current status.

| Item | Tested configuration |
| --- | --- |
| Controller | WattCycle 30 A MPPT, model response `M-2430N` |
| Host | Raspberry Pi 2 Model B Rev 1.1, 32-bit Linux, Python 3.13 |
| Adapter | Optimus Digital USB-to-RS485, reference `0104110000090720`; installed bridge identifies as CH340, `1a86:7523` |
| Serial parameters | 9600 baud, 8 data bits, no parity, 1 stop bit |
| Modbus address | 1 by default |
| Read function | `0x03` — holding registers |

The owner identified the adapter and confirmed the controller's published RJ12
pinout on 14 September 2026: **pin 5 = D−, pin 6 = D+**, pins 3–4 = GND,
and pins 1–2 = accessory VDD. Use the numbered plug/socket drawings in the
manuals to identify positions; the views are mirrored. This is specific to the
documented controller family, not a universal RS485 connector pinout.

<img src="docs/images/optimus-usb-rs485.jpg" alt="Optimus Digital USB-A to RS485 adapter with two screw terminals" width="280">

See the [hardware, adapter specifications, and wiring guide](docs/hardware.md)
for the connection diagram, photo source, and limits of the available specifications.
The [reference library](docs/third-party.md) includes downloadable WattCycle,
Helios, and matching HQST protocol PDFs.

Other WattCycle models, HQST controllers, and Helios controllers are **not
hardware-tested here**. A matching HQST protocol document helped identify the
register map, but this does not establish compatibility with every controller
using that document. The reader rejects a model response other than `M-2430N`.
See [protocol and register map](docs/protocol.md).

## Quick start on Raspberry Pi / Linux

You need Linux, Python 3.9 or newer, Git, and serial-port access. Run these
commands on the machine with the USB adapter attached.

```sh
git clone https://github.com/hardtomakeanadress/wattcycle-solar-monitor.git
cd wattcycle-solar-monitor
ls -l /dev/serial/by-id/
```

If needed on Raspberry Pi OS / Debian, grant your login user serial access:

```sh
sudo usermod -aG dialout "$USER"
```

Log out and back in after changing groups. Select your actual adapter path:

```sh
export SOLAR_PORT=/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0
python3 read_controller.py
```

This prints one JSON snapshot and exits. Once that succeeds, start the dashboard:

```sh
python3 dashboard/server.py
```

Open **`http://YOUR_PI_IP:8080`** from a phone or computer on the same network.
The first reading normally appears within a few seconds. Do not run the
standalone reader alongside the dashboard or another serial polling program.

Stop the foreground server with Ctrl+C, which stops the collectors and flushes
pending readings. For startup at boot, follow the
[systemd deployment guide](docs/deployment.md).

## Configuration

### Manual LOAD on/off

With monitoring running, use its local command client (as the service user):

```sh
python3 dashboard/load_control.py on
python3 dashboard/load_control.py off
```

From another computer, run the same client over SSH. For the Cabana installation:

```sh
ssh alex@YOUR_PI_IP 'python3 ~/WattCycle-RS485/dashboard/load_control.py on'
ssh alex@YOUR_PI_IP 'python3 ~/WattCycle-RS485/dashboard/load_control.py off'
```

The command runs immediately without restarting monitoring or waiting for the
five-minute poll. An in-progress telemetry read finishes first (reader timeout:
15 seconds). Normal switching is expected to take about 2–3 seconds on the Pi,
plus SSH connection time. The JSON response reports the verified telemetry and
elapsed time; the dashboard displays the fresh state on its next five-second
refresh. Explicit `on`/`off` commands are idempotent, not toggles.
Overlapping commands are rejected instead of queued for a delayed switch.

Only the previously verified `M-2430N` LOAD command is supported. Existing
manual load mode (`0x020F = 15`) is required; the service never changes mode.
ON is refused if controller faults are present. Each write requires a valid
Modbus echo followed by matching telemetry. Failed or uncertain writes are
reported, never automatically retried. A command already accepted by the
service may finish even if SSH disconnects; reconnect and inspect status before
issuing another command. No desired state is replayed on service restart.

Control uses a private Unix socket under
`$XDG_RUNTIME_DIR/wattcycle-control/control.sock` (normally `/run/user/UID`).
If that runtime directory is unavailable, it uses `dashboard/wattcycle-control/`.
The directory is restricted to the service user; the socket is mode `0600`.
SSH provides remote authentication for manual commands. The separate heating UI
uses an authenticated POST endpoint on the existing dashboard port. No additional
runtime package is required. Successful command readbacks are saved as additional
history samples. Manual ON is blocked while heating owns LOAD; manual OFF disarms
heating. See [automatic heating](docs/heating.md). Charging inhibition is not implemented.

Deployment check on 16 October 2026: confirming the already-OFF state took
1.617 seconds inside the service (2.094 seconds including the local client).
The monitoring PID stayed unchanged, and readback showed 0 V / 0 A / 0 W with
no faults. This check did not energize the output; state-changing commands add
a one-second settling check before verification.

### Environment

The [Cabana installation inventory](deployment/README.md) records the verified
Pi hardware, installed packages, enabled services, service templates and recovery
procedure. Its [source inventory](deployment/source-inventory.md) accounts for all
retrieved project files, including older source already retained in Git history.

Configuration uses environment variables, inherited by the reader subprocess.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SOLAR_PORT` | `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0` | Linux USB serial device |
| `SOLAR_SLAVE` | `1` | Modbus slave address, 1–247; does not change the controller's address |
| `SOLAR_DATABASE` | `dashboard/history.sqlite3` in this checkout | SQLite file; use an absolute path for custom storage |
| `DASHBOARD_BIND` | `0.0.0.0` | Network interface to listen on |
| `DASHBOARD_PORT` | `8080` | HTTP port |
| `BLUETOOTH_SENSOR_ADDRESS` | empty (disabled) | Optional LYWSD03MMC Bluetooth address |
| `HEATING_INSTALLATION_READY` | unset / disabled | Installation lock; set to `1` only after commissioning review. Does not arm heating by itself |
| `BLUETOOTH_SENSOR_NAME` | `Battery Box Temperature Sensor` | Primary thermometer title |
| `BLUETOOTH_PARTER_ADDRESS` | empty (disabled) | Address of the Temperatura Parter thermometer |
| `THERMOMETER_RECOVERY_ADAPTER` | empty (disabled) | Controller address for guarded Bluetooth power cycling |

Solar collection occurs every **300 seconds (five minutes)**. Each cycle drains all
pending solar and climate readings into one SQLite transaction, even when the
controller read fails; live cached readings update immediately, so climate history
can lag the live reading by about five minutes. A failed transaction keeps its
pending readings for the next cycle and reports a storage error. A normal
SIGTERM/Ctrl+C shutdown flushes pending readings; sudden power loss can lose
readings since the last successful commit.

Manual LOAD commands and heating controller checks also save their telemetry
readbacks and flush pending history; these can add readings between scheduled cycles.

During a storage failure, RAM holds up to **10,080 readings per source**. This
capacity allows seven days at one reading per minute; it does not set the polling
interval. When full, it preserves queued readings and skips
new history entries while live values continue updating. The page shows queue
counts, the oldest pending age, and skipped counts since service startup;
skipped counts remain visible after storage recovers.

The energy card reports the controller's **solar-cycle total and peak**. This
controller resets them with morning light, so the previous cycle remains
visible overnight, including after midnight. The charging-power card shows
current watts; retained energy and peak values do not mean it is charging at
night.

Browsers fetch cached status every five seconds and graph data every minute. Solar
readings older than **15 minutes** are marked stale. These browser requests do not
trigger additional serial reads.

The **Raspberry Pi** panel shows the model, total/available usable memory, free
history-filesystem space, CPU temperature and uptime. The system API also provides
processor, software-version and power/thermal diagnostics, without showing those
extra details on the page. A separate cached `/api/system` endpoint refreshes
these measurements every 30 seconds without serial or Bluetooth reads. The host
cache refreshes every five seconds for fault monitoring. Missing
measurements show `—` or “unavailable”; system-information failures do not affect
the solar and climate collectors. Hostnames, network addresses, serial numbers
and credentials are excluded. Host statistics are not saved to the history DB.

For an optional Xiaomi LYWSD03MMC sensor, set `BLUETOOTH_SENSOR_ADDRESS` in the
service environment and restart the dashboard. Bluetooth must be powered on
and unblocked, with `gatttool` and `stdbuf` already available on the host.
A separate thread connects briefly every **10 minutes while heating is disarmed**
or **5 minutes while armed**, discovers the measurement
and notification handles by UUID, and disconnects after the first valid reading.
The optional Parter thermometer reads every ten minutes. The readers share one
adapter and record separate temperature and humidity histories. A missed read
retries after 15 seconds, then once per minute. See the
[dashboard configuration](dashboard/README.md) for shared-adapter recovery.
Sensor timeouts cannot block the solar collector. The last successful reading
remains visible with a warning on failure; after **30 minutes** it is stale.
Heating uses a stricter **390-second** age limit and trips OFF on sensor errors;
arming requests a fresh measurement within 90 seconds. See [heating](docs/heating.md).
Each successful sensor reading is cached immediately and queued for the next
five-minute transaction, then saved in `sensor_samples` inside the same SQLite
database as solar history with its own timestamp, sensor address, temperature,
humidity, and battery voltage, so saved climate history can trail the live
reading by about five minutes. Temperature and humidity are selectable history
charts. Earlier sensor readings cannot be reconstructed. The last committed
reading is restored after restart; a recent reading postpones the next
connection until its ten-minute interval has elapsed. Battery voltage
is shown directly; no charge percentage is inferred. Payload format reference:
[MiTemperature2](https://github.com/JsBergbau/MiTemperature2).

Telemetry has no login, and the server has no TLS. Heating controls require a
private control key. The dashboard is intended for a trusted LAN or private
VPN. For remote use, access that network through a VPN or add an authenticated
reverse proxy. Do not expose port 8080 directly to the public internet.

## Storage and interpretation

Records are saved on the host in SQLite in one transaction per collection cycle
and survive application restarts. No saved sample is deleted or rewritten. There
is no age-based deletion or downsampling of the stored records. Available disk
space and functioning storage are required; keep a backup on another device
for data you want to retain for years. See [backup and maintenance](docs/deployment.md#backups).

The history controls show any saved date range and any measured metric, or all
available charts together. Dates and labels use the browser's local time. Each query
returns at most 1,000 representative readings per source, using the last sample in each
display bucket. This limits browser work on the Pi 2; it does not delete or
downsample stored records. Displayed extrema describe those representative
readings, not every underlying sample. Narrow the dates to inspect detail.
See [history browsing, metrics, and API](docs/history.md).

The page shows saved date coverage, selected sample count, database size, and
free space. Five-minute solar collection produces about 105,120 samples per
non-leap year. The older one-minute database measured about 852 bytes per stored
sample; using that figure as an estimate, a five-year solar history is roughly
**0.45 GB**, with climate samples and OS, application, and backup copies adding
more. Additional LOAD/heating readbacks increase storage beyond this baseline.
Growth varies with reading size and database overhead. This is a capacity
estimate, not a guarantee against card failure.

Battery percentage is the controller's estimate, not a BMS or shunt measurement.
The battery-temperature register does not prove that an external sensor is
installed. Daily generation is the controller's Wh counter, not an integration
of the displayed graph. Full readings include raw registers for diagnosis.

## Development and tests

The Python tests simulate serial responses and database failures; they do not
need connected hardware or change controller settings.

```sh
python3 -m unittest discover -s dashboard -p 'test_*.py' -v
```

With Node.js installed **for development only**, test the page's JavaScript:

```sh
node scripts/test_frontend.cjs
```

CI runs both suites and a separate Playwright/Chromium browser suite against a
temporary dashboard with synthetic history and no hardware collectors. See
[CONTRIBUTING.md](CONTRIBUTING.md) for hardware reports and changes. The deployed
application itself does not use Node.js or Playwright.

## License and attribution

[MIT](LICENSE) for original project code and documentation. Independent community
software, not affiliated with or endorsed by WattCycle, HQST, Helios, or Optimus
Digital. Bundled third-party manuals and the retailer photograph retain their
respective rights and are not covered by the project's MIT license. See
[third-party attribution and sources](docs/third-party.md).
