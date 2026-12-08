"""The refusal of every network call, as an audit hook a process installs on itself.

A connection or name lookup ends the process at once, so no library can catch it. Importing this
module installs nothing."""

import os
import socket

REFUSED = 97
NETWORK_EVENTS = frozenset(
    {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}
)


def refuse_the_network(event: str, args: tuple[object, ...]) -> None:
    if event not in NETWORK_EVENTS:
        return
    if event == "socket.connect" and getattr(args[0], "family", None) == socket.AF_UNIX:
        return
    where = tuple(a for a in args if not isinstance(a, socket.socket))
    os.write(2, f"offline: refused a network call: {event} {where!r}\n".encode())
    os._exit(REFUSED)
