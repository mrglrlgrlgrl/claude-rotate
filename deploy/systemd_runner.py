"""Single-process uvicorn runner with systemd readiness and loop liveness.

Uses only the standard library plus the application's existing uvicorn dependency.
No config or application is imported until main(), so this module is inspectable
without reading credentials. Access logging stays disabled: URLs may hold keys.
"""

import asyncio
import faulthandler
import os
from pathlib import Path
import socket
import sys

import uvicorn


class SystemdNotifier:
    def __init__(self):
        address = os.environ.get("NOTIFY_SOCKET")
        self.address = ("\0" + address[1:]) if address and address.startswith("@") else address

    def notify(self, message):
        if self.address is None:
            return
        # Each small datagram has its own socket. Never block the ASGI loop on a
        # full notification queue; failure exits and lets systemd restart us.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(message.encode("utf-8"), self.address)

    def watchdog_interval(self):
        if not self.address:
            return None
        usec = int(os.environ.get("WATCHDOG_USEC", "0"))
        watchpid = os.environ.get("WATCHDOG_PID")
        if usec <= 0 or (watchpid is not None and int(watchpid) != os.getpid()):
            return None
        return usec / 3_000_000  # Three opportunities per watchdog period.


# Well inside WatchdogSec=45s: a loop stalled this long writes every thread's stack to
# stderr (the journal) while the process still lives, so the kill that follows has a cause.
STALL_DUMP_S = 20.0


def stall_dump_timeout(watchdog_s: float):
    """Seconds of loop stall before each stack dump; CLAUDE_ROTATE_STALL_DUMP_S overrides,
    0 turns the dump off."""
    value = os.environ.get("CLAUDE_ROTATE_STALL_DUMP_S")
    if value is None:
        return STALL_DUMP_S
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if seconds == 0:
        return None
    if not 0 < seconds < 3600:
        print("warning: CLAUDE_ROTATE_STALL_DUMP_S must be seconds > 0, or 0 for off; using "
              f"{STALL_DUMP_S:g}", file=sys.stderr)
        return STALL_DUMP_S
    if seconds < 1:
        # Below uvicorn's 0.1 s tick a healthy loop would dump all the time.
        print("warning: CLAUDE_ROTATE_STALL_DUMP_S must be at least 1; using 1", file=sys.stderr)
        return 1.0
    if seconds >= watchdog_s:
        print(f"warning: CLAUDE_ROTATE_STALL_DUMP_S={seconds:g} is not below the {watchdog_s:g} s watchdog: "
              "the process is killed before a dump", file=sys.stderr)
    return seconds


class SystemdServer(uvicorn.Server):
    def __init__(self, config, notifier):
        super().__init__(config)
        self.notifier = notifier
        self.watchdog_interval = None
        self.next_watchdog = 0.0
        self.stall_dump = None
        self.next_stall_arm = 0.0

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            self.watchdog_interval = self.notifier.watchdog_interval()
            # Only where a stall gets the process killed: under the systemd watchdog.
            self.stall_dump = (stall_dump_timeout(self.watchdog_interval * 3)
                               if self.watchdog_interval is not None else None)
            self.notifier.notify("READY=1")

    async def on_tick(self, counter):
        # uvicorn calls this from its own main loop. A blocked ASGI loop stops
        # these notifications too; there is no thread or extra task to outlive it.
        should_exit = await super().on_tick(counter)
        if should_exit:
            return True
        now = asyncio.get_running_loop().time()
        if self.watchdog_interval is not None and now >= self.next_watchdog:
            self.notifier.notify("WATCHDOG=1")
            self.next_watchdog = now + self.watchdog_interval
        if self.stall_dump is not None and now >= self.next_stall_arm:
            # Each arming replaces the last (and starts a C thread that runs without the
            # GIL), so it happens once a second at most: the first dump comes once the loop
            # has stalled for the timeout less up to one second (a quarter of a short
            # timeout), then one each timeout, so two dumps show whether the stack moved.
            try:
                faulthandler.dump_traceback_later(self.stall_dump, repeat=True, file=sys.stderr)
            except (RuntimeError, ValueError, OSError) as error:  # no usable stderr
                self.stall_dump = None
                print(f"warning: stall dump off: {type(error).__name__}: {error}", file=sys.stderr)
            self.next_stall_arm = now + min(1.0, (self.stall_dump or 4) / 4)
        return False

    async def shutdown(self, sockets=None):
        self.notifier.notify("STOPPING=1")
        self.watchdog_interval = None
        # The drain that follows may wait on clients for up to 30 s: not a stall.
        if self.stall_dump is not None:
            faulthandler.cancel_dump_traceback_later()
            self.stall_dump = None
        await super().shutdown(sockets=sockets)


async def run():
    # An absolute script path puts deploy/, not the application root, on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from rotator import BIND, PORT, app

    config = uvicorn.Config(
        app,
        host=BIND,
        port=PORT,
        loop="asyncio",
        http="h11",
        workers=1,
        limit_concurrency=32,
        access_log=False,
        log_level="warning",
        timeout_graceful_shutdown=30,
    )
    server = SystemdServer(config, SystemdNotifier())
    await server.serve()


if __name__ == "__main__":
    asyncio.run(run())
