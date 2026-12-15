# pfqtop

Real-time Postfix mail queue and log monitor with a full-screen terminal UI (curses). Single file, Python standard library only.

- Live queue counters per queue (active, incoming, deferred, hold, maildrop), size, recipients, oldest message, in/out rate, sparklines
- Top recipient domains, senders and deferral reasons
- Live log panel (`/var/log/mail.log` or journald): sent / deferred / bounced / SMTP rejects / PostFWD blocks / rate-limit hits
- Searchable, sortable message table with message details, headers and full message view (`postcat`)
- Queue actions on the selected or marked messages: delete, hold, release, requeue, deliver now, flush
- Postfix service health badge, `--readonly` mode, `--once` text summary

## Requirements

- Python 3.7+
- Postfix 3.1+ (uses `postqueue -j`)
- Terminal of at least 80x25
- Tested on Debian 12 (Python 3.11, Postfix 3.7)

## Install

```sh
sudo install -m 755 pfqtop.py /usr/local/sbin/pfqtop
```

## Usage

```sh
sudo pfqtop                 # full UI, actions enabled
pfqtop --readonly           # monitor only
pfqtop --once               # one-shot text summary
pfqtop -i 5                 # refresh every 5 seconds
pfqtop --log-source journal # force journald (file | journal | off | auto)
pfqtop --log-file /path/to/mail.log
pfqtop --ascii              # no Unicode box/graph characters
```

Root is required for actions, message viewing and reading logs. Press `?` in the UI for the key map.

## Environment

- `PFQTOP_BIN_DIR`: directory containing the Postfix binaries (`postqueue`, `postsuper`, `postcat`, `postconf`, `postfix`)
