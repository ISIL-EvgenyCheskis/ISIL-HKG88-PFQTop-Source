# pfqtop

Real-time Postfix mail queue and log monitor with a full-screen terminal UI (curses). Single file, Python standard library only.

- Live queue counters per queue (active, incoming, deferred, hold, maildrop), size, recipients, oldest message, in/out rate, sparklines
- Top recipient domains, senders and deferral reasons
- Live log panel (`/var/log/mail.log` or journald): sent / deferred / bounced / SMTP rejects / PostFWD blocks / rate-limit hits, timed from the log lines and rotation-safe
- Searchable, sortable message table with message details, headers and full message view (`postcat`)
- Queue actions on the selected or marked messages: delete, hold, release, requeue, deliver now, flush
- Postfix service health badge, `--readonly` mode
- Compact layout for small terminals (automatic below 80x25, or `--compact`; minimum 40x8)
- Monitoring check mode: `--once` with `--json` and warning/critical thresholds

## Requirements

- Python 3.7+
- Postfix 3.1+ (uses `postqueue -j`)
- Tested on Debian 12 (Python 3.11, Postfix 3.7)

## Install

```sh
sudo install -m 755 pfqtop.py /usr/local/sbin/pfqtop
```

## Usage

```sh
sudo pfqtop                 # full UI, actions enabled
pfqtop --readonly           # monitor only
pfqtop --compact            # compact layout
pfqtop -i 5                 # refresh every 5 seconds (backs off automatically on slow polls)
pfqtop --log-source journal # force journald (file | journal | off | auto)
pfqtop --log-file /path/to/mail.log
pfqtop --ascii              # no Unicode box/graph characters
```

Root is required for actions, message viewing and reading logs. Press `?` in the UI for the key map.

### Monitoring check

```sh
pfqtop --once                                   # text summary
pfqtop --once --json --warn-deferred 100 --crit-deferred 1000 --crit-oldest 4h
```

Thresholds: `--warn-` / `--crit-` with `total`, `deferred` (counts) and `oldest` (age: `90`, `30m`, `2h`, `1d`).
Exit code: 0 OK, 1 WARNING, 2 CRITICAL (also when Postfix is not running), 3 UNKNOWN (`postqueue` failed).

## Environment

- `PFQTOP_BIN_DIR`: directory containing the Postfix binaries (`postqueue`, `postsuper`, `postcat`, `postconf`, `postfix`)

## Development

```sh
pip install ruff pytest
ruff check .
pytest
```

## License

[MIT](LICENSE)
