"""agent_killswitch — a kill switch for AI agents.

    from agent_killswitch import KillSwitch, KillSwitchStopped

    ks = KillSwitch()
    try:
        while True:
            ks.check()            # raises when a fresh stop signal exists
            do_one_step()
    except KillSwitchStopped:
        print("stopped by kill switch")

Run the control daemon with:  python -m agent_killswitch
"""

from .core import (
    KillSwitch,
    KillSwitchStopped,
    check,
    guard,
    isoformat,
    parse_timestamp,
    status,
)

__version__ = "1.0.0"

__all__ = [
    "KillSwitch",
    "KillSwitchStopped",
    "check",
    "guard",
    "status",
    "parse_timestamp",
    "isoformat",
    "__version__",
]
