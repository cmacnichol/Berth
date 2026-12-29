"""Takes an address to listen on."""

import socket
import sys

from berth.host_config import Address


def take(address: Address) -> socket.socket:
    """Nobody else can listen there from now on. Raises OSError."""
    family = socket.AF_INET6 if ":" in address.host else socket.AF_INET
    taken = socket.socket(family, socket.SOCK_STREAM)
    try:
        # On Windows the other option would let two programs use the port.
        windows = sys.platform == "win32"
        option = socket.SO_EXCLUSIVEADDRUSE if windows else socket.SO_REUSEADDR
        taken.setsockopt(socket.SOL_SOCKET, option, 1)
        if family == socket.AF_INET6:
            taken.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        taken.bind((address.host, address.port))
    except OSError:
        taken.close()
        raise
    return taken
