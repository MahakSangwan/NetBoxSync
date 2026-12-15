# NetBoxSync

Populates NetBox from live network devices: collects with
[netsdk](https://github.com/MahakSangwan/NetworkSDK), writes through Diode.
Design decisions are in [docs/decisions.md](docs/decisions.md).

## Requirements

Linux, Python 3.14, [uv](https://docs.astral.sh/uv/), `git`, `gcc` and `make`
(Cisco's Genie parser, used by the IOS driver, builds a dependency from source
on 3.14).

```
uv sync
```

## Configuration

Environment:

| Variable | Used by | |
|---|---|---|
| `NETBOX_URL`, `NETBOX_TOKEN` | `ping`, `check`, `import-types`, `ingest` | Read-only token is enough |
| `NETBOX_WRITE_TOKEN` | `import-types`, `ingest` | Write access to device types, their templates and manufacturers (D26), to IP addresses (D33), and to FHRP groups and their assignments (D48) |
| `GITHUB_TOKEN` | `import-types` | Optional; only if GitHub rate-limits the library download |
| `NETBOX_CA_FILE` | NetBox | CA or self-signed cert, if not publicly trusted |
| `DIODE_TARGET` | `ping`, `ingest` | e.g. `grpc://netbox.example.net:8080/diode` |
| `DIODE_CLIENT_ID`, `DIODE_CLIENT_SECRET` | `ping`, `ingest` | Read by the Diode SDK |
| `DIODE_CERT_FILE` | Diode | CA or self-signed cert, for both the login and gRPC; read by the Diode SDK |
| `DIODE_SKIP_TLS_VERIFY` | Diode | Optional, read by the Diode SDK; turns off certificate checks, so netboxsync warns when it's set (D16) |
| `NETBOXSYNC_KEY_PASSPHRASE` | `collect`, `ingest` | Only if the SSH key has one |

Leave `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE` unset: `requests` lets them
override both CA files above (D14).

One YAML file per device: see
[examples/device.example.yaml](examples/device.example.yaml).

Device types (with their interfaces, console ports and bays) come from the
community [devicetype-library](https://github.com/netbox-community/devicetype-library),
imported before a device is first ingested (D29; `ingest` does it, D36): NetBox
gives a new device its type's interfaces only if the type is already there.
Types are matched by part number, the model the device reports. For a model
the library lacks or gets wrong, write a file in the library's format into
`./device-types` (used by default when it exists) or another directory passed
as `--local-types`; it wins over the library.

NetBox needs these custom fields, created by hand once in **Customization >
Custom Fields**; `check` fails without them:

- `chassis_serial`, object type Device, type Text, Unique (D18). Diode uses it
  to find a device again after its hostname changes.
- `port_mode`, object type DCIM > Interface, type Text (D40). Each interface's
  mode as the device reports it (`access`, `trunk`, `fex-fabric`, `routed`,
  ...), which NetBox's 802.1Q mode can't hold for routed or fabric ports.
- For NX-OS vPC (D45), needed once a device has vPC:
  - `vpc_domain`, object type Device, type Integer;
  - `vpc_peer`, object type Device, type Object, related object type Device;
  - `vpc_id`, object type DCIM > Interface, type Integer: on the port-channel
    (or port) a vPC is configured on;
  - `vpc_peer_link`, object type DCIM > Interface, type Boolean: true on the
    peer-link, false on the other port-channels;
  - `vpc_peer_keepalive`, object type DCIM > Interface, type Boolean (D46):
    true on the interface the peer-keepalive is received on, set only while
    the keepalive is alive.

Run-wide settings go in `netboxsync.yaml` in the directory you run from
(D42), next to `./device-types`; without it the defaults apply. `check` and
`ingest` log "using settings in netboxsync.yaml" when they find it.

```yaml
domains:            # your DNS domains, stripped from neighbour names (D41)
  - company.com
  - corp.company.com
```

## Usage

```
uv run netboxsync ping                          # NetBox and Diode reachable, credentials OK
uv run netboxsync ingest devices/ --dry-run     # everything below, but nothing written
uv run netboxsync ingest devices/               # collect, import types, check, ingest
uv run netboxsync ingest core.yaml devices/     # core first, then devices/ alphabetically
uv run netboxsync ingest devices/ --no-collect  # again from the latest snapshots, no SSH
```

`ingest` takes device files (run in the order given) and directories of them
(`*.yaml`, alphabetically) and onboards them in one run (D36):

1. **collect** every device (`--workers N` at once, default 1) into
   `snapshots/<device>/<timestamp>.json`; `--no-collect` uses the newest
   snapshots instead;
2. **import-types** once for all of them;
3. for each device in turn, **check** it and, if the check passes, **ingest**
   it slice by slice: after each slice it waits up to `--verify-timeout`
   seconds (default 60) for NetBox to show what was sent, and stops that
   device if it doesn't (D22).

A device that fails at any step is skipped and the run carries on with the
others; warnings never stop anything. At the end a summary lists each device,
how far it got, and its error and warning counts; the exit status is non-zero
if any device failed. Warnings are yellow and errors red on a terminal (not
with `NO_COLOR` set). The device listed first names new VLANs (D35).

The steps also run on their own, and take device files and directories the
same way (a failing device is skipped, and a summary closes the run):

```
uv run netboxsync collect devices/ --workers 4  # -> snapshots/<device>/<timestamp>.json
uv run netboxsync import-types --dry-run        # device types the snapshots need
uv run netboxsync import-types devices/sw1.yaml # just this device's types (write token)
uv run netboxsync check   devices/              # references, device identity, rack space
```

`import-types` imports the models (and FEX models) in the newest snapshots of
the given devices, of every device with a snapshot when none is given, or the
given `--part-number`s (with `--manufacturer`, default Cisco). It downloads the
library at `--library-ref` (a commit; default the latest on master), caches it
under `~/.cache/netboxsync`, and leaves types NetBox already has alone, except
that it renames their stack member ports: an IOS interface template
`GigabitEthernet1/0/1` becomes `GigabitEthernet{vc_position:1}/0/1`, which
NetBox names `1/0/1` on a standalone switch and `N/0/1` on stack switch N
(D44). Existing devices' interfaces aren't touched.

`check` uses the newest snapshot unless `--snapshot FILE` is given; without
any snapshot it checks the device file only.

`collect --check-hostname` (and `ingest --check-hostname`) fails a device
whose hostname isn't its file's name, ignoring case and any domain listed in
`netboxsync.yaml`, and doesn't write its snapshot: `sw1.yaml` must reach `sw1`
(or `sw1.company.com`). It catches a device file pointing at the wrong
address (D43).

Network drops (wifi, VPN) are ridden out (D49): every NetBox, Diode and SSH
call has a timeout, and one that fails because the network is gone is
retried with a warning, 5 s to 60 s apart, for up to five minutes. After that
the device fails and the run goes on to the next; every step is idempotent,
so rerunning the whole list is safe. Each device's first line shows where the
run is (`[37/100]`).

Snapshots, session logs and dry-run output are written under the current
directory and are gitignored.

## Development

```
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run pytest
```
