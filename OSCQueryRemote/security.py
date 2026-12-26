"""Who may talk to the server: web pages (Guard), and everyone when there is a password (Access).

A native client sends no Origin and is always answered. A browser sends the Origin of the page for a WebSocket and
for a cross-origin request, and always sends in Host the name it was told to reach. Both are checked, on HTTP as on
the WebSocket: Origin stops the pages of other sites, Host stops a site whose name was made to lead to this machine
(DNS rebinding), for which the browser sees no cross-origin request at all.
"""
import base64
import hmac
import ipaddress
import secrets
import socket
import time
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


MAX_FAILURES = 10    # wrong passwords from one address before it has to wait
WAIT = 60.0          # seconds


class Access(object):
    """The optional password. This computer and the trusted addresses do not need it.

    HTTP Basic, whatever the user name, because browsers ask for it by themselves; then a cookie, because not all of
    them repeat the password when they open a WebSocket. OSC over UDP carries no password: see Server._read_udp.
    """

    def __init__(self, password="", trusted=()):
        self.password = password.encode("utf-8")
        self.trusted = set(trusted)
        self.token = secrets.token_urlsafe(32)
        self._ours = {}      # address -> is it one of this computer's
        self._failures = {}  # address -> [how many, when the last one was]

    def exempt(self, ip):
        return not self.password or ip in self.trusted or self._is_ours(ip)

    def _is_ours(self, ip):
        address = _address(ip)
        if address is None or address.is_loopback:
            return address is not None
        now = time.monotonic()
        known = self._ours.get(ip)
        if known is None or now - known[1] > 10.0:
            if len(self._ours) > 1000:
                self._ours.clear()
            try:  # only an address of this computer can be bound
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.bind((ip, 0))
                ours = True
            except OSError:
                ours = False
            known = self._ours[ip] = (ours, now)
        return known[0]

    def cookie(self, port):
        # the port in the name: cookies are shared by all the ports of a host
        return "oscquery_%d=%s" % (port, self.token)

    def check(self, ip, headers, port):
        """200: come in, 401: password needed, 429: too many wrong ones."""
        if self.exempt(ip):
            return 200
        for part in headers.get("cookie", "").split(";"):
            if hmac.compare_digest(part.strip().encode("utf-8"), self.cookie(port).encode("ascii")):
                return 200
        now = time.monotonic()
        failures = self._failures.get(ip)
        if failures and now - failures[1] > WAIT:
            failures = None
            del self._failures[ip]
        if failures and failures[0] >= MAX_FAILURES:
            return 429
        scheme, _, given = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return 401
        try:
            password = base64.b64decode(given.strip(), validate=True).partition(b":")[2]
        except ValueError:
            password = b""
        if hmac.compare_digest(password, self.password):
            self._failures.pop(ip, None)
            return 200
        if len(self._failures) > 1000:
            self._failures.clear()
        self._failures[ip] = [failures[0] + 1 if failures else 1, now]
        return 401
