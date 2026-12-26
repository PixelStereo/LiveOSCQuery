"""Who may talk to the server from a web browser.

A native client sends no Origin and is always answered. A browser sends the Origin of the page for a WebSocket and
for a cross-origin request, and always sends in Host the name it was told to reach. Both are checked, on HTTP as on
the WebSocket: Origin stops the pages of other sites, Host stops a site whose name was made to lead to this machine
(DNS rebinding), for which the browser sees no cross-origin request at all.
"""
import ipaddress
import socket
from urllib.parse import urlsplit


def _host(authority):
    """The host of "host[:port]" in lower case, or None when it is malformed."""
    try:
        parts = urlsplit("//" + authority.strip())
        parts.port  # raises on a bad port
        if parts.path or parts.query or parts.fragment or parts.username is not None:
            return None
        return (parts.hostname or "").rstrip(".") or None
    except ValueError:
        return None


def _address(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _machine_names():
    name = socket.gethostname().lower().rstrip(".")
    short = name.split(".")[0]
    return set(n for n in (name, short, short + ".local") if n and n != ".local")


class Guard(object):
    def __init__(self, allowed_origins=()):
        self.origins = set(o.strip().lower().rstrip("/") for o in allowed_origins)
        self.hosts = set(h for h in (_host(o.split("://", 1)[-1]) for o in self.origins) if h)
        self.names = _machine_names() | {"localhost"}

    def host_ok(self, value):
        """An IP address cannot be rebound; a name must be one of ours."""
        if value is None:
            return True
        host = _host(value)
        return host is not None and (_address(host) is not None or host in self.names or host in self.hosts)

    def origin_ok(self, value, served):
        """served: the address of this machine the client reached."""
        if value is None:
            return True
        origin = value.strip().lower()
        if origin in self.origins:
            return True
        scheme, sep, authority = origin.partition("://")
        host = _host(authority) if sep and scheme in ("http", "https") else None
        if host is None:
            return False
        ip = _address(host)
        if ip is not None:
            return ip.is_loopback or ip == _address(served)
        return host in self.names

    def ok(self, headers, served):
        return self.host_ok(headers.get("host")) and self.origin_ok(headers.get("origin"), served)
