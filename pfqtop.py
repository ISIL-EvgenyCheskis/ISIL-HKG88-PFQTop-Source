#!/usr/bin/env python3
"""
pfqtop - real-time Postfix mail queue & log monitor (full-screen terminal UI)

Requirements : Python 3.7+ (stdlib only), Postfix 3.1+ (uses `postqueue -j`).
               Tested target: Debian 12 (Python 3.11, Postfix 3.7).
Install      : sudo chmod 755 /usr/local/sbin/pfqtop
Run          : sudo pfqtop              (root needed for actions / viewing messages / logs)
               pfqtop --readonly        (monitor only, actions disabled)
               pfqtop --once            (print a one-shot text summary and exit)
               pfqtop --once --json --warn-deferred 100 --crit-oldest 4h   (monitoring check)
"""

import argparse
import collections
import curses
import datetime
import json
import locale
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

VERSION = "1.3.0"
QUEUES = ("active", "incoming", "deferred", "hold", "maildrop")
QFILTERS = ("all",) + QUEUES
QCOLOR = {
    "active": "green",
    "incoming": "cyan",
    "deferred": "yellow",
    "hold": "red",
    "maildrop": "magenta",
}
SORTS = ("age", "size", "sender", "recipient", "queue")
POSTCAT_MAX_LINES = 5000
POSTCAT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap


# ----------------------------------------------------------------- helpers --

def find_bin(name):
    d = os.environ.get("PFQTOP_BIN_DIR")
    if d:
        return os.path.join(d, name)
    p = shutil.which(name)
    if p:
        return p
    for d in ("/usr/sbin", "/usr/local/sbin", "/sbin", "/usr/bin", "/bin"):
        p = os.path.join(d, name)
        if os.access(p, os.X_OK):
            return p
    return name


def run(cmd, inp=None, timeout=120):
    try:
        r = subprocess.run(
            cmd,
            input=inp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            errors="replace",
            timeout=timeout,
        )
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "%s: command not found" % cmd[0]
    except OSError as e:
        return 126, "", "%s: %s" % (cmd[0], e.strerror or e)
    except subprocess.TimeoutExpired:
        return 124, "", "%s: timed out after %ss" % (" ".join(cmd), timeout)


def last_line(text, default=""):
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return lines[-1].strip() if lines else default


def human_size(n):
    n = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return ("%d%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0


def human_age(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm%02ds" % (sec // 60, sec % 60)
    if sec < 86400:
        return "%dh%02dm" % (sec // 3600, (sec % 3600) // 60)
    return "%dd%02dh" % (sec // 86400, (sec % 86400) // 3600)


def domain_of(addr):
    return addr.rsplit("@", 1)[1].lower() if "@" in addr else "(local)"


_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CTRL_RUN_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def strip_ctrl(text):
    """Replace control characters (incl. ESC) so untrusted text can't drive the terminal."""
    return _CTRL_RE.sub(" ", text)


def clean_one_line(text):
    return _CTRL_RUN_RE.sub(" ", text or "").strip()


_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), start=1)}
_RE_TS_ISO = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:[.,]\d+)?(Z|[+-]\d\d:?\d\d)?"
)
_RE_TS_SYSLOG = re.compile(r"^([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d\d):(\d\d):(\d\d)\b")


def parse_log_ts(line, now=None):
    """Epoch seconds from a syslog ("Dec 15 14:53:09") or ISO-8601 log line prefix, else None."""
    now = time.time() if now is None else now
    try:
        m = _RE_TS_ISO.match(line)
        if m:
            y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
            dt = datetime.datetime(y, mo, d, h, mi, s)
            tz = m.group(7)
            if tz == "Z":
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            elif tz:
                sign = -1 if tz[0] == "-" else 1
                digits = tz[1:].replace(":", "")
                off = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
                dt = dt.replace(tzinfo=datetime.timezone(sign * off))
            return dt.timestamp()
        m = _RE_TS_SYSLOG.match(line)
        if m and m.group(1) in _MONTHS:
            mo, d, h, mi, s = _MONTHS[m.group(1)], *(int(x) for x in m.groups()[1:])
            year = datetime.datetime.fromtimestamp(now).year
            ts = datetime.datetime(year, mo, d, h, mi, s).timestamp()
            if ts > now + 86400:  # December lines read in January
                ts = datetime.datetime(year - 1, mo, d, h, mi, s).timestamp()
            return ts
    except (ValueError, OverflowError, OSError):
        pass
    return None


def parse_age(text):
    """'90', '30m', '2h', '1d' -> seconds."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    t = text.strip().lower()
    try:
        if t and t[-1] in units:
            return int(float(t[:-1]) * units[t[-1]])
        return int(float(t))
    except ValueError:
        raise argparse.ArgumentTypeError("invalid age %r (use e.g. 90, 30m, 2h, 1d)" % text)


_REASON_SUBS = [
    (
        re.compile(
            r"\b(host|connect to|lost connection with|conversation with|delivery to) "
            r"[^\s\[:]+(\[[^\]]*\])?(:\d+)?"
        ),
        r"\1 *",
    ),
    (re.compile(r"\[[0-9a-fA-F:.]+\](:\d+)?"), "[ip]"),
    (re.compile(r"<[^>]*>"), "<*>"),
    (re.compile(r"\s+"), " "),
]


def reason_key(reason):
    """Collapse host names / IPs / addresses so similar failures group together."""
    r = reason
    for rx, rep in _REASON_SUBS:
        r = rx.sub(rep, r)
    return r.strip()[:200]


def msg_matches(m, needle):
    if needle in m["id"].lower() or needle in m["sender"].lower():
        return True
    if m["reason"] and needle in m["reason"].lower():
        return True
    for addr, rsn in m["rcpts"]:
        if needle in addr.lower() or (rsn and needle in rsn.lower()):
            return True
    return False


def parse_queue(text):
    msgs = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        rcpts = [
            (r.get("address", "") or "", r.get("delay_reason", "") or "")
            for r in (j.get("recipients") or [])
        ]
        reason = next((rr for _, rr in rcpts if rr), "")
        sender = j.get("sender") or "<>"
        mid = j.get("queue_id", "")
        msgs.append(
            {
                "id": mid,
                "queue": j.get("queue_name", ""),
                "arrival": int(j.get("arrival_time") or 0),
                "size": int(j.get("message_size") or 0),
                "sender": sender,
                "rcpts": rcpts,
                "reason": reason,
                "expire": bool(j.get("forced_expire")),
                "rdomain": domain_of(rcpts[0][0]) if rcpts else "",
            }
        )
    return msgs


def check_postfix_service():
    systemctl = shutil.which("systemctl")
    if systemctl:
        rc, out, _ = run([systemctl, "is-active", "postfix"], timeout=3)
        state = (out or "").strip()
        if state:
            return (state == "active"), state
    rc, out, err = run([find_bin("postfix"), "status"], timeout=3)
    if rc == 0:
        return True, "running"
    return False, last_line(err or out, "stopped")


# --------------------------------------------------------------- collector --

class Collector(threading.Thread):
    """Polls `postqueue -j` and Postfix daemon status in the background."""

    def __init__(self, interval):
        super().__init__(daemon=True)
        self.interval = interval
        self.effective_interval = interval
        self.lock = threading.Lock()
        self.snap = None
        self.error = None
        self.pf_ok = True
        self.pf_state = "?"
        self.history = collections.deque(maxlen=1000)
        self.events = collections.deque()
        self.prev_ids = None
        self.started = time.time()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.postqueue = find_bin("postqueue")

    def run(self):
        while not self.stopped.is_set():
            t0 = time.time()
            try:
                self.poll()
            except Exception as e:  # keep the collector alive on malformed data
                with self.lock:
                    self.error = "collector: %s: %s" % (type(e).__name__, e)
            # Back off when a poll takes a large share of the interval (huge queues).
            took = time.time() - t0
            with self.lock:
                self.effective_interval = min(60.0, max(self.interval, took * 4))
                wait = self.effective_interval
            self.wake.wait(wait)
            self.wake.clear()

    def poll(self):
        pf_ok, pf_state = check_postfix_service()
        t0 = time.time()
        rc, out, err = run([self.postqueue, "-j"])
        poll_ms = (time.time() - t0) * 1000
        if rc != 0:
            with self.lock:
                self.pf_ok, self.pf_state = pf_ok, pf_state
                msg = last_line(err, "exit code %d" % rc)
                self.error = msg if msg.startswith("postqueue") else "postqueue: " + msg
            return

        msgs = parse_queue(out)
        now = time.time()
        ids = {m["id"] for m in msgs}
        counts = collections.Counter(m["queue"] for m in msgs)
        domains = collections.Counter()
        senders = collections.Counter()
        reasons = collections.Counter()
        nrcpt = 0
        for m in msgs:
            nrcpt += len(m["rcpts"])
            senders[m["sender"]] += 1
            for d in {domain_of(a) for a, _ in m["rcpts"]}:
                domains[d] += 1
            if m["reason"]:
                reasons[reason_key(m["reason"])] += 1

        if self.prev_ids is not None:
            self.events.append((now, len(ids - self.prev_ids), len(self.prev_ids - ids)))
        self.prev_ids = ids
        win = max(60.0, self.effective_interval * 1.5)
        while self.events and self.events[0][0] < now - win:
            self.events.popleft()
        span = max(1.0, min(win, now - self.started))
        rate_in = sum(e[1] for e in self.events) * 60.0 / span
        rate_out = sum(e[2] for e in self.events) * 60.0 / span

        snap = {
            "t": now,
            "msgs": msgs,
            "ids": ids,
            "counts": counts,
            "total": len(msgs),
            "size": sum(m["size"] for m in msgs),
            "rcpts": nrcpt,
            "oldest": min((m["arrival"] for m in msgs), default=0),
            "domains": domains.most_common(10),
            "senders": senders.most_common(10),
            "reasons": reasons.most_common(10),
            "poll_ms": poll_ms,
            "rate_in": rate_in,
            "rate_out": rate_out,
            "pf_ok": pf_ok,
            "pf_state": pf_state,
        }
        with self.lock:
            self.pf_ok, self.pf_state = pf_ok, pf_state
            self.snap = snap
            self.error = None
            self.history.append((now, len(msgs), counts.get("deferred", 0)))


# -------------------------------------------------------------- log tailer --

_RE_STATUS = re.compile(r"\bstatus=(sent|deferred|bounced|expired)\b(?:\s*\((.*)\))?")
_RE_REJECT = re.compile(r"\b(?:NOQUEUE:\s*)?reject:\s*(.+)")
_RE_TO = re.compile(r"\bto=<([^>]*)>")
_RE_FROM = re.compile(r"\bfrom=<([^>]*)>")

# PostFWD log parsing
_RE_PFWD_LINE = re.compile(r"\bpostfwd\d*(?:/\w+)?\[\d+\]:|\[(?:RULES|RATES)\]\s+rule=")
_RE_PFWD_ACTION = re.compile(r"\baction=(.+)$")
_RE_PFWD_BLOCK = re.compile(
    r"^(?:REJECT|DEFER(?:_IF_PERMIT|_IF_REJECT)?|DISCARD|HOLD|[45]\d\d)\b",
    re.IGNORECASE,
)
_RE_PFWD_RATE = re.compile(
    r"(?:\[RATES\]|\brate=\d+(?:\.\d+)?/\d+|\baction=rate\b|\brate[\s_-]*limit)",
    re.IGNORECASE,
)
_RE_PFWD_ID = re.compile(r"\bid=([^,\s]+)")
_RE_PFWD_RULE = re.compile(r"\brule=(\d+)")
_RE_PFWD_SENDER = re.compile(r"\bsender=<([^>]*)>")
_RE_PFWD_RCPT = re.compile(r"\brecipient=<([^>]*)>")

LOG_KINDS = ("sent", "deferred", "bounced", "rejected", "postfwd", "ratelimit", "expired")
EVENT_TAGS = {
    "bounced": "BOUNCE",
    "rejected": "REJECT",
    "postfwd": "PFWD",
    "ratelimit": "RATE",
}
PFWD_DEDUP_TTL = 3.0


class LogTailer(threading.Thread):
    """Tails /var/log/mail.log or systemd journald for live throughput, bounces, and PostFWD hits."""

    def __init__(self, source="auto", log_file="/var/log/mail.log"):
        super().__init__(daemon=True)
        self.source_mode = source
        self.log_file = log_file
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.started = time.time()
        self.events = collections.deque()       # (ts, kind)
        self.totals = collections.Counter()
        self.bounces = collections.deque(maxlen=200)  # (hhmmss, tag, addr, reason, raw)
        self._recent_pfwd = {}                  # (sender_l, rcpt_l) -> ts (dedup smtpd reject)
        self.source_label = "initializing"
        self.error = None
        self._proc = None

    def stop(self):
        self.stopped.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _record(self, kind, addr="", reason="", raw="", ts=None):
        now = time.time()
        ev_ts = now if ts is None else min(ts, now)
        with self.lock:
            self.events.append((ev_ts, kind))
            self.totals[kind] += 1
            tag = EVENT_TAGS.get(kind)
            if tag:
                hhmmss = datetime.datetime.fromtimestamp(ev_ts).strftime("%H:%M:%S")
                self.bounces.appendleft(
                    (hhmmss, tag, clean_one_line(addr) or "-", clean_one_line(reason), clean_one_line(raw))
                )
            cutoff = now - 60.0
            while self.events and self.events[0][0] < cutoff:
                self.events.popleft()

    def _prune_dedup(self, now):
        if len(self._recent_pfwd) > 128:
            cutoff = now - PFWD_DEDUP_TTL
            self._recent_pfwd = {k: t for k, t in self._recent_pfwd.items() if t >= cutoff}

    def _was_pfwd_blocked(self, sender, rcpt, now):
        s_l, r_l = (sender or "").lower(), (rcpt or "").lower()
        for key in ((s_l, r_l), (s_l, "")):
            ts = self._recent_pfwd.get(key)
            if ts is not None and (now - ts) <= PFWD_DEDUP_TTL:
                del self._recent_pfwd[key]
                return True
        return False

    def _process_line(self, line):
        if not line:
            return
        now = time.time()
        log_ts = parse_log_ts(line, now)

        # 1. PostFWD policy / rate-limit lines
        if _RE_PFWD_LINE.search(line):
            act_m = _RE_PFWD_ACTION.search(line)
            if not act_m:
                return
            action = act_m.group(1).strip()
            if not _RE_PFWD_BLOCK.match(action):
                return
            is_rate = bool(_RE_PFWD_RATE.search(line))
            kind = "ratelimit" if is_rate else "postfwd"
            s_m = _RE_PFWD_SENDER.search(line)
            r_m = _RE_PFWD_RCPT.search(line)
            sender = s_m.group(1) if s_m else ""
            rcpt = r_m.group(1) if r_m else ""
            id_m = _RE_PFWD_ID.search(line)
            rule_m = _RE_PFWD_RULE.search(line)
            rule_lbl = id_m.group(1) if id_m else ("rule=%s" % rule_m.group(1) if rule_m else "")
            reason = ("[%s] %s" % (rule_lbl, action)) if rule_lbl else action
            addr = rcpt or sender
            self._recent_pfwd[(sender.lower(), rcpt.lower())] = now
            self._prune_dedup(now)
            self._record(kind, addr, reason, line, log_ts)
            return

        # 2. Standard Postfix delivery status lines
        m = _RE_STATUS.search(line)
        if m:
            status = m.group(1)
            reason = m.group(2) or ""
            to_m = _RE_TO.search(line)
            addr = to_m.group(1) if to_m else ""
            self._record(status, addr, reason, line, log_ts)
            return

        # 3. Standard postfix/smtpd NOQUEUE rejects (skip if already counted via PostFWD)
        r = _RE_REJECT.search(line)
        if r:
            detail = r.group(1)
            to_m = _RE_TO.search(line)
            fr_m = _RE_FROM.search(line)
            rcpt = to_m.group(1) if to_m else ""
            sender = fr_m.group(1) if fr_m else ""
            if self._was_pfwd_blocked(sender, rcpt, now):
                return
            addr = rcpt or sender
            self._record("rejected", addr, detail, line, log_ts)

    def snapshot(self):
        now = time.time()
        with self.lock:
            cutoff = now - 60.0
            while self.events and self.events[0][0] < cutoff:
                self.events.popleft()
            win = collections.Counter(k for _, k in self.events)
            span = max(1.0, min(60.0, now - self.started))
            scale = 60.0 / span if (now - self.started) < 60.0 else 1.0
            rates = {k: win.get(k, 0) * scale for k in LOG_KINDS}
            return {
                "rates": rates,
                "win": win,
                "totals": dict(self.totals),
                "bounces": list(self.bounces),
                "source": self.source_label,
                "error": self.error,
            }

    def run(self):
        if self.source_mode == "off":
            with self.lock:
                self.source_label = "disabled"
            return

        use_file = False
        if self.source_mode == "file":
            use_file = True
        elif self.source_mode == "auto":
            if os.path.isfile(self.log_file) and os.access(self.log_file, os.R_OK):
                use_file = True

        if use_file:
            self._tail_file()
        else:
            self._tail_journal()

    def _feed(self, f, pending):
        """Process every complete line readable from f; return the unterminated tail."""
        while not self.stopped.is_set():
            chunk = f.readline()
            if not chunk:
                break
            pending += chunk
            if pending.endswith("\n"):
                self._process_line(pending)
                pending = ""
        return pending

    def _tail_file(self):
        with self.lock:
            self.source_label = os.path.basename(self.log_file)
        inode = None
        f = None
        pending = ""
        try:
            while not self.stopped.is_set():
                if f is None:
                    try:
                        st = os.stat(self.log_file)
                        f = open(self.log_file, "r", encoding="utf-8", errors="replace")
                        if inode is None:
                            f.seek(0, os.SEEK_END)
                        inode = st.st_ino
                        with self.lock:
                            self.error = None
                    except OSError as e:
                        with self.lock:
                            self.error = "%s: %s" % (self.log_file, e.strerror or e)
                        self.stopped.wait(2.0)
                        continue

                pending = self._feed(f, pending)

                try:
                    st = os.stat(self.log_file)
                    rotated = st.st_ino != inode
                    if rotated or st.st_size < f.tell():
                        if rotated:
                            # finish the old file (including a final unterminated line)
                            pending = self._feed(f, pending)
                            if pending:
                                self._process_line(pending)
                        f.close()
                        f = None
                        pending = ""
                        inode = st.st_ino
                        continue
                except OSError:
                    pending = self._feed(f, pending)
                    if pending:
                        self._process_line(pending)
                    f.close()
                    f = None
                    pending = ""
                    continue

                self.stopped.wait(0.25)
        finally:
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass

    def _tail_journal(self):
        jctl = shutil.which("journalctl")
        if not jctl:
            with self.lock:
                self.source_label = "unavailable"
                self.error = "no mail.log and journalctl not found"
            return

        with self.lock:
            self.source_label = "journald"
        cmd = [
            jctl,
            "-f",
            "-n",
            "0",
            "--no-pager",
            "-o",
            "short-iso",
            "-u",
            "postfix@-.service",
            "-u",
            "postfix.service",
            "-u",
            "postfwd.service",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                errors="replace",
                bufsize=1,
            )
            self._proc = proc
            for line in proc.stdout:
                if self.stopped.is_set():
                    break
                self._process_line(line)
            if not self.stopped.is_set():
                rc = proc.wait()
                err = proc.stderr.read() if proc.stderr else ""
                if rc != 0:
                    with self.lock:
                        self.error = last_line(err, "journalctl exit %d (need root/adm)" % rc)
        except OSError as e:
            with self.lock:
                self.error = "journalctl: %s" % (e.strerror or e)
        finally:
            proc = self._proc
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass


# ---------------------------------------------------------------------- UI --

class UI:
    def __init__(self, scr, col, tailer, args, utf8):
        self.scr, self.col, self.tailer, self.args = scr, col, tailer, args
        self.utf8 = utf8
        self.snap = None
        self.view = []
        self.sel = 0
        self.sel_id = None
        self.top = 0
        self.qf = 0
        self.sort = 0
        self.reverse = False
        self.filter = ""
        self.marked = set()
        self.paused = False
        self.compact = False
        self.dirty = True
        self._flash_lock = threading.Lock()
        self.flash_msg, self.flash_attr, self.flash_until = "", 0, 0
        self.is_root = os.geteuid() == 0
        self.postsuper = find_bin("postsuper")
        self.postcat = find_bin("postcat")
        self.postqueue = find_bin("postqueue")
        rc, out, _ = run([find_bin("postconf"), "-h", "mail_version", "myhostname"], timeout=10)
        parts = out.split() if rc == 0 else []
        self.pf_version = parts[0] if parts else "?"
        self.hostname = parts[1] if len(parts) > 1 else socket.getfqdn()

        if utf8:
            self.g = dict(
                h="─", v="│", tl="╭", tr="╮", bl="╰", br="╯", bar="█", sep=" │ ",
                spark="▁▂▃▄▅▆▇█", up="▲", down="▼", dot="●",
            )
        else:
            self.g = dict(
                h="-", v="|", tl="+", tr="+", bl="+", br="+", bar="#", sep=" | ",
                spark="_.-:=+*#", up="^", down="v", dot="*",
            )

        curses.curs_set(0)
        scr.keypad(True)
        scr.timeout(250)
        self.c = collections.defaultdict(int)
        self.init_colors()

    # -- setup / primitives
    def init_colors(self):
        if not curses.has_colors():
            self.c["title"] = curses.A_REVERSE | curses.A_BOLD
            self.c["hdr"] = curses.A_REVERSE
            self.c["alert"] = curses.A_REVERSE | curses.A_BOLD
            self.c["okbadge"] = curses.A_REVERSE | curses.A_BOLD
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        self.scr.bkgd(" ", curses.color_pair(0))
        spec = {
            "green": (curses.COLOR_GREEN, bg),
            "yellow": (curses.COLOR_YELLOW, bg),
            "red": (curses.COLOR_RED, bg),
            "cyan": (curses.COLOR_CYAN, bg),
            "magenta": (curses.COLOR_MAGENTA, bg),
            "blue": (curses.COLOR_BLUE, bg),
        }
        for i, (name, (fg, b)) in enumerate(spec.items(), start=1):
            try:
                curses.init_pair(i, fg, b)
                self.c[name] = curses.color_pair(i)
            except curses.error:
                pass
        self.c["title"] = curses.A_REVERSE | curses.A_BOLD
        self.c["hdr"] = curses.A_REVERSE
        self.c["alert"] = self.c["red"] | curses.A_REVERSE | curses.A_BOLD
        self.c["okbadge"] = self.c["green"] | curses.A_REVERSE | curses.A_BOLD

    def tag_attr(self, tag):
        cmap = {"BOUNCE": "red", "REJECT": "magenta", "PFWD": "yellow", "RATE": "cyan"}
        return self.c[cmap.get(tag, "red")] | curses.A_BOLD

    def put(self, y, x, text, attr=0):
        H, W = self.scr.getmaxyx()
        if y < 0 or y >= H or x >= W:
            return
        text = strip_ctrl(text)
        text = text[: max(0, W - x - (1 if y == H - 1 else 0))]
        if not text:
            return
        try:
            self.scr.addstr(y, x, text, attr)
        except (curses.error, ValueError):
            pass

    def flash(self, msg, kind="green", secs=5):
        with self._flash_lock:
            self.flash_msg = clean_one_line(msg)
            self.flash_attr = self.c[kind] | curses.A_BOLD
            self.flash_until = time.time() + secs

    # -- data
    def rebuild(self):
        msgs = self.snap["msgs"] if self.snap else []
        q = QFILTERS[self.qf]
        v = msgs if q == "all" else [m for m in msgs if m["queue"] == q]
        if self.filter:
            f = self.filter.lower()
            v = [m for m in v if msg_matches(m, f)]
        s = SORTS[self.sort]
        if s == "age":
            key = lambda m: (m["arrival"], m["id"])
        elif s == "size":
            key = lambda m: (-m["size"], m["id"])
        elif s == "sender":
            key = lambda m: (m["sender"].lower(), m["arrival"])
        elif s == "recipient":
            key = lambda m: (m["rdomain"], m["rcpts"][0][0].lower() if m["rcpts"] else "", m["arrival"])
        else:
            key = lambda m: (QUEUES.index(m["queue"]) if m["queue"] in QUEUES else 9, m["arrival"])
        self.view = sorted(v, key=key, reverse=self.reverse)
        if self.snap:
            self.marked &= self.snap["ids"]
        idx = (
            None
            if self.sel == 0
            else next((i for i, m in enumerate(self.view) if m["id"] == self.sel_id), None)
        )
        if idx is not None:
            self.sel = idx
        self.sel = max(0, min(self.sel, len(self.view) - 1))
        self.sel_id = self.view[self.sel]["id"] if self.view else None
        self.dirty = False

    def move(self, delta=None, to=None):
        if not self.view:
            return
        self.sel = to if to is not None else self.sel + delta
        self.sel = max(0, min(self.sel, len(self.view) - 1))
        self.sel_id = self.view[self.sel]["id"]

    # -- drawing
    def draw(self):
        s = self.scr
        s.erase()
        H, W = s.getmaxyx()
        self.compact = bool(self.args.compact) or H < 25 or W < 80
        if W < 40 or H < 8:
            self.put(0, 0, "pfqtop: terminal too small (%dx%d), need 40x8" % (W, H), self.c["alert"])
            s.refresh()
            return
        g, c, snap = self.g, self.c, self.snap
        now = time.time()

        # title bar with Postfix service health badge
        with self.col.lock:
            pf_ok, pf_state = self.col.pf_ok, self.col.pf_state
            eff = self.col.effective_interval
        left = " %s pfqtop  %s  Postfix %s " % (g["dot"], self.hostname, self.pf_version)
        badge = " UP " if pf_ok else " DOWN:%s " % pf_state
        mode = "  READ-ONLY" if self.args.readonly else ("" if self.is_root else "  (not root: actions off)")
        every = "%g" % self.col.interval
        if eff > self.col.interval + 0.5:
            every += "->%.0f" % eff  # auto back-off on slow polls
        right = "%severy %ss  %s " % (
            "PAUSED  " if self.paused else "",
            every,
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        if len(left) + len(badge) + len(mode) + len(right) > W:  # narrow terminal: shorten
            left, mode = " %s pfqtop " % g["dot"], ""
            if len(left) + len(badge) + len(right) > W:
                right = right[-9:]
        self.put(0, 0, " " * W, c["title"])
        self.put(0, 0, left, c["title"])
        self.put(0, len(left), badge, c["okbadge"] if pf_ok else c["alert"])
        self.put(0, len(left) + len(badge), mode, c["title"])
        self.put(0, max(0, W - len(right)), right, c["title"] | (curses.A_BLINK if self.paused else 0))

        if snap is None:
            self.put(3, 2, "Reading mail queue (postqueue -j) ...", curses.A_BOLD)
            self.draw_footer(H, W)
            s.refresh()
            return

        if self.compact:
            y_tab = self.draw_compact_summary(snap, W, now)
            self.draw_table(y_tab, H, W)
            self.draw_footer(H, W)
            s.refresh()
            return

        # cards (rows 1..3)
        cnt = snap["counts"]
        cards = [("TOTAL", snap["total"], 0)] + [(q.upper(), cnt.get(q, 0), c[QCOLOR[q]]) for q in QUEUES]
        cw = W // len(cards)
        for i, (label, val, attr) in enumerate(cards):
            self.card(1, i * cw, cw, label, val, attr if val else 0)

        self.draw_metrics(4, snap, now)
        # sparklines (rows 5..6)
        with self.col.lock:
            hist = list(self.col.history)
        self.spark(5, W, "Total   ", [h[1] for h in hist], c["cyan"])
        self.spark(6, W, "Deferred", [h[2] for h in hist], c["yellow"])

        # live mail.log throughput, bounces & PostFWD panel (rows 7..7+lh-1)
        lh = 6 if H >= 36 else 5
        self.draw_log_panels(7, lh, W)

        # top-N panels
        y_top = 7 + lh
        n = 4 if H >= 38 else 3
        ph = n + 2
        w1 = W * 26 // 100
        w2 = W * 30 // 100
        w3 = W - w1 - w2
        self.panel(y_top, 0, ph, w1, "Top recipient domains", snap["domains"][:n], c["cyan"], True)
        self.panel(y_top, w1, ph, w2, "Top senders", snap["senders"][:n], c["magenta"], True)
        self.panel(y_top, w1 + w2, ph, w3, "Top deferral reasons", snap["reasons"][:n], c["yellow"], False)

        # message table
        self.draw_table(y_top + ph, H, W)
        self.draw_footer(H, W)
        s.refresh()

    def draw_metrics(self, y, snap, now):
        c, g = self.c, self.g
        x = 1
        oldest = human_age(now - snap["oldest"]) if snap["oldest"] else "-"
        old_attr = (
            c["red"]
            if snap["oldest"] and now - snap["oldest"] > 86400
            else c["yellow"]
            if snap["oldest"] and now - snap["oldest"] > 3600
            else c["green"]
        )
        for label, val, attr in (
            ("Size", human_size(snap["size"]), 0),
            ("Recipients", str(snap["rcpts"]), 0),
            ("Oldest", oldest, old_attr),
            ("Q-In", "%.1f/m" % snap["rate_in"], c["cyan"]),
            ("Q-Out", "%.1f/m" % snap["rate_out"], c["green"]),
            ("Poll", "%dms" % snap["poll_ms"], 0),
        ):
            self.put(y, x, label + " ", 0)
            x += len(label) + 1
            self.put(y, x, val, attr | curses.A_BOLD)
            x += len(val)
            if label != "Poll":
                self.put(y, x, g["sep"], 0)
                x += len(g["sep"])

    def draw_compact_summary(self, snap, W, now):
        """Small-terminal header: queue counts, metrics and (if room) log rates. Returns table row."""
        c, cnt = self.c, snap["counts"]
        x = 1
        for label, val, attr in [("TOTAL", snap["total"], 0)] + [
            (q, cnt.get(q, 0), c[QCOLOR[q]]) for q in QUEUES
        ]:
            t = "%s %d" % (label, val)
            self.put(1, x, t, (attr if val else 0) | curses.A_BOLD)
            x += len(t) + 2
        self.draw_metrics(2, snap, now)
        H = self.scr.getmaxyx()[0]
        if H < 12:
            return 3
        lsnap = self.tailer.snapshot()
        r = lsnap["rates"]
        txt = "Log/min  sent %.0f  defer %.0f  bounce %.0f  rej %.0f  pfwd %.0f  rate %.0f" % (
            r["sent"], r["deferred"], r["bounced"], r["rejected"], r["postfwd"], r["ratelimit"],
        )
        self.put(3, 1, lsnap["error"] or txt, c["red"] if lsnap["error"] else 0)
        return 4

    def draw_box(self, y, x, h, w, title, title_attr):
        g, dim = self.g, 0
        self.put(y, x, g["tl"] + g["h"], dim)
        t = " %s " % title
        max_t = max(0, w - 4)
        t = t[:max_t]
        self.put(y, x + 2, t, title_attr)
        self.put(y, x + 2 + len(t), g["h"] * max(0, w - 3 - len(t)) + g["tr"], dim)
        for i in range(1, h - 1):
            self.put(y + i, x, g["v"], dim)
            self.put(y + i, x + w - 1, g["v"], dim)
        self.put(y + h - 1, x, g["bl"] + g["h"] * max(0, w - 2) + g["br"], dim)

    def draw_log_panels(self, y, h, W):
        lsnap = self.tailer.snapshot()
        c, g = self.c, self.g
        w_left = max(42, W * 42 // 100)
        w_right = W - w_left

        # Left: Live throughput rates & session totals
        src = lsnap["source"]
        self.draw_box(y, 0, h, w_left, "Live Log Throughput (%s)" % src, c["green"] | curses.A_BOLD)
        if lsnap["error"]:
            self.put(y + 1, 2, self.fit(lsnap["error"], w_left - 4), c["red"])
        elif src == "disabled":
            self.put(y + 1, 2, "(disabled via --log-source off)", 0)
        else:
            rates = lsnap["rates"]
            tots = lsnap["totals"]
            half = (w_left - 4) // 2

            def cell(row, col_x, label, key, attr):
                rval = "%.0f/m" % rates.get(key, 0.0)
                tval = "(%d)" % tots.get(key, 0)
                self.put(row, col_x, "%-9s" % label, 0)
                self.put(row, col_x + 9, "%5s " % rval, attr | curses.A_BOLD)
                self.put(row, col_x + 15, tval[: max(0, half - 15)], 0)

            cell(y + 1, 2, "Sent", "sent", c["green"])
            cell(y + 1, 2 + half, "Deferred", "deferred", c["yellow"] if tots.get("deferred") else 0)
            cell(y + 2, 2, "Bounced", "bounced", c["red"] if tots.get("bounced") else 0)
            cell(y + 2, 2 + half, "SMTP Rej", "rejected", c["magenta"] if tots.get("rejected") else 0)
            cell(y + 3, 2, "PostFWD", "postfwd", c["yellow"] if tots.get("postfwd") else 0)
            cell(y + 3, 2 + half, "RateLim", "ratelimit", c["cyan"] if tots.get("ratelimit") else 0)
            if h >= 6:
                exp = tots.get("expired", 0)
                up = human_age(time.time() - self.tailer.started)
                self.put(
                    y + 4,
                    2,
                    self.fit("Expired: %d   %s   Window: 1m rolling (session %s)" % (exp, g["dot"], up), w_left - 4),
                    0,
                )

        # Right: Recent bounces, SMTP rejects & PostFWD hits
        bounces = lsnap["bounces"]
        rtitle = "Recent Bounces, Rejects & PostFWD (%d) [l]" % len(bounces)
        self.draw_box(y, w_left, h, w_right, rtitle, (c["red"] if bounces else c["cyan"]) | curses.A_BOLD)
        inner_rows = h - 2
        iw = w_right - 4
        if not bounces:
            msg = "(no bounces, rejects, or PostFWD blocks since start)" if not lsnap["error"] else "(log unavailable)"
            self.put(y + 1, w_left + 2, self.fit(msg, iw), 0)
        else:
            for i, (ts, tag, addr, reason, _) in enumerate(bounces[:inner_rows]):
                ry = y + 1 + i
                self.put(ry, w_left + 2, ts + " ", 0)
                self.put(ry, w_left + 11, "%-6s " % tag, self.tag_attr(tag))
                rem = iw - 16
                if rem > 8:
                    aw = min(24, rem // 2)
                    self.put(ry, w_left + 18, self.fit(addr, aw), curses.A_BOLD)
                    rw = rem - aw - 1
                    if rw > 3:
                        self.put(ry, w_left + 18 + aw + 1, self.fit(reason, rw), c["yellow"])

    def card(self, y, x, w, label, value, attr):
        g = self.g
        dim = 0
        fill = max(0, w - len(label) - 5)
        self.put(y, x, g["tl"] + g["h"], dim)
        self.put(y, x + 2, " %s " % label, attr | curses.A_BOLD if attr != 0 else dim)
        self.put(y, x + 4 + len(label), g["h"] * fill + g["tr"], dim)
        self.put(y + 1, x, g["v"], dim)
        self.put(y + 1, x + w - 1, g["v"], dim)
        v = "{:,}".format(value)
        self.put(y + 1, x + max(1, (w - len(v)) // 2), v, attr | curses.A_BOLD)
        self.put(y + 2, x, g["bl"] + g["h"] * (w - 2) + g["br"], dim)

    def spark(self, y, W, label, values, attr):
        chars = self.g["spark"]
        self.put(y, 1, label, 0)
        cur = values[-1] if values else 0
        hi = max(values) if values else 0
        tail = " now %-6d max %-6d" % (cur, hi)
        width = W - len(label) - len(tail) - 3
        vals = values[-width:] if width > 0 else []
        line = ""
        for v in vals:
            if hi <= 0 or v <= 0:
                line += " " if hi > 0 else chars[0]
            else:
                line += chars[max(1, int(round(v * (len(chars) - 1) / hi)))]
        self.put(y, 2 + len(label) + (width - len(line)), line, attr)
        self.put(y, W - len(tail) - 1, tail, 0)

    def panel(self, y, x, h, w, title, items, attr, bars):
        self.draw_box(y, x, h, w, title, attr | curses.A_BOLD)
        iw = w - 2
        if not items:
            self.put(y + 1, x + 2, "(none)", 0)
            return
        top = items[0][1]
        cw = len(str(top))
        bw = min(12, iw // 4) if bars else 0
        nw = iw - bw - cw - (4 if bw else 3)
        for i, (name, count) in enumerate(items[: h - 2]):
            name = name if len(name) <= nw else name[: nw - 1] + ("…" if self.utf8 else "~")
            self.put(y + 1 + i, x + 2, name.ljust(nw))
            if bw:
                blen = max(1, int(round(count * bw / top)))
                self.put(y + 1 + i, x + 3 + nw, self.g["bar"] * blen, attr)
            self.put(y + 1 + i, x + 1 + iw - cw - 1, str(count).rjust(cw), curses.A_BOLD)

    def draw_table(self, y0, H, W):
        g, c = self.g, self.c
        snap = self.snap
        arrow = g["up"] if self.reverse else g["down"]
        info = [
            ("%d" % len(self.view), curses.A_BOLD),
            (" of %d messages" % snap["total"], 0),
            (g["sep"] + "queue: ", 0),
            (QFILTERS[self.qf], c[QCOLOR.get(QFILTERS[self.qf], "")] | curses.A_BOLD),
            (g["sep"] + "sort: ", 0),
            (SORTS[self.sort] + " " + arrow, curses.A_BOLD),
            (g["sep"] + "search: ", 0),
            (self.filter or "-", c["yellow"] | curses.A_BOLD if self.filter else 0),
        ]
        if self.marked:
            info += [(g["sep"] + "marked: ", 0), (str(len(self.marked)), c["magenta"] | curses.A_BOLD)]
        x = 1
        for t, a in info:
            self.put(y0, x, t, a)
            x += len(t)
        info_end = x

        idw = max([10] + [len(m["id"]) for m in self.view[:500]])
        fixed = 2 + idw + 1 + 8 + 1 + 7 + 1 + 7 + 1
        rest = W - fixed
        fw = tw = max(12, min(32, rest // 3))
        rw = max(0, rest - fw - tw - 2)
        cols = [
            ("", 2), ("QUEUE ID", idw), ("QUEUE", 8), ("AGE", 7), ("SIZE", 7),
            ("FROM", fw), ("TO", tw), ("REASON", rw),
        ]
        hdr = " ".join(t.ljust(w) if t not in ("AGE", "SIZE") else t.rjust(w) for t, w in cols)
        self.put(y0 + 1, 0, hdr.ljust(W), c["hdr"])

        rows = max(0, H - 1 - (y0 + 2))
        if self.sel < self.top:
            self.top = self.sel
        if rows > 0 and self.sel >= self.top + rows:
            self.top = self.sel - rows + 1
        self.top = max(0, min(self.top, max(0, len(self.view) - rows)))

        if not self.view:
            msg = (
                "Queue is empty " + ("\u2714" if self.utf8 else ":-)")
                if not snap["total"]
                else "No messages match the current queue/search filter"
            )
            self.put(y0 + 3, max(0, (W - len(msg)) // 2), msg, c["green"] | curses.A_BOLD)
            return

        now = time.time()
        for r in range(rows):
            i = self.top + r
            if i >= len(self.view):
                break
            m = self.view[i]
            y = y0 + 2 + r
            sel = i == self.sel
            base = curses.A_REVERSE if sel else 0
            age = now - m["arrival"]
            age_attr = c["red"] if age > 86400 else c["yellow"] if age > 3600 else 0
            to = m["rcpts"][0][0] if m["rcpts"] else ""
            if len(m["rcpts"]) > 1:
                to = "%s +%d" % (to, len(m["rcpts"]) - 1)
            reason = clean_one_line(m["reason"])
            mark = m["id"] in self.marked
            segs = [
                ((g["dot"] if mark else " ") + " ", c["magenta"] | curses.A_BOLD),
                (m["id"].ljust(idw), curses.A_BOLD if mark else 0),
                (m["queue"].ljust(8), c[QCOLOR.get(m["queue"], "")]),
                (human_age(age).rjust(7), age_attr),
                (human_size(m["size"]).rjust(7), 0),
                (self.fit(m["sender"], fw), 0),
                (self.fit(to, tw), 0),
                (self.fit(reason, rw), 0),
            ]
            if sel:
                self.put(y, 0, " " * W, base)
            x = 0
            for t, a in segs:
                self.put(y, x, t, a | base)
                x += len(t) + 1

        if len(self.view) > rows and rows > 0:
            pct = "%d-%d/%d" % (self.top + 1, min(len(self.view), self.top + rows), len(self.view))
            if info_end < W - len(pct) - 2:
                self.put(y0, W - len(pct) - 1, pct, 0)

    def fit(self, text, w):
        if w <= 0:
            return ""
        text = clean_one_line(text)
        if len(text) <= w:
            return text.ljust(w)
        return text[: w - 1] + ("…" if self.utf8 else "~")

    def draw_footer(self, H, W):
        y = H - 1
        with self._flash_lock:
            fmsg, fattr, funtil = self.flash_msg, self.flash_attr, self.flash_until
        if fmsg and time.time() < funtil:
            self.put(y, 0, (" " + fmsg).ljust(W), fattr | curses.A_REVERSE)
            return
        with self.col.lock:
            err = self.col.error
        if err:
            self.put(y, 0, (" ! " + err).ljust(W), self.c["alert"])
            return
        keys = [
            ("?", "help"), ("Enter", "view"), ("l", "events"), ("/", "search"), ("Tab", "queue"),
            ("s", "sort"), ("Spc", "mark"), ("d", "del"), ("h", "hold"), ("u", "release"),
            ("r", "requeue"), ("i", "deliver"), ("f", "flush"), ("p", "pause"), ("q", "quit"),
        ]
        x = 0
        for k, label in keys:
            if x + len(k) + len(label) + 3 > W:
                break
            self.put(y, x, " " + k, self.c["cyan"] | curses.A_BOLD)
            x += len(k) + 1
            self.put(y, x, " " + label + " ", 0)
            x += len(label) + 2

    # -- interaction helpers
    def confirm(self, text):
        H, W = self.scr.getmaxyx()
        self.put(H - 1, 0, (" " + text + "  [y/N] ").ljust(W), self.c["alert"])
        self.scr.refresh()
        self.scr.timeout(-1)
        try:
            ch = self.scr.getch()
        finally:
            self.scr.timeout(250)
        return ch in (ord("y"), ord("Y"))

    def search_prompt(self):
        old = self.filter
        buf = self.filter
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        self.scr.timeout(-1)
        try:
            while True:
                self.filter = buf
                self.rebuild()
                self.draw()
                H, W = self.scr.getmaxyx()
                label = " Search: "
                self.put(H - 1, 0, (label + buf).ljust(W), self.c["hdr"])
                try:
                    self.scr.move(H - 1, min(len(label) + len(buf), W - 2))
                except curses.error:
                    pass
                try:
                    ch = self.scr.get_wch()
                except curses.error:
                    continue
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    break
                if ch == "\x1b":
                    buf = old
                    break
                if ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                    buf = buf[:-1]
                elif ch == "\x15":
                    buf = ""
                elif isinstance(ch, str) and ch.isprintable():
                    buf += ch
        finally:
            self.scr.timeout(250)
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        self.filter = buf.strip()
        self.dirty = True

    def pager(self, title, lines, extra=None):
        """Scrollable viewer. lines: list of str or (str, attr). extra: {key: (hint, fn)}"""
        extra = extra or {}
        top = 0
        self.scr.timeout(-1)
        try:
            while True:
                H, W = self.scr.getmaxyx()
                wrapped = []
                for ln in lines:
                    t, a = (ln, 0) if isinstance(ln, str) else ln
                    t = t.replace("\x00", " ").expandtabs(4)
                    w = max(10, W - 2)
                    chunks = [t[i : i + w] for i in range(0, len(t), w)] or [""]
                    wrapped += [(ch, a) for ch in chunks]
                rows = max(1, H - 2)
                top = max(0, min(top, max(0, len(wrapped) - rows)))
                self.scr.erase()
                self.put(0, 0, (" " + title).ljust(W), self.c["title"])
                for i in range(rows):
                    if top + i < len(wrapped):
                        t, a = wrapped[top + i]
                        self.put(1 + i, 1, t, a)
                hints = "  Up/Dn PgUp/PgDn scroll   q/Esc back"
                for k, (hint, _) in extra.items():
                    hints += "   %s %s" % (chr(k), hint)
                pos = " %d-%d/%d " % (
                    min(top + 1, len(wrapped)),
                    min(top + rows, len(wrapped)),
                    len(wrapped),
                )
                self.put(H - 1, 0, hints.ljust(W), self.c["hdr"])
                self.put(H - 1, W - len(pos) - 1, pos, self.c["hdr"])
                self.scr.refresh()
                ch = self.scr.getch()
                if ch in (ord("q"), 27, curses.KEY_LEFT, ord("\n"), curses.KEY_ENTER):
                    return
                elif ch in (curses.KEY_DOWN, ord("j")):
                    top += 1
                elif ch in (curses.KEY_UP, ord("k")):
                    top -= 1
                elif ch in (curses.KEY_NPAGE, ord(" ")):
                    top += rows
                elif ch == curses.KEY_PPAGE:
                    top -= rows
                elif ch in (curses.KEY_HOME, ord("g")):
                    top = 0
                elif ch in (curses.KEY_END, ord("G")):
                    top = len(wrapped)
                elif ch in extra:
                    title, lines = extra[ch][1]()
                    top = 0
        finally:
            self.scr.timeout(250)

    def postcat_lines(self, mid, flags):
        """Stream postcat safely with line and byte caps so huge emails never freeze the UI."""
        cmd = [self.postcat] + flags + ["-q", mid]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                errors="replace",
            )
        except OSError as e:
            return [("%s: %s" % (self.postcat, e.strerror or e), self.c["red"] | curses.A_BOLD)]

        out_l = []
        total_bytes = 0
        truncated = False
        try:
            for line in proc.stdout:
                total_bytes += len(line)
                if len(out_l) >= POSTCAT_MAX_LINES or total_bytes > POSTCAT_MAX_BYTES:
                    truncated = True
                    proc.terminate()
                    break
                l = line.rstrip("\r\n").replace("\x00", " ")
                if l.startswith("*** "):
                    out_l.append((l, self.c["cyan"] | curses.A_BOLD))
                elif re.match(r"^[A-Za-z0-9-]+: ", l):
                    out_l.append((l, self.c["yellow"]))
                else:
                    out_l.append(l)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            err = proc.stderr.read() if proc.stderr else ""
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        if not truncated and proc.returncode != 0:
            msg = last_line(err, "postcat failed (exit %d)" % proc.returncode)
            hint = "" if self.is_root else "  (postcat needs root: run pfqtop with sudo)"
            return [(msg + hint, self.c["red"] | curses.A_BOLD)]

        if truncated:
            out_l.append(
                (
                    "... (truncated at %d lines / %s to protect memory)"
                    % (POSTCAT_MAX_LINES, human_size(POSTCAT_MAX_BYTES)),
                    self.c["yellow"] | curses.A_BOLD,
                )
            )
        return out_l

    def details(self):
        if not self.view:
            return
        m = self.view[self.sel]
        b, c = curses.A_BOLD, self.c
        now = time.time()
        arr = datetime.datetime.fromtimestamp(m["arrival"]).strftime("%Y-%m-%d %H:%M:%S")

        def kv(k, v, a=b):
            return ("%-13s %s" % (k, v), a)

        lines = [
            kv("Queue ID", m["id"]),
            kv("Queue", m["queue"], c[QCOLOR.get(m["queue"], "")] | b),
            kv("Arrived", "%s  (%s ago)" % (arr, human_age(now - m["arrival"]))),
            kv("Size", "%s  (%d bytes)" % (human_size(m["size"]), m["size"])),
            kv("Sender", m["sender"]),
            kv("Forced expire", "yes" if m["expire"] else "no"),
            "",
            ("Recipients (%d)" % len(m["rcpts"]), c["cyan"] | b),
        ]
        for addr, reason in m["rcpts"]:
            lines.append(("  " + self.g["dot"] + " " + addr, b))
            if reason:
                lines.append(("      " + reason, c["yellow"]))
        mid = m["id"]
        extra = {
            ord("H"): ("headers", lambda: ("postcat -hq " + mid, self.postcat_lines(mid, ["-h"]))),
            ord("c"): ("full message", lambda: ("postcat -q " + mid, self.postcat_lines(mid, []))),
        }
        self.pager("Message %s" % mid, lines, extra)

    def bounce_log_viewer(self):
        def build():
            lsnap = self.tailer.snapshot()
            bounces = lsnap["bounces"]
            if not bounces:
                msg = lsnap["error"] or "No bounces, rejects, or PostFWD blocks captured since start."
                return ("Recent Log Events (%s)" % lsnap["source"], [(msg, 0)])
            lines = []
            for ts, tag, addr, reason, raw in bounces:
                lines.append(("%s  %-6s  %s" % (ts, tag, addr), self.tag_attr(tag)))
                lines.append(("   " + (reason or raw), self.c["yellow"]))
                lines.append("")
            return ("Recent Bounces, Rejects & PostFWD (%d, newest first)" % len(bounces), lines)

        title, lines = build()
        self.pager(title, lines, extra={ord("R"): ("refresh", build)})

    def help(self):
        b, cy = curses.A_BOLD, self.c["cyan"] | curses.A_BOLD
        rows = [
            ("Navigation", None),
            ("Up/Down  j/k", "move selection"),
            ("PgUp/PgDn", "page"),
            ("Home/End  g/G", "first / last"),
            ("Enter", "message details (then H = headers, c = full message via postcat)"),
            ("l", "view recent bounces, SMTP rejects & PostFWD blocks"),
            ("View", None),
            ("Tab / Shift-Tab", "cycle queue filter: all, active, incoming, deferred, hold, maildrop"),
            ("0-5", "jump to queue filter (0 = all)"),
            ("/", "search id, sender, recipients and reason (live; Esc cancels, empty clears)"),
            ("s / o", "cycle sort field (age, size, sender, recipient, queue) / reverse order"),
            ("p", "pause / resume updates"),
            ("+ / -", "slower / faster refresh (slow polls back off automatically)"),
            ("R", "refresh now"),
            ("Selection", None),
            ("Space", "mark / unmark message"),
            ("a", "mark all shown / clear marks"),
            ("Esc", "clear search, then clear marks"),
            ("Actions (root, ask for confirmation; apply to marked messages, else the selected one)", None),
            ("d", "delete             (postsuper -d)"),
            ("h", "put on hold        (postsuper -h)"),
            ("u", "release from hold  (postsuper -H)"),
            ("r", "requeue            (postsuper -r)"),
            ("i", "deliver now        (postqueue -i, runs in background)"),
            ("f", "flush whole queue  (postqueue -f)"),
            ("", ""),
            ("q", "quit"),
            ("", ""),
            ("Notes", None),
            ("Live Log", "tails /var/log/mail.log or journald (postfix + postfwd)"),
            ("PFWD / RATE", "PostFWD policy blocks & rate-limit hits (deduplicated from SMTP Rej)"),
            ("Q-In / Q-Out", "messages entering/leaving the queue between polls (lingering mail only)"),
            ("Age colours", "white < 1h, yellow < 1 day, red > 1 day"),
        ]
        lines = []
        for k, v in rows:
            if v is None:
                lines += ["", (k, cy)]
            else:
                lines.append(("  %-18s %s" % (k, v), b if k else 0))
        self.pager("pfqtop %s  help" % VERSION, lines)

    def target_ids(self):
        if self.marked:
            return sorted(self.marked)
        if self.view:
            return [self.view[self.sel]["id"]]
        return []

    def can_act(self, need_root=True):
        if self.args.readonly:
            self.flash("Read-only mode: actions are disabled", "red")
            return False
        if need_root and not self.is_root:
            self.flash("This action needs root: run pfqtop with sudo", "red")
            return False
        return True

    def postsuper_action(self, key):
        names = {
            "d": ("Delete", "-d"),
            "h": ("Hold", "-h"),
            "u": ("Release", "-H"),
            "r": ("Requeue", "-r"),
        }
        label, flag = names[key]
        ids = self.target_ids()
        if not ids or not self.can_act():
            return
        what = ids[0] if len(ids) == 1 else "%d marked messages" % len(ids)
        if not self.confirm("%s %s?" % (label, what)):
            self.flash("Cancelled", "yellow", 2)
            return
        rc, out, err = run([self.postsuper, flag, "-"], inp="\n".join(ids) + "\n")
        msg = last_line(err) or last_line(out) or ("%s: done" % label)
        self.flash(msg, "green" if rc == 0 else "red")
        if rc == 0:
            self.marked.clear()
        self.col.wake.set()

    def deliver_now(self):
        ids = self.target_ids()
        if not ids or not self.can_act(need_root=False):
            return
        what = ids[0] if len(ids) == 1 else "%d marked messages" % len(ids)
        prompt = (
            "Schedule %s one-by-one? (Tip: 'f' flushes whole queue)" % what
            if len(ids) > 20
            else "Attempt delivery of %s now?" % what
        )
        if not self.confirm(prompt):
            self.flash("Cancelled", "yellow", 2)
            return
        self.marked.clear()
        self.flash("Scheduling delivery for %s..." % what, "cyan", 10)

        def worker(batch):
            bad = None
            ok = 0
            for mid in batch:
                rc, _, err = run([self.postqueue, "-i", mid], timeout=15)
                if rc == 0:
                    ok += 1
                else:
                    bad = last_line(err, "postqueue -i failed")
            if bad:
                self.flash("Scheduled %d/%d (last err: %s)" % (ok, len(batch), bad), "red")
            else:
                self.flash("Delivery scheduled for %s" % what, "green")
            self.col.wake.set()

        threading.Thread(target=worker, args=(list(ids),), daemon=True).start()

    def flush(self):
        if not self.can_act(need_root=False):
            return
        if not self.confirm("Flush the whole queue (postqueue -f)?"):
            self.flash("Cancelled", "yellow", 2)
            return
        rc, _, err = run([self.postqueue, "-f"])
        self.flash(
            last_line(err, "postqueue -f failed") if rc else "Queue flush requested",
            "red" if rc else "green",
        )
        self.col.wake.set()

    # -- main loop
    def loop(self):
        while True:
            if not self.paused:
                with self.col.lock:
                    snap = self.col.snap
                if snap is not self.snap:
                    self.snap = snap
                    self.dirty = True
            if self.dirty:
                self.rebuild()
            self.draw()
            ch = self.scr.getch()
            if ch == -1:
                continue
            if self.handle(ch) is False:
                return

    def handle(self, ch):
        H, _ = self.scr.getmaxyx()
        page = max(1, H - (8 if self.compact else 23))
        if ch in (ord("q"), ord("Q")):
            return False
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.move(1)
        elif ch in (curses.KEY_UP, ord("k")):
            self.move(-1)
        elif ch == curses.KEY_NPAGE:
            self.move(page)
        elif ch == curses.KEY_PPAGE:
            self.move(-page)
        elif ch in (curses.KEY_HOME, ord("g")):
            self.move(to=0)
        elif ch in (curses.KEY_END, ord("G")):
            self.move(to=len(self.view) - 1)
        elif ch == ord("\t"):
            self.qf = (self.qf + 1) % len(QFILTERS)
            self.dirty = True
        elif ch == curses.KEY_BTAB:
            self.qf = (self.qf - 1) % len(QFILTERS)
            self.dirty = True
        elif ord("0") <= ch <= ord("5"):
            self.qf = ch - ord("0")
            self.dirty = True
        elif ch == ord("s"):
            self.sort = (self.sort + 1) % len(SORTS)
            self.dirty = True
        elif ch == ord("o"):
            self.reverse = not self.reverse
            self.dirty = True
        elif ch == ord("/"):
            self.search_prompt()
        elif ch == 27:
            if self.filter:
                self.filter = ""
                self.dirty = True
            else:
                self.marked.clear()
        elif ch == ord(" "):
            if self.view:
                mid = self.view[self.sel]["id"]
                self.marked.symmetric_difference_update({mid})
                self.move(1)
        elif ch == ord("a"):
            ids = {m["id"] for m in self.view}
            if ids and ids <= self.marked:
                self.marked.clear()
            else:
                self.marked |= ids
        elif ch in (ord("\n"), ord("\r"), curses.KEY_ENTER, curses.KEY_RIGHT):
            self.details()
        elif ch == ord("l"):
            self.bounce_log_viewer()
        elif ch == ord("?"):
            self.help()
        elif ch == ord("p"):
            self.paused = not self.paused
            self.flash("Paused" if self.paused else "Resumed", "yellow", 2)
        elif ch in (ord("+"), ord("=")):
            self.col.interval = min(60, self.col.interval + (1 if self.col.interval >= 1 else 0.5))
            self.col.wake.set()
        elif ch in (ord("-"), ord("_")):
            self.col.interval = max(0.5, self.col.interval - (1 if self.col.interval > 1 else 0.5))
            self.col.wake.set()
        elif ch in (ord("R"), 12):  # R or Ctrl-L
            self.col.wake.set()
            self.scr.clear()
        elif ch in (ord("d"), ord("h"), ord("u"), ord("r")):
            self.postsuper_action(chr(ch))
        elif ch == ord("i"):
            self.deliver_now()
        elif ch == ord("f"):
            self.flush()
        elif ch == curses.KEY_RESIZE:
            self.scr.clear()
        return True


# -------------------------------------------------------------------- once --

STATUS_NAMES = ("OK", "WARNING", "CRITICAL", "UNKNOWN")
METRIC_LABELS = {"total": "total", "deferred": "deferred", "oldest": "oldest age (s)"}


def queue_metrics(s, now):
    return {
        "total": s["total"],
        "deferred": s["counts"].get("deferred", 0),
        "oldest": int(now - s["oldest"]) if s["oldest"] else 0,
    }


def evaluate(s, now, limits):
    """Nagios-style evaluation. limits: {metric: (warn, crit)}. Returns (level, [alert text])."""
    level, alerts = 0, []
    if not s["pf_ok"]:
        level = 2
        alerts.append("postfix is %s" % s["pf_state"])
    for key, val in queue_metrics(s, now).items():
        warn, crit = limits.get(key, (None, None))
        if crit is not None and val >= crit:
            level = 2
            alerts.append("%s %d >= %d" % (METRIC_LABELS[key], val, crit))
        elif warn is not None and val >= warn:
            level = max(level, 1)
            alerts.append("%s %d >= %d" % (METRIC_LABELS[key], val, warn))
    return level, alerts


def print_once(col, as_json=False, limits=None):
    limits = limits or {}
    col.poll()
    if col.error:
        if as_json:
            print(json.dumps({"status": "UNKNOWN", "error": col.error}))
        else:
            print(col.error, file=sys.stderr)
        return 3
    s = col.snap
    now = time.time()
    level, alerts = evaluate(s, now, limits)
    if as_json:
        print(
            json.dumps(
                {
                    "status": STATUS_NAMES[level],
                    "alerts": alerts,
                    "host": socket.getfqdn(),
                    "time": datetime.datetime.now().isoformat(timespec="seconds"),
                    "postfix": {"ok": s["pf_ok"], "state": s["pf_state"]},
                    "total": s["total"],
                    "size_bytes": s["size"],
                    "recipients": s["rcpts"],
                    "queues": {q: s["counts"].get(q, 0) for q in QUEUES},
                    "oldest_age_s": queue_metrics(s, now)["oldest"],
                    "top_domains": dict(s["domains"]),
                    "top_senders": dict(s["senders"]),
                    "top_reasons": dict(s["reasons"]),
                }
            )
        )
        return level
    if limits or level:
        print("%s%s" % (STATUS_NAMES[level], (": " + "; ".join(alerts)) if alerts else ""))
    print(
        "Postfix (%s) queue on %s at %s"
        % (s["pf_state"], socket.getfqdn(), datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    )
    print(
        "  total %d  (%s)  " % (s["total"], human_size(s["size"]))
        + "  ".join("%s %d" % (q, s["counts"].get(q, 0)) for q in QUEUES)
    )
    if s["oldest"]:
        print("  oldest message: %s" % human_age(now - s["oldest"]))
    for title, items in (
        ("Top recipient domains", s["domains"]),
        ("Top senders", s["senders"]),
        ("Top deferral reasons", s["reasons"]),
    ):
        if items:
            print("\n" + title + ":")
            for name, n in items[:5]:
                print("  %6d  %s" % (n, name))
    return level


def main():
    ap = argparse.ArgumentParser(description="Real-time Postfix mail queue & log monitor.")
    ap.add_argument("-i", "--interval", type=float, default=2.0, help="refresh interval in seconds (default 2)")
    ap.add_argument("--readonly", action="store_true", help="disable all queue-changing actions")
    ap.add_argument("--ascii", action="store_true", help="use plain ASCII instead of Unicode box/graph characters")
    ap.add_argument("--compact", action="store_true", help="compact layout (also used automatically below 80x25)")
    ap.add_argument("--once", action="store_true", help="print a one-shot text summary and exit")
    chk = ap.add_argument_group("--once options (exit code 0 OK, 1 WARNING, 2 CRITICAL, 3 UNKNOWN)")
    chk.add_argument("--json", action="store_true", help="print the summary as JSON")
    for metric, kind in (("total", int), ("deferred", int), ("oldest", parse_age)):
        hint = " (e.g. 30m, 2h, 1d)" if metric == "oldest" else ""
        for level in ("warn", "crit"):
            chk.add_argument(
                "--%s-%s" % (level, metric), type=kind, metavar="N" if kind is int else "AGE",
                help="%s when %s >= N%s" % (level.upper(), metric, hint),
            )
    ap.add_argument(
        "--log-source",
        choices=("auto", "file", "journal", "off"),
        default="auto",
        help="live log source for throughput/bounces (default: auto)",
    )
    ap.add_argument("--log-file", default="/var/log/mail.log", help="path to mail.log (default: /var/log/mail.log)")
    ap.add_argument("--version", action="version", version="pfqtop " + VERSION)
    args = ap.parse_args()

    limits = {
        m: (getattr(args, "warn_" + m), getattr(args, "crit_" + m))
        for m in ("total", "deferred", "oldest")
        if getattr(args, "warn_" + m) is not None or getattr(args, "crit_" + m) is not None
    }
    if (args.json or limits) and not args.once:
        ap.error("--json and --warn-*/--crit-* require --once")

    locale.setlocale(locale.LC_ALL, "")
    utf8 = (not args.ascii) and "utf" in (locale.getpreferredencoding(False) or "").lower()
    col = Collector(max(0.5, args.interval))

    if args.once:
        sys.exit(print_once(col, args.json, limits))
    if not sys.stdout.isatty():
        sys.exit("pfqtop: needs an interactive terminal (use --once for plain output)")

    tailer = LogTailer(source=args.log_source, log_file=args.log_file)
    os.environ.setdefault("ESCDELAY", "25")
    col.start()
    tailer.start()
    try:
        curses.wrapper(lambda scr: UI(scr, col, tailer, args, utf8).loop())
    except KeyboardInterrupt:
        pass
    finally:
        col.stopped.set()
        col.wake.set()
        tailer.stop()


if __name__ == "__main__":
    main()
