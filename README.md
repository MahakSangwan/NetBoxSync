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
| `NETBOX_WRITE_TOKEN` | `import-types`; `ingest` of a device with `shares_addresses_with` | Write access to device types, their templates and manufacturers (D26), and to IP addresses (D33) |
| `GITHUB_TOKEN` | `import-types` | Optional; only if GitHub rate-limits the library download |
| `NETBOX_CA_FILE` | NetBox | CA or self-signed cert, if not publicly trusted |
| `DIODE_TARGET` | `ping`, `ingest` | e.g. `grpc://netbox.example.net:8080/diode` |
| `DIODE_CLIENT_ID`, `DIODE_CLIENT_SECRET` | `ping`, `ingest` | Read by the Diode SDK |
| `DIODE_CERT_FILE` | Diode | CA or self-signed cert, for both the login and gRPC; read by the Diode SDK |
| `DIODE_SKIP_TLS_VERIFY` | Diode | Optional, read by the Diode SDK; turns off certificate checks, so netboxsync warns when it's set (D16) |
| `NETBOXSYNC_KEY_PASSPHRASE` | `collect` | Only if the SSH key has one |

Leave `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE` unset: `requests` lets them
override both CA files above (D14).

One YAML file per device: see
[examples/device.example.yaml](examples/device.example.yaml).

Device types (with their interfaces, console ports and bays) come from the
community [devicetype-library](https://github.com/netbox-community/devicetype-library),
imported with `import-types` before a device is first ingested (D29): NetBox
gives a new device its type's interfaces only if the type is already there.
Types are matched by part number, the model the device reports. For a model
the library lacks or gets wrong, write a file in the library's format into a
directory and pass it as `--local-types`; it wins over the library.

NetBox needs one custom field, created by hand once (D18): **Customization >
Custom Fields**, name `chassis_serial`, object type Device, type Text,
Unique. Diode uses it to find a device again after its hostname changes;
`check` fails without it.

## Usage

```
uv run netboxsync ping                          # NetBox and Diode reachable, credentials OK
uv run netboxsync collect devices/sw1.yaml      # -> snapshots/sw1/<timestamp>.json
uv run netboxsync import-types --dry-run        # device types the snapshots need
uv run netboxsync import-types                  # import them (write token)
uv run netboxsync check   devices/sw1.yaml      # references, device identity, rack space
uv run netboxsync ingest  devices/sw1.yaml --dry-run   # -> dryrun/*.json, nothing sent
uv run netboxsync ingest  devices/sw1.yaml      # check; then per slice: send, read back
```

`import-types` imports the model of every device's newest snapshot, or the
given `--part-number`s (with `--manufacturer`, default Cisco). It downloads the
library at `--library-ref` (a commit; default the latest on master), caches it
under `~/.cache/netboxsync`, and leaves types NetBox already has alone.

`check` and `ingest` use the newest snapshot unless `--snapshot FILE` is
given; without any snapshot, `check` checks the device file only. Slices (device, then interfaces) are sent one at a time: after each,
`ingest` waits up to `--verify-timeout` seconds (default 60) for NetBox to
show what was sent, and stops if it doesn't (D22).
Snapshots, session logs and dry-run output are written under the current
directory and are gitignored.

## Development

```
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run pytest
```
