# psi-gate

Zero-dependency Linux **Pressure Stall Information (PSI)** anti-choke wrapper for `systemd` timers and cron jobs.

Small VPSes (1–4 vCPUs, 2–12 GB RAM) frequently experience latency spikes when scheduled maintenance, backups, or indexing timers fire during interactive bursts. `psi-gate` checks `/proc/pressure/{cpu,memory,io}`, `/proc/loadavg`, and `MemAvailable` before launching your command, backs off with jitter while the host is saturated, and falls back to `run-degraded` (`nice -n 19` + `ionice -c 3`), `skip`, or `fail` (exit `75` / `EX_TEMPFAIL`) on timeout.

## Features
- **Pure Python 3.10+ stdlib** — single file, zero third-party packages.
- **Fail-open** when kernel PSI is unavailable (e.g., containers or older kernels).
- **Jittered backoff** (`15s → 30s → 45s` with ±20% jitter) to prevent thundering herds across simultaneous timers.
- **Bounded JSONL event log** (`PSI_GATE_LOG`, capped at 1 MiB, `0600` permissions, `O_NOFOLLOW` + advisory lock).

## Usage

```bash
# Probe current host pressure once (exit 0 = PASS, exit 1 = BUSY)
python3 psi_gate.py --check
python3 psi_gate.py --check --json

# Gate a batch job: wait up to 5 minutes, then run with nice 19 + idle I/O
python3 psi_gate.py --max-wait 300 --on-timeout run-degraded -- /usr/local/bin/nightly-backup.sh

# Skip non-critical jobs if the host stays busy
python3 psi_gate.py --max-wait 120 --on-timeout skip -- /usr/local/bin/reindex.sh
```

### Example `systemd` Service Integration

```ini
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /usr/local/bin/psi_gate.py --max-wait 300 --on-timeout run-degraded -- /usr/local/bin/my-batch-job.sh
```

## Threshold Flags

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `--cpu-max` | `40.0` | Max `cpu` `some avg10` (%) |
| `--cpu60-max` | `35.0` | Max `cpu` `some avg60` (%) |
| `--mem-max` | `15.0` | Max `memory` `some avg10` (%) |
| `--io-max` | `30.0` | Max `io` `some avg10` (%) |
| `--min-avail-mb` | `1536.0` | Minimum `MemAvailable` (MiB) |
| `--load-max` | `3.5` | Maximum 1-minute load average |

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
