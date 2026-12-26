"""Announces the OSCQuery service (_oscjson._tcp) so clients find it by themselves.

The system's responder is preferred (dns-sd, avahi). Without one, as on Windows without Bonjour, a small responder
answers from here (RFC 6762: probing is left out, the instance name carries the computer's name).
"""
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import time

GROUP, PORT = "224.0.0.251", 5353
SERVICE = "_oscjson._tcp.local"
A, PTR, TXT, SRV, ANY = 1, 12, 16, 33, 255
FLUSH = 0x8000  # this record replaces the ones known before
TTL = 120


def _labels(name):
    """A name as labels: the instance name is one label, whatever dots it holds."""
    out = b""
    for label in name:
        data = label.encode("utf-8")[:63]
        out += struct.pack("B", len(data)) + data
    return out + b"\0"


def read_name(data, i):
    labels, end, hops = [], None, 0
    while True:
        n = data[i]
        if n & 0xC0 == 0xC0:
            end = i + 2 if end is None else end
            i = struct.unpack_from(">H", data, i)[0] & 0x3FFF
            hops += 1
            if hops > 16:
                raise ValueError("looping name")
        elif n == 0:
            return tuple(labels), (i + 1 if end is None else end)
        else:
            labels.append(data[i + 1:i + 1 + n].decode("utf-8", "replace"))
            i += 1 + n


def local_addresses():
    """The IPv4 addresses of this machine on its networks."""
    found = []
    try:  # the address used to reach the group (nothing is sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((GROUP, PORT))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    return [a for a in dict.fromkeys(found) if not a.startswith("127.") and a != "0.0.0.0"]


class Responder(object):
    def __init__(self, name, port, addresses=None, group=(GROUP, PORT)):
        self.group = group
        self.port = port
        self.service = tuple(SERVICE.split("."))
        self.instance = (name,) + self.service
        label = re.sub(r"[^a-zA-Z0-9-]", "-", socket.gethostname().split(".")[0]).strip("-") or "live"
        self.host = (label[:63], "local")
        self.given = addresses
        self.addresses = []
        self.sock = None
        self._announcements = []
        self._look = 0.0

    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            s.bind(("", self.group[1]))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            s.setblocking(False)
        except OSError:
            s.close()
            raise
        self.sock = s
        self.poll()

    def _networks(self):
        """Follows the changes of network, and announces again after one."""
        now = self.given if self.given is not None else local_addresses()
        if now == self.addresses:
            return
        for a in now:
            if a not in self.addresses:
                try:
                    self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                         socket.inet_aton(self.group[0]) + socket.inet_aton(a))
                except OSError:  # already a member through this interface
                    pass
        self.addresses = list(now)
        t = time.monotonic()
        self._announcements = [t, t + 1.0, t + 3.0]

    def _record(self, owner, kind, data, ttl, flush=True):
        return _labels(owner) + struct.pack(">HHIH", kind, 1 | (FLUSH if flush else 0), ttl, len(data)) + data

    def records(self, ttl=TTL):
        srv = struct.pack(">HHH", 0, 0, self.port) + _labels(self.host)
        return ([self._record(self.service, PTR, _labels(self.instance), ttl, False),
                 self._record(self.instance, SRV, srv, ttl),
                 self._record(self.instance, TXT, b"\x09txtvers=1", ttl)] +
                [self._record(self.host, A, socket.inet_aton(a), ttl) for a in self.addresses])

    def _message(self, ttl=TTL, id_=0, question=b""):
        records = self.records(ttl)
        return struct.pack(">6H", id_, 0x8400, 1 if question else 0, len(records), 0, 0) + question + b"".join(records)

    def _multicast(self, message):
        for a in self.addresses:
            try:
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(a))
                self.sock.sendto(message, self.group)
            except OSError:
                pass

    def poll(self):
        now = time.monotonic()
        if now >= self._look:
            self._look = now + 5.0
            self._networks()
        if self._announcements and now >= self._announcements[0]:
            self._announcements.pop(0)
            self._multicast(self._message())
        answer = False
        for _ in range(64):
            if not select.select([self.sock], [], [], 0)[0]:
                break
            try:
                data, addr = self.sock.recvfrom(9000)
                question = self._asked(data)
            except OSError:
                break
            except (ValueError, IndexError, struct.error):
                continue
            if question is None:
                continue
            if addr[1] != self.group[1]:  # a simple resolver: it waits for a direct answer to its own question
                try:
                    self.sock.sendto(self._message(10, struct.unpack_from(">H", data)[0], question), addr)
                except OSError:
                    pass
            else:
                answer = True
        if answer:
            self._multicast(self._message())

    def _asked(self, data):
        """The question that is for us in a message, or None."""
        _id, flags, count = struct.unpack_from(">3H", data)
        if flags & 0x8000:
            return None
        ours = ((self.service, PTR), (self.instance, SRV), (self.instance, TXT), (self.host, A))
        i = 12
        for _ in range(count):
            start = i
            name, i = read_name(data, i)
            (kind, _class) = struct.unpack_from(">HH", data, i)
            i += 4
            name = tuple(p.lower() for p in name)
            for owner, t in ours:
                if name == tuple(p.lower() for p in owner) and kind in (t, ANY):
                    return _labels(owner) + struct.pack(">HH", kind, 1) if start == 12 else b""
        return None

    def stop(self):
        if self.sock is not None:
            self._multicast(self._message(0))  # goodbye
            self.sock.close()
            self.sock = None


class Advertiser(object):
    def __init__(self, name, port, log=None):
        self.name, self.port = name, port
        self.log = log or (lambda m: None)
        self.proc = None
        self.responder = None

    def start(self):
        options = {}
        if sys.platform == "darwin" or sys.platform.startswith("win"):
            exe = shutil.which("dns-sd")
            cmd = [exe, "-R", self.name, "_oscjson._tcp", ".", str(self.port)] if exe else None
            if sys.platform.startswith("win"):
                options["creationflags"] = 0x08000000  # no console window
        else:
            exe = shutil.which("avahi-publish-service")
            cmd = [exe, self.name, "_oscjson._tcp", str(self.port)] if exe else None
        if cmd:
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             stdin=subprocess.DEVNULL, **options)
                return True
            except OSError as e:
                self.log("system advertising failed: %r" % (e,))
        return self._start_responder()

    def _start_responder(self):
        try:
            responder = Responder(self.name, self.port)
            responder.start()
        except Exception as e:
            self.log("mDNS unavailable (%r): connect by address" % (e,))
            return False
        self.responder = responder
        return True

    def poll(self):
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
            self._start_responder()
        if self.responder is not None:
            self.responder.poll()

    def stop(self):
        if self.responder is not None:
            responder, self.responder = self.responder, None
            try:
                responder.stop()
            except Exception as e:
                self.log("mDNS cleanup failed: %r" % (e,))
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
