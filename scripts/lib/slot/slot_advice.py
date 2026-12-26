"""The one advice under ``vnx slot report`` (ADR-062, A2): is a real queue worth building. Its limits are settings."""
from __future__ import annotations

import config_registry

TURN_REASONS = ("other_project", "load", "operating_turn")  # only these are waiting for a turn


def _limit(name):
    """The setting as a whole number from 1. Without one there is no advice, and that is an error with exit 1."""
    try:
        value = int(config_registry.get(name))
    except (TypeError, ValueError):
        value = 0
    if value < 1:
        raise OSError("setting %s is not a whole number from 1" % name)
    return value


def _waits(heavy):
    """Per project the runs, how many waited for a turn, and the 75th percentile and the longest wait in minutes.

    Every run with a known wait counts. A wait for another reason than a turn counts as zero. The percentile is
    the nearest rank, so it is above a limit as soon as more than a quarter of the runs waited longer than that."""
    found = {}
    for project in sorted({r["project"] for r in heavy}):
        waits = sorted(r["waited_s"] if r["wait_reason"] in TURN_REASONS else 0
                       for r in heavy if r["project"] == project and r["waited_s"] is not None)
        p75, longest = (round(waits[i] / 60, 2) for i in (-(-3 * len(waits) // 4) - 1, -1)) if waits else (None, None)
        found[project] = {"runs": len(waits), "waited": sum(1 for w in waits if w), "p75_minutes": p75,
                          "longest_minutes": longest}
    return found


def advice(runs, turns, days, red, not_judged):
    """The three rules, each True, False or None (not measured), and the verdict."""
    real = [r for r in runs if r["profile"] != "trial"]
    weekly = round(turns * 7 / days, 2) if turns and days else None
    waits = _waits([r for r in real if r["source"] == "heavy"])
    known = [w["p75_minutes"] for w in waits.values() if w["runs"]]
    p75, gap = max(known, default=None), len(known) < max(len(waits), 1)
    over = p75 is not None and p75 > _limit("VNX_SLOT_REPORT_WAIT_MINUTES")
    gates = [r for r in real if r["profile"] == "gate"]
    enough = red >= _limit("VNX_SLOT_REPORT_RED_THEN_GREEN")
    rules = {
        "turns_per_week": (weekly, None if weekly is None else weekly >= _limit("VNX_SLOT_REPORT_TURNS_PER_WEEK")),
        "p75_wait_minutes": (p75, True if over else None if gap else False),
        "red_then_green": (red, True if enough else None if not_judged or not gates else False)}
    missing = ["%s %d of %d" % (what, have, need) for what, have, need in (
        ("days", days, _limit("VNX_SLOT_REPORT_MIN_DAYS")), ("gates", len(gates), _limit("VNX_SLOT_REPORT_MIN_GATES")),
        ("projects with gates", len({r["project"] for r in gates}), 2)) if have < need]
    answers = [answer for _, answer in rules.values()]
    if not missing and True in answers:
        verdict = "go on to part B"
    elif not missing and None not in answers:
        verdict = "stop at part A"
    else:
        missing += ["rule %s not measured" % name for name, (_, answer) in rules.items() if answer is None]
        verdict = "not enough data: " + ", ".join(missing)
    return {"rules": {name: {"value": v, "holds": h} for name, (v, h) in rules.items()}, "waits": waits,
            "verdict": verdict}
