# Raspberry Pi deployment and maintenance

First complete the [quick start](../README.md#quick-start-on-raspberry-pi--linux)
and verify one read. These instructions assume the checkout is located at
`~/wattcycle-solar-monitor`. If it is elsewhere, edit the service's
`WorkingDirectory` and `ExecStart` paths accordingly.

## Automatic startup with systemd

Stop any foreground reader/server before starting the service. The service
runs as your existing Linux user, which needs access to the serial adapter.

```sh
mkdir -p ~/.config/systemd/user
cp dashboard/wattcycle-solar.service ~/.config/systemd/user/
```

Create an optional configuration file at
`~/.config/wattcycle-solar-monitor.env`. Use literal absolute paths; systemd
environment files do not expand `~` or `$HOME`.

```ini
SOLAR_PORT=/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0
SOLAR_SLAVE=1
DASHBOARD_PORT=8080
DASHBOARD_BIND=0.0.0.0
```

Choose the bind address for the intended clients. `0.0.0.0` preserves LAN and
VPN access but listens on every IPv4 interface; telemetry has no login and the
server has no TLS. Reachable clients can read telemetry and host information;
heating controls require a private key. For VPN-only
access, set `DASHBOARD_BIND` to the Pi's own Tailscale IPv4 address (shown by
`tailscale ip -4`). That address must exist when the service starts. For a local
authenticated reverse proxy or SSH tunnel, use `127.0.0.1`. Binding to a specific
LAN address still allows other clients on that LAN; it is not authentication.
Do not forward port 8080 from the internet. The Cabana service can use the same
variable in a systemd user-service environment drop-in.

Start the service and enable it at login:

```sh
systemctl --user daemon-reload
systemctl --user enable --now wattcycle-solar
systemctl --user status wattcycle-solar
```

To start it at boot even when you are not logged in, enable user lingering:

```sh
sudo loginctl enable-linger "$USER"
```

Verify with `loginctl show-user "$USER" -p Linger`; the value should be `yes`.
The service restarts after an unexpected process failure. Serial read errors are
retried during the next scheduled cycle, five minutes later, without restarting
the service.
Heating never re-arms automatically after a reboot or service restart. Saved
heater ownership triggers an OFF recovery attempt and a latched alarm. Keep
`HEATING_INSTALLATION_READY` unset until commissioning; see [heating](heating.md).

## Maintenance

### Website shutdown (Cabana)

Select **Shut down Pi** in the page footer. No key or confirmation is
required: anyone who can reach the dashboard can shut down the Pi. A same-origin
browser `POST /api/shutdown` schedules an orderly OS shutdown after ten seconds.
Disable heating and turn off LOAD first. The server checks the controller
over RS485 and refuses shutdown if LOAD is on or the check fails.
The website goes offline; starting the Pi again requires local power control.
The normal service stop flushes pending history.

Cabana uses the existing systemd-logind and polkit services. An administrator
installs [50-cabana-shutdown.rules](../deployment/50-cabana-shutdown.rules) as
root-owned mode 0644 at `/etc/polkit-1/rules.d/50-cabana-shutdown.rules`.
This installation-specific rule authorizes only power-off actions for `alex`,
including when other sessions exist; it does not authorize ignoring inhibitors.
The dashboard retains `NoNewPrivileges=yes` and runs without root privileges.
Keep the heating control key private and use Tailscale or HTTPS. Authorization can be
checked without shutdown using `pkcheck` for the running dashboard process.
An unconfirmed request is never retried automatically.

```sh
systemctl --user restart wattcycle-solar
journalctl --user -u wattcycle-solar -n 50
df -h .
```

On distributions where the user journal is unavailable, use
`systemctl --user status wattcycle-solar` or ask the host administrator for
access to the system journal.

To stop collection and disable startup:

```sh
systemctl --user disable --now wattcycle-solar
```

To update the checkout, stop the service, run `git pull --ff-only`, run the test
suite, and start the service again. Back up the database before updates.
These Git instructions apply to a checkout. Cabana's deployed directory is a
staged runtime copy, not a Git checkout: stage and test the release separately,
back up the running files/database, and preserve service configuration, history,
the control key and heating recovery metadata when replacing application files.
Documentation-only changes do not require a service restart.

### Existing five-minute history

The `solar_intervals(start_ts, interval_seconds)` table records cadence changes
without modifying stored measurements. Startup adds a change at the current
time when no metadata exists, treating preceding records as legacy one-minute
history. If a database already contains five-minute readings from an earlier
version, import the **verified first five-minute sample timestamp** before
starting the upgraded service. Do not guess it from gaps, which may be outages.
With the service stopped and a backup made, use Python's `sqlite3` module to
create the table if absent and insert that timestamp with interval `300`.
Keep this metadata in backups. Cabana's verified transition was imported during
the October 2026 fix; subsequent restarts preserve it automatically.

## Backups

The default database is `dashboard/history.sqlite3` inside the checkout.
If `SOLAR_DATABASE` is set, use that path instead. Solar collection runs every
five minutes: about 105,120 samples per non-leap year if collection runs
continuously. Readings are committed in one SQLite transaction per cycle,
including pending climate readings; a normal stop flushes them, and a failed
transaction keeps them for the next cycle. The optional climate sensor adds
52,560 samples per year at ten-minute intervals, or 105,120 at the armed
five-minute interval, in a second table in this same file. LOAD/heating controller
checks add readbacks and can flush pending history between cycles. A normal SQLite
backup includes both sample tables and cadence metadata. Disk usage depends on the
stored JSON and SQLite overhead; monitor free space.

The retention target is **at least five years**. The application never purges
samples by age. At 105,120 samples per non-leap year, five average years hold
about 525,960 solar samples. The older one-minute database measured about
852 bytes per stored sample; applying that figure as an estimate gives roughly
**0.45 GB** of solar history over five years, with climate samples and OS,
application, and backup copies adding more. This installation had 25.7 GB free
when measured on 14 September 2026. Inspect the dashboard's storage figures and
`df -h` periodically; two full backup copies need roughly twice the live
database's size in additional storage.

Over the years, collection retries failed reads, keeps failed transaction
readings for the next cycle, and resumes at service startup. A normal
SIGTERM/systemctl stop or Ctrl+C stops the collectors and flushes pending
readings; sudden power loss can lose readings since the last successful commit,
normally about five minutes, longer if storage is failing. Storage uses SQLite
rollback journaling and synchronous FULL, unchanged by batching, and adds no new
dependency. An outage leaves a gap; the application cannot reconstruct readings it never
received. Standard OS maintenance such as package jobs, log rotation, temporary
file cleanup, and filesystem maintenance does not back up this database. Keep
an off-device backup and check that it can be restored. No automatic solar-data
backup, disk expansion, or SD-card replacement is installed. Cabana has the
separate recovery service described below; it does not back up solar readings.

Pending RAM history is bounded to 10,080 readings per source
(seven days at one reading per minute, independent of the actual polling rate).
When a source buffer is full, accepted
readings remain queued and newer history entries are skipped until storage
recovers; live values still update. The page shows pending counts, oldest age,
and skipped counts since the process started, including after recovery.
Counters and pending readings do not survive process restart. Repair storage
promptly; the buffer is not a replacement for a working disk or backups.

The private `heating-control.key` and `heating-state.json` beside the database
are separate from a SQLite backup. Preserve them during code updates and keep
private backups outside Git. Do not overwrite current heating recovery metadata
with an older copy during rollback: it may be needed to turn LOAD off. After a
disaster restore, keep heating installation-locked and verify the physical LOAD
state before commissioning again.

Make a consistent backup with Python's SQLite backup API, even while the
dashboard is collecting. Run from the repository root:

```sh
python3 - <<'PY'
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import os
import sqlite3

source_path = Path(os.environ.get('SOLAR_DATABASE', 'dashboard/history.sqlite3')).expanduser().resolve()
destination = Path('backups')
destination.mkdir(exist_ok=True)
backup_path = destination / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.sqlite3')
with closing(sqlite3.connect(source_path.as_uri() + '?mode=ro', uri=True)) as source:
    with closing(sqlite3.connect(backup_path)) as backup:
        source.backup(backup)
print(backup_path)
PY
```

If using a systemd environment file, its settings are not automatically loaded
into your shell; set `SOLAR_DATABASE` explicitly when backing up custom storage.
Copy backups to another machine or drive. A backup stored only on the same SD
card does not protect against that card failing. No automatic backup destination
is configured by this project.

To restore, stop the service, preserve the current database separately, copy the
chosen backup to the configured database path, and start the service. Ensure
the service user can read and write the restored file and parent directory.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Device path missing | `ls -l /dev/serial/by-id/`; verify USB connection |
| Permission denied | `id`; verify membership in `dialout`, then log out/in |
| Device busy / traffic present | Stop other readers; `fuser /dev/ttyUSB0` can help identify them |
| No reply / invalid CRC | Correct RS485 adapter and documented wiring, controller power, slave address, 9600 8N1 |
| Unexpected model | Do not assume another controller uses this register map; see compatibility documentation |
| History cannot be saved | Free disk space, database path/permissions, service logs |
| Stored readings shown as gaps | Back up the database, inspect unreadable records, and compare with an off-device backup; retries cannot repair damaged records |
| Graph timestamps wrong | Correct system time and time synchronization on the Pi |
| Browser cannot connect | Correct Pi address, port, interface binding, firewall, and active service |

An identical CH340 adapter may have the same non-unique by-id name. If you have
multiple adapters, identify the correct port carefully; a physical by-path
device name can be useful. USB reconnects can change `/dev/ttyUSB0` numbering.

History responses tolerate malformed JSON and JSON values that are not objects.
The range endpoint reports how many selected display records were unreadable;
these remain gaps and are never deleted or rewritten. This is not a full database
integrity scan: records not selected for display are not decoded. If SQLite's
JSON functions are available, inspect malformed solar records with the read-only
query `SELECT ts FROM samples WHERE NOT json_valid(data);`, and climate records
with `SELECT sensor_address, ts FROM sensor_samples WHERE NOT json_valid(data);`.
Valid JSON with an unexpected structure also needs inspection. Startup logs an
unreadable latest record and resumes collection without restoring that value.

HTTP connections time out after 30 seconds of socket inactivity. Identical
history-range queries share a 30-second in-process response cache with at most
eight entries, cleared after a successful history commit. Queries with different
date bounds are separate entries; this is not a request-rate limit or protection
against arbitrary expensive queries. Queries still scan the selected interval,
and all saved dates remain accessible. Keep access limited to trusted clients.

Control requests validate the dashboard Host as well as Origin. Direct access by
this Pi's local/Tailscale IP, its hostname, `hostname.local` and localhost works
without configuration. For an additional trusted DNS name or reverse proxy, set
`DASHBOARD_ALLOWED_HOSTS` to a comma-separated list of hostnames (without ports).
The proxy must preserve the browser's Host/Origin. Unlisted rebinding domains
cannot invoke control endpoints.


## Cabana recovery and Home Assistant events

The deployed recovery policy and fault-retention limits are documented in the
[installation record](../deployment/README.md#pi-recovery-deployed-29-october-2026).
The [recovery source](../recovery/recovery.py) is installation-specific: Linux user
`alex`, UID 1000, user service `cabana-solar.service`, port 8080, NetworkManager,
OpenSSH and Tailscale. Confirm these before installing on another host. It uses
existing OS commands and Python's standard library; no additional package is needed.

For the verified Cabana installation, install these files as root:

```sh
sudo install -d -m 755 /usr/local/lib/cabana-recovery /var/lib/cabana-recovery /etc/systemd/journald.conf.d
sudo install -o root -g root -m 644 recovery/recovery.py /usr/local/lib/cabana-recovery/recovery.py
sudo install -o root -g root -m 644 recovery/cabana-recovery.service /etc/systemd/system/cabana-recovery.service
sudo install -o root -g root -m 644 deployment/90-cabana-important.conf /etc/systemd/journald.conf.d/90-cabana-important.conf
sudo mkdir -p /var/log/journal
sudo systemd-tmpfiles --create --prefix /var/log/journal
sudo systemctl restart systemd-journald
sudo journalctl --flush
sudo systemctl daemon-reload
sudo systemctl enable --now cabana-recovery.service
```

The hardware watchdog was already enabled on Cabana; these commands do not
configure one. Verify `/sys/class/watchdog/watchdog0/state` and `timeout` separately.
The service's 90-second systemd watchdog supervises the recovery process, while
the active 60-second hardware watchdog supervises a stalled OS. Only software
network/service recovery uses the 10-minute / 1-hour / 5-hour backoff.

Before planned maintenance, suspend automatic recovery with
`sudo touch /run/cabana-recovery.inhibit`. Remove that file to resume. To disable
it persistently, use `sudo systemctl disable --now cabana-recovery.service`.
This leaves the hardware watchdog enabled. Preserve `/var/lib/cabana-recovery`
and the dashboard's `important-events.sqlite3` when restoring or updating files.

### Home Assistant installation

The [custom integration](../homeassistant/custom_components/cabana_events) uses
HA's existing HTTP client and storage APIs. Copy its `cabana_events` directory
into HA's `/config/custom_components/`, restart HA, and add **Cabana important
events** from Settings → Devices & services. Its configuration flow currently
uses Cabana's Tailscale endpoint `http://100.82.58.122:8080`; adapt it before
installing for another Pi. HA initiates all connections, so reverse sharing or
an inbound connection from the shared Pi is not required.

The [REST configuration](../homeassistant/cabana_alex_rest.yaml) preserves the
Cabana telemetry entity names and adds readable duration/system displays. Copy
it to `/config/cabana_alex_rest.yaml` and include it under the existing HA `rest`
configuration; do not replace unrelated REST sensors. If no `rest` configuration
exists, the corresponding `configuration.yaml` entry is:

```yaml
rest: !include cabana_alex_rest.yaml
```

The [Cabana dashboard view](../homeassistant/cabana_alex_view.json) is a single
view fragment, not a complete Lovelace dashboard. Merge it into the dashboard's
`views` list, preserving other views. It expects both the REST entities and the
custom integration entities to exist. Validate configuration before reloading.

Important events are saved separately in HA's `.storage/cabana_events.history`
(up to 10,000 events), independent of Recorder retention. The integration emits
`cabana_important_event` on the HA event bus and provides the `cabana_events.export`
action with response data. Back up HA's `.storage` as part of normal HA backups;
do not edit its live cursor/history manually. Solar/battery telemetry history
continues through the existing REST sensors; it is not backfilled by this event
integration. Example exports and configuration backups containing other devices
or credentials are deliberately kept outside this repository.
