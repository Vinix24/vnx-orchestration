#!/usr/bin/env -S-u\_SDKROOT\_-u\_DEVELOPER_DIR\_/usr/bin/python3\_-IS\_-XCPATH=${CPATH}\_-XLIBRARY_PATH=${LIBRARY_PATH}\_-XMANPATH=${MANPATH}\_-XSDKROOT=${SDKROOT}\_-XDEVELOPER_DIR=${DEVELOPER_DIR}\_-XLC_CTYPE=${LC_CTYPE}
"""vnx-heavy-run: run one heavy command unchanged and write down what it cost (ADR-062).

It takes no slot, holds nothing back and knows no policy. A fault in the recording is a notice
on stderr, never another outcome of the command. What the numbers miss: ``cpu_s`` covers the
command and the descendants that were waited for. ``mem_peak_mb`` is sampled every 5 seconds: it
misses a short peak, counts shared pages per process and is null when no sample was made.
Neither sees a detached child or work inside a Docker VM.

The first line: on macOS /usr/bin/python3 is a launcher that changes the six variables named
there, and Python may set LC_CTYPE. ``env`` hands over the caller's values so the command
gets them back (an empty one comes back as unset). Nothing else reads the environment, and
starting this file as ``python3 <file>`` skips that repair.
"""
import errno
import json
import os
import re
import signal
import stat
import sys
import threading
import time

FIELDS = {
    "start": ("v", "event", "run_id", "at", "project", "profile", "account", "workers", "head", "ready_since",
              "waited_s", "wait_reason", "load1_start"),
    "end": ("v", "event", "run_id", "at", "project", "profile", "account", "workers", "head", "ready_since",
            "waited_s", "wait_reason", "load1_start", "duration_s", "outcome", "exit_code", "signal", "cpu_s",
            "mem_peak_mb", "load1_max", "load1_end", "measure_ok")}
PROFILES = ("gate", "migration", "test-round", "builder", "trial")
ACCOUNTS = ("own", "salesminds")
WAIT_REASONS = ("other_project", "load", "operating_turn", "own_project", "ci", "window", "operator", "unknown")
OPTIONS = ("--project", "--workers", "--account", "--head", "--ready-since", "--wait-reason", "--log-dir")
RESTORED = ("CPATH", "LIBRARY_PATH", "MANPATH", "SDKROOT", "DEVELOPER_DIR", "LC_CTYPE")
LOG_DIR, MAX_LINE = "/Users/Shared/vnx-slots", 4096
PS = "/bin/ps"
FIRST_SAMPLE_S, SAMPLE_EVERY_S, SAMPLE_TIMEOUT_S = 0.25, 5.0, 4.0
PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Fits the project pattern, but looks like a key: a known prefix, a long run, or a UUID.
KEY_LIKE = re.compile(r"(?:sk|pk|rk|xox[a-z])-|[a-z0-9]{20}|[0-9a-f]{8}-[0-9a-f]{4}-")
USAGE = ("usage: vnx-heavy-run <profile> --project <id> [--workers N] [--account own|salesminds] [--head <sha>] "
         "[--ready-since <epoch>] [--wait-reason <reason>] [--log-dir <dir>] -- <command...> | --check [--log-dir <dir>]")


def notice(text):
    try:
        os.write(2, ("vnx-heavy-run: %s\n" % text).encode("ascii", "replace"))
    except OSError:  # vnx-silent-except: stderr itself is gone, and the command's outcome must stand
        pass


def parse(argv):
    """(options, command); ValueError is a usage error. An option without a value is only a missing value."""
    split = argv.index("--") if "--" in argv else len(argv)
    words, command, opts = argv[:split], argv[split + 1:], {}
    if words and not words[0].startswith("--"):
        opts["profile"] = words.pop(0)
    while words:
        name, given, value = words.pop(0).partition("=")
        if name == "--check" and not given:
            opts["check"] = True
            continue
        if name not in OPTIONS:
            raise ValueError("unknown option or stray word before --")
        if not given:
            value = words.pop(0) if words and not words[0].startswith("--") else ""
        opts[name[2:]] = value
    if not command and "check" not in opts:
        raise ValueError("no command after --")
    return opts, command


def metadata(opts, now):
    """(values, names of the wrong ones). A refused value is never echoed: it may be a secret."""
    out, wrong = {}, []

    def take(name, valid, fallback, required=False):
        value = opts.get(name)
        if value is not None and valid(value) or value is None and not required:
            return value
        wrong.append(name)
        return fallback

    out["project"] = take("project", lambda v: PROJECT.fullmatch(v) and not KEY_LIKE.search(v), "unknown", True)
    out["profile"] = take("profile", PROFILES.__contains__, "unknown", True)
    out["account"] = take("account", ACCOUNTS.__contains__, "unknown")
    out["wait_reason"] = take("wait-reason", WAIT_REASONS.__contains__, "unknown")
    workers = take("workers", re.compile(r"[1-9][0-9]{0,3}").fullmatch, None)
    out["workers"] = workers and int(workers)
    head = take("head", re.compile(r"[0-9a-fA-F]{7,40}|[0-9a-fA-F]{64}").fullmatch, None)
    out["head"] = head and head[:12].lower()
    ready = take("ready-since", re.compile(r"[1-9][0-9]{9}(\.[0-9]{1,9})?").fullmatch, None)
    out["ready_since"] = ready and float(ready)
    if ready and float(ready) > now:
        wrong.append("ready-since")
    elif ready:
        out["waited_s"] = round(now - float(ready), 3)
    return out, wrong


def load1():
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None  # not measured: null in the log


def highest(*values):
    return max((v for v in values if v is not None), default=None)


def append(log_dir, month, values):
    """One record in one write. The newline in front ends a torn line of another writer."""
    record = {name: values.get(name) for name in FIELDS[values["event"]]}
    line = ("\n" + json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode("ascii")
    if len(line) > MAX_LINE:
        raise ValueError("record too long")
    mask = os.umask(0)  # a new file is group writable from its first moment
    try:
        fd = os.open(os.path.join(log_dir, "runs-%s.ndjson" % month),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o660)
    finally:
        os.umask(mask)
    try:
        info, gid = os.fstat(fd), os.stat(log_dir).st_gid
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if info.st_uid == os.geteuid() and info.st_gid != gid:
            os.fchown(fd, -1, gid)
        if os.write(fd, line) != len(line):  # no second write: it could land in another record
            raise OSError(errno.ENOSPC, "short write")
    finally:
        os.close(fd)


class Log:
    """Writes the two lines; any failure gives one notice per run."""

    def __init__(self, log_dir, values):
        self.log_dir, self.values, self.failed = log_dir, values, False
        self.month = time.strftime("%Y-%m", time.gmtime())

    def write(self, event, **more):
        try:
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            append(self.log_dir, self.month, dict(self.values, v=1, event=event, at=at, **more))
        except Exception as exc:
            if not self.failed:
                notice("run not recorded: %s" % errno.errorcode.get(getattr(exc, "errno", None), type(exc).__name__))
            self.failed = True


class Sampler(threading.Thread):
    """Samples beside the command; the main thread never waits for it."""

    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid, self.ps, self.peak_kb, self.load = pid, None, None, None
        self.ok, self.busy, self.done = True, False, threading.Event()

    def run(self):
        pause = FIRST_SAMPLE_S
        while not self.done.wait(pause):
            self.busy, pause = True, SAMPLE_EVERY_S
            try:
                self.load = highest(self.load, load1())
                self.peak_kb = highest(self.peak_kb, self.tree_kb())
            except Exception:
                self.ok = False
            self.busy = False

    def tree_kb(self):
        import subprocess  # here, so a short run does not pay for the import
        self.ps = subprocess.Popen([PS, "-axo", "pid=,ppid=,rss="], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            text = self.ps.communicate(timeout=SAMPLE_TIMEOUT_S)[0]
        except subprocess.TimeoutExpired:
            self.kill_ps()
            raise
        rows = [tuple(map(int, line.split())) for line in text.splitlines()]
        if self.ps.returncode != 0 or not rows:
            raise ValueError("ps gave no usable answer")
        tree, size = {self.pid}, 0
        while len(tree) > size:
            size = len(tree)
            tree |= {pid for pid, ppid, _ in rows if ppid in tree}
        return sum(kb for pid, _, kb in rows if pid in tree) or None  # None: the command ended first

    def kill_ps(self):
        try:
            self.ps.kill()
        except OSError:  # vnx-silent-except: ps runs setuid root and may refuse; it ends by itself
            pass

    def stop(self):
        """True when no sample failed. One still running now counts as failed: it may hang."""
        ok = self.ok and not self.busy
        self.done.set()
        if not ok and self.ps is not None:
            self.kill_ps()
        return ok


def command_env():
    """The caller's environment: undo what the macOS launcher and Python changed (docstring)."""
    env = dict(os.environ)
    for name in RESTORED:
        if name in sys._xoptions:
            env[name] = sys._xoptions[name]
    return {name: value for name, value in env.items() if value or name not in RESTORED}


def supervise(pid, relayed):
    """Relay signals until the command is reaped. The signals stay blocked and are taken one by
    one, so none can go to a pid that was already reaped."""
    while True:
        got = signal.sigwait(relayed | {signal.SIGCHLD})
        if got != signal.SIGCHLD:
            try:
                os.kill(pid, got)
            except OSError as exc:
                notice("signal not passed on: %s" % errno.errorcode.get(exc.errno))
        reaped, status, usage = os.wait4(pid, os.WNOHANG)
        if reaped:
            return status, usage


def die_by(number):
    """End as the command did, so the caller sees the same signal."""
    try:
        if number != signal.SIGKILL:
            signal.signal(number, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {number})
        os.kill(os.getpid(), number)
        time.sleep(0.2)
    except (OSError, ValueError):
        notice("could not end by the same signal")
    return 128 + number


def run(opts, command):
    now, began = time.time(), time.monotonic()
    values, wrong = metadata(opts, now)
    if wrong:
        notice("wrong or missing, recorded as unknown or null: %s" % ", ".join(wrong))
    values.update(run_id=os.urandom(8).hex(), load1_start=load1())
    log = Log(opts.get("log-dir") or LOG_DIR, values)
    # A signal the caller ignores (nohup) stays ignored, here and in the command.
    relayed = {s for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP) if signal.getsignal(s) != signal.SIG_IGN}
    signal.signal(signal.SIGCHLD, lambda *_: None)  # macOS drops a blocked SIGCHLD without a handler
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, relayed | {signal.SIGCHLD})
    try:
        pid = os.posix_spawnp(command[0], command, command_env(), setsigmask=mask,
                              setsigdef=[signal.SIGPIPE, signal.SIGXFSZ])  # Python ignores these two
    except OSError as exc:
        code = 127 if isinstance(exc, FileNotFoundError) else 126
        notice("command not started: %s" % errno.errorcode.get(exc.errno))
        log.write("start")
        log.write("end", outcome="not_started", exit_code=code, load1_max=values["load1_start"],
                  load1_end=load1(), measure_ok=False)
        return code
    # Recording starts after the command did, so a slow log cannot hold it back.
    sampler = Sampler(pid)
    try:
        sampler.start()
    except RuntimeError:  # no thread to be had: visible as measure_ok false
        sampler.ok = False
    log.write("start")
    status, usage = supervise(pid, relayed)
    duration, measured, end_load = time.monotonic() - began, sampler.stop(), load1()
    number = os.WTERMSIG(status) if os.WIFSIGNALED(status) else None
    code = os.WEXITSTATUS(status) if number is None else None
    if not measured:
        notice("a memory sample failed or did not finish")
    log.write("end", duration_s=round(duration, 3), exit_code=code, signal=number,
              outcome="signal" if number is not None else "ok" if code == 0 else "failed",
              cpu_s=round(usage.ru_utime + usage.ru_stime, 3),
              mem_peak_mb=None if sampler.peak_kb is None else round(sampler.peak_kb / 1024, 1),
              load1_max=highest(values["load1_start"], sampler.load, end_load), load1_end=end_load,
              measure_ok=measured)
    return code if number is None else die_by(number)


def check(opts):
    """Getting here proves the interpreter runs. An unusable log dir is a notice: the work would run."""
    log_dir = opts.get("log-dir") or LOG_DIR
    if not (os.path.isdir(log_dir) and os.access(log_dir, os.W_OK | os.X_OK)):
        notice("log directory missing or not writable: runs are not recorded")
    return 0


def main(argv):
    try:
        opts, command = parse(argv)
    except ValueError as exc:
        notice("%s; %s" % (exc, USAGE))
        return 64
    return check(opts) if "check" in opts else run(opts, command)


if __name__ == "__main__":
    os._exit(main(sys.argv[1:]))  # no interpreter shutdown: it could wait for a hanging sample
