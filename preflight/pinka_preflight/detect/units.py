"""Whether a daemon runs, so that a question to it starts nothing.

Docker, Incus and LXD are socket-activated: a client's question starts an
idle daemon.

Standard library only and source-compatible with Python 3.9.
"""

from __future__ import annotations

from pinka_preflight.runner import Runner

# A daemon that is still starting or reloads its settings answers soon.
RUNNING = ("active", "activating", "reloading")


def runs(runner: Runner, unit: str) -> bool:
    """Whether a unit's daemon runs, or is being started already.

    Args:
        runner: Command runner (``systemctl``).
        unit: The service.
    """
    return runner.run(["systemctl", "is-active", unit]).stdout.strip() in RUNNING
