#!/usr/bin/env python3
"""List the reports one poll of the receipt processor has to look at (OI-3550).

Usage:
    python3 rp_scan_reports.py <cutoff_seconds> <report_dir> [<report_dir> ...]

Prints NUL-closed records: F<path> per recent report, D<...> per unreadable
directory, E<...> per entry that cannot be read, and last C<count> of too-old
reports. The caller treats a missing C record as a failed scan.
"""
import os, stat, sys

cutoff = int(sys.argv[1])
skipped = 0
for directory in sys.argv[2:]:
    try:
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue  # An absent directory contributes no files, like the old glob.
        with entries:
            by_name = {e.name: e for e in entries}
            entries = [by_name[name] for name in sorted(by_name)]
    except OSError as exc:
        print(f"D{type(exc).__name__}:{os.fsencode(directory).hex()} {directory!r}: {type(exc).__name__}", end="\0", flush=True)
        continue
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".md"):
            continue
        try:
            info = entry.stat()
        except OSError as exc:
            print(f"E{type(exc).__name__}:{os.fsencode(entry.path).hex()} {entry.path!r}: {type(exc).__name__}", end="\0", flush=True)
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime_ns < cutoff * 1_000_000_000:
            skipped += 1
        else:
            sys.stdout.buffer.write(b"F" + os.fsencode(entry.path) + b"\0")
sys.stdout.buffer.write(b"C" + str(skipped).encode("ascii") + b"\0")
