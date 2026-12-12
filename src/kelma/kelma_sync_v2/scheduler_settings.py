"""Make Anki's own scheduler use the account's FSRS profile.

The account chooses FSRS-6 (the default) or FSRS-7. Anki's scheduler is
FSRS-6, so it always gets the FSRS-6 settings below. When the account uses
FSRS-7, the add-on also remembers the FSRS-7 settings and re-dates every card
answered in the Kelma profile with ``kelma.fsrs7`` (see ``kelma.fsrs7_redate``);
server dates replace those at the next sync, as for FSRS-6.


KelmaSync schedules every card with FSRS-6 from its review history, and Kelma
Review shows those dates. Reviews done in Anki get the server's schedule at the
next sync; until then Anki computes the next interval itself. Giving Anki the
same FSRS parameters, desired retention, learning steps and maximum interval
keeps its answer buttons and due dates in line with Kelma Review meanwhile.
Applied to every deck preset of the (KelmaSync-only) profile, and again only
when the account profile changes.
"""
from __future__ import annotations

import json
from typing import Any

CONFIG_KEY = "kelmaSchedulerProfile"
ALGORITHM_KEY = "kelmaSchedulerAlgorithm"  # algorithm the add-on schedules with: fsrs-6 or fsrs-7
ACCOUNT_ALGORITHM_KEY = "kelmaAccountAlgorithm"  # the account's real algorithm (e.g. rwkv)
FSRS7_KEY = "kelmaFsrs7"
_FSRS6_PARAMETER_COUNT = 21
_FSRS7_PARAMETER_COUNT = 34


def active_algorithm(col) -> str:
    """The algorithm the add-on schedules with in this collection."""
    value = col.get_config(ALGORITHM_KEY, "fsrs-6")
    return value if value in ("fsrs-6", "fsrs-7") else "fsrs-6"


def account_algorithm(col) -> str:
    """The account's algorithm as KelmaSync reported it (for display)."""
    return str(col.get_config(ACCOUNT_ALGORITHM_KEY, "") or active_algorithm(col))


_LABELS = {"fsrs-6": "FSRS-6", "fsrs-7": "FSRS-7", "rwkv": "RWKV"}


def algorithm_label(col) -> str:
    """'Scheduler: FSRS-7' for the add-on UI; names the interim FSRS for RWKV accounts."""
    account = account_algorithm(col)
    active = active_algorithm(col)
    label = _LABELS.get(account, account.upper())
    if account != active:
        return f"Scheduler: {label} (in Anki until sync: {_LABELS[active]})"
    return f"Scheduler: {label}"


def fsrs7_settings(col) -> dict[str, Any] | None:
    """FSRS-7 settings when the account uses FSRS-7, else None."""
    if active_algorithm(col) != "fsrs-7":
        return None
    value = col.get_config(FSRS7_KEY, None)
    if not isinstance(value, dict) or len(value.get("parameters") or []) != _FSRS7_PARAMETER_COUNT:
        return None
    return value


def _remember_algorithm(col, profile: dict[str, Any]) -> None:
    algorithm = profile.get("algorithm") or "fsrs-6"
    fsrs7 = profile.get("fsrs7") or {}
    parameters = fsrs7.get("parameters") if isinstance(fsrs7, dict) else None
    if algorithm == "fsrs-7" and isinstance(parameters, list) and len(parameters) == _FSRS7_PARAMETER_COUNT:
        col.set_config(FSRS7_KEY, {
            "parameters": [float(value) for value in parameters],
            "desired_retention": float(profile.get("desired_retention", 0.9) or 0.9),
            "learning_steps_seconds": [int(value) for value in profile.get("learning_steps_seconds") or []],
            "relearning_steps_seconds": [int(value) for value in profile.get("relearning_steps_seconds") or []],
            "maximum_interval": int(profile.get("maximum_interval", 36500) or 36500),
            # When the account switched to FSRS-7 (policy v2); none from older servers.
            "switched_at_ms": int(profile.get("fsrs7_switched_at_ms") or 0) or None,
            # When the account turned "Spread out due dates" on (policy v4); none when off.
            "fuzz_since_ms": int(profile.get("fuzzing_since_ms") or 0) or None if profile.get("enable_fuzzing") else None,
        })
        col.set_config(ALGORITHM_KEY, "fsrs-7")
    else:
        col.set_config(ALGORITHM_KEY, "fsrs-6")
    col.set_config(ACCOUNT_ALGORITHM_KEY, str(profile.get("account_algorithm") or algorithm))


def apply_profile(col, response: dict[str, Any]) -> bool:
    """Apply the account FSRS profile to Anki; True when something changed."""
    profile = (response or {}).get("profile") or {}
    parameters = profile.get("parameters")
    if not isinstance(parameters, list) or len(parameters) != _FSRS6_PARAMETER_COUNT:
        return False
    key = str(profile.get("config_hash") or json.dumps(profile, sort_keys=True))
    if col.get_config(CONFIG_KEY, "") == key and col.get_config("fsrs", False):
        return False
    _remember_algorithm(col, profile)
    learning = [float(seconds) / 60 for seconds in profile.get("learning_steps_seconds") or [60, 600]]
    relearning = [float(seconds) / 60 for seconds in profile.get("relearning_steps_seconds") or [600]]
    for conf in col.decks.all_config():
        conf["fsrsParams6"] = [float(value) for value in parameters]
        conf["desiredRetention"] = float(profile.get("desired_retention", 0.9) or 0.9)
        conf["new"]["delays"] = learning or [1.0, 10.0]
        conf["lapse"]["delays"] = relearning or [10.0]
        conf["rev"]["maxIvl"] = int(profile.get("maximum_interval", 36500) or 36500)
        col.decks.update_config(conf)
    col.set_config("fsrs", True)
    col.set_config(CONFIG_KEY, key)
    return True
