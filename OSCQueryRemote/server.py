"""OSCQuery server: HTTP (JSON), WebSocket (LISTEN/IGNORE) and UDP OSC, all polled from one thread.

Live's API may only be touched from its main thread, so there is no thread here: poll() is called from the control
surface's tick, with sockets in non-blocking mode. What may be long (a large tree to send, thousands of values to
follow) is cut into slices, so that Live is never held for more than a part of a tick.
"""
import base64
import hashlib
import json
import select
import socket
import struct
import time
import zlib
from collections import deque
from urllib.parse import unquote

from . import osc
from .security import Access, Guard
from .tree import attribute, json_pieces, merge
from .watch import Ring, Watch

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
EXTENSIONS = {"ACCESS": True, "VALUE": True, "RANGE": True, "DESCRIPTION": True, "UNIT": True, "LISTEN": True,
              "PATH_ADDED": True, "PATH_REMOVED": True, "PATH_CHANGED": True}

BUDGET = (0.004, 0.030)    # seconds of work per tick, at least and at most
BUDGET_SHARE = 0.3         # of the time between two ticks
POLL_EVERY = 0.05          # seconds between two readings of a value Live has no listener for
VERIFY_EVERY = 3.0         # the same, for a value Live has a listener for
MAX_CONNECTIONS = 64
MAX_MESSAGE = 8 << 20      # bytes of an incoming WebSocket message
MAX_BACKLOG = 16 << 20     # bytes waiting for a WebSocket client that does not read
MAX_SUBSCRIBERS = 32       # over UDP
LEASE = 60.0               # seconds a UDP subscription lasts
MAX_DATAGRAM = 9216        # what macOS sends at most by default


class _Client(object):
    """Whoever listens to values: a WebSocket connection or a UDP subscriber."""

    def __init__(self):
        self.listen = set()   # paths asked for
        self.last = {}        # path -> last value sent
        self.jobs = deque()   # LISTEN commands being carried out


class _Conn(_Client):
    def __init__(self, sock, addr):
        _Client.__init__(self)
        self.sock, self.addr = sock, addr
        self.rbuf = bytearray()
        self.wbuf = bytearray()
        self.message = None   # [opcode, bytearray] of a fragmented message
        self.answer = None    # a JSON answer being written
        self.ws = False
        self.close_after = False

    def send_value(self, path, packet):
        self.wbuf += _frame(0x2, packet)


class _Subscriber(_Client):
    def __init__(self, sock, addr):
        _Client.__init__(self)
        self.sock, self.addr = sock, addr
        self.expires = {}     # path -> time

    def send_value(self, path, packet):
        if len(packet) <= MAX_DATAGRAM:
            try:
                self.sock.sendto(packet, self.addr)
            except OSError:
                pass


class _Answer(object):
    """A JSON answer built from a generator of pieces."""

    def __init__(self, pieces, gzip, head_only):
        self.pieces, self.head_only = pieces, head_only
        self.zip = zlib.compressobj(1, zlib.DEFLATED, 31) if gzip else None
        self.body = bytearray()

    def advance(self, deadline):
        """Returns True when the body is complete."""
        while True:
            chunk = []
            for piece in self.pieces:
                chunk.append(piece)
                if len(chunk) == 32:
                    break
            data = "".join(chunk).encode("utf-8")
            self.body += self.zip.compress(data) if self.zip else data
            if len(chunk) < 32:
                if self.zip:
                    self.body += self.zip.flush()
                return True
            if time.monotonic() >= deadline:
                return False


def _bind(kind, host, port):
    s = socket.socket(socket.AF_INET, kind)
    if kind == socket.SOCK_STREAM:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    else:
        try:  # room for a whole preset sent at once
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        except OSError:
            pass
    try:
        s.bind((host, port))
    except OSError:
        s.bind((host, 0))  # busy: let the system choose, HOST_INFO tells the clients
    s.setblocking(False)
    return s


def _frame(opcode, payload):
    n = len(payload)
    if n < 126:
        head = struct.pack(">BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack(">BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | opcode, 127, n)
    return head + bytes(payload)


def _unmask(data, key):
    n = len(data)
    pad = (bytes(key) * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")


def _under(path, root):
    return root == "/" or path == root or path.startswith(root + "/")


def _leaves(node):
    return (n for n in node.walk() if n.readable)


class Server(object):
    def __init__(self, tree, name, osc_port=9100, http_port=9101, log=None, local=False, allowed_origins=(),
                 echo=True, page=None, password="", trusted=()):
        self.tree = tree
        self.name = name
        self.log = log or (lambda m: None)
        self.echo = echo
        self.page = page  # the HTML served to a browser at /?UI
        self.guard = Guard(allowed_origins)
        self.access = Access(password, trusted)
        host = "127.0.0.1" if local else "0.0.0.0"
        self.udp = _bind(socket.SOCK_DGRAM, host, osc_port)
        self.http = _bind(socket.SOCK_STREAM, host, http_port)
        self.http.listen(16)
        self.osc_port = self.udp.getsockname()[1]
        self.http_port = self.http.getsockname()[1]
        self.conns = []
        self.subscribers = {}  # (ip, port) -> _Subscriber
        self.watches = {}      # path -> Watch
        self._dirty = set()
        self._polled, self._verified = Ring(POLL_EVERY), Ring(VERIFY_EVERY)
        self._last_poll = time.monotonic()
        self._refused = {}     # what was refused -> when it was last logged

    # -- tree ------------------------------------------------------------------------------------------------
    def set_tree(self, tree):
        """Swaps the tree and tells the WebSocket clients which paths came and went."""
        old, self.tree = self.tree, tree
        self._announce(*merge(old.root, tree.root))

    def set_branch(self, node):
        """Replaces one top level branch."""
        root = self.tree.root
        old = root.child(node.name)
        root.add(node)
        self._announce(*(merge(old, node, "/" + node.name) if old else ([], [node.path()], [])))

    def _announce(self, removed, added, changed):
        for kind, paths in (("PATH_REMOVED", removed), ("PATH_ADDED", added), ("PATH_CHANGED", changed)):
            for p in sorted(paths):
                self._broadcast_text({"COMMAND": kind, "DATA": p})
        for w in list(self.watches.values()):
            self._refresh(w)
        roots = set(added) | set(changed)
        for c in self._clients():
            c.listen = set(p for p in c.listen if self.tree.find(p) is not None)
            # what appeared under a path a client listens to is listened to as well, its value sent
            for root in c.listen:
                if any(_under(p, root) for p in roots):
                    c.jobs.append(self._listening(c, root, True))

    def _refresh(self, watch):
        """Points a watch at the node its path leads to now."""
        node = self.tree.find(watch.path)
        if node is None or not node.readable:
            for c in watch.clients:
                c.last.pop(watch.path, None)
                c.listen.discard(watch.path)
            watch.unbind()
            self._dirty.discard(watch)
            self.watches.pop(watch.path, None)
            return False
        if node is not watch.node:
            watch.node = node
            watch.bind()
            self._dirty.add(watch)
        return True

    def recheck_on_demand(self):
        """The object model has no structure notification of its own: looks again at the followed paths in it."""
        for w in [w for w in self.watches.values() if w.path.startswith("/lom/")]:
            if not self._refresh(w):
                self._broadcast_text({"COMMAND": "PATH_REMOVED", "DATA": w.path})

    def host_info(self):
        return {"NAME": self.name, "OSC_PORT": self.osc_port, "OSC_TRANSPORT": "UDP",
                "WS_PORT": self.http_port, "EXTENSIONS": EXTENSIONS}

    # -- main loop -------------------------------------------------------------------------------------------
    def poll(self):
        start = time.monotonic()
        budget = max(BUDGET[0], min(BUDGET[1], (start - self._last_poll) * BUDGET_SHARE))
        self._last_poll = start
        socks = [self.udp, self.http] + [c.sock for c in self.conns if not c.close_after]
        try:
            readable = select.select(socks, [], [], 0)[0]
        except (OSError, ValueError):
            readable = []
        by_sock = dict((c.sock, c) for c in self.conns)
        for s in readable:
            if s is self.udp:
                self._read_udp(start + budget)
            elif s is self.http:
                self._accept()
            elif s in by_sock:
                self._read_conn(by_sock[s])
        self._follow(time.monotonic() + budget / 2)
        self._advance(time.monotonic() + budget)
        self._flush()

    def _advance(self, deadline):
        """The long work, one slice for each of those who wait."""
        waiting = [c for c in self._clients() if c.jobs or getattr(c, "answer", None)]
        for i, c in enumerate(waiting):
            now = time.monotonic()
            until = now + max(0.0, deadline - now) / (len(waiting) - i)
            try:
                done = self._advance_one(c, until)
            except Exception as e:  # must not come back at every tick
                self.log("request abandoned: %r" % (e,))
                c.jobs.clear()
                if getattr(c, "answer", None):
                    self._drop(c)
                continue
            if done:
                a, c.answer = c.answer, None
                self._respond(c, 200, a.body, extra="Content-Encoding: gzip\r\n" if a.zip else "",
                              head_only=a.head_only)

    @staticmethod
    def _advance_one(c, until):
        """Returns True when the answer the client waits for is ready."""
        while c.jobs:
            if next(c.jobs[0], None) is None:
                c.jobs.popleft()
            if time.monotonic() >= until:
                break
        return bool(getattr(c, "answer", None)) and c.answer.advance(until)

    def close(self):
        for c in list(self.conns):
            self._drop(c)
        for key in list(self.subscribers):
            self._forget(self.subscribers.pop(key))
        for w in self.watches.values():
            w.unbind()
        self.watches.clear()
        for s in (self.udp, self.http):
            try:
                s.close()
            except OSError:
                pass

    # -- following values ------------------------------------------------------------------------------------
    def _clients(self):
        return self.conns + list(self.subscribers.values())

    def _listening(self, c, root, send):
        """Follows every value at and under `root` for a client: a generator, one value per step."""
        node = self.tree.find(root)
        for n in _leaves(node) if node is not None else ():
            path = n.path()
            n = self.tree.find(path)  # the tree may have been swapped since the previous step
            if path not in c.last and root in c.listen and n is not None and n.readable:
                w = self.watches.get(path)
                if w is None:
                    w = self.watches[path] = Watch(path, n, self._dirty)
                w.clients.add(c)
                c.last[path] = None
                v = n.value()
                if send:
                    self._send(c, w, v)
                else:
                    c.last[path] = v
            yield True

    def _forget(self, c, root=None):
        """Stops following for a client: everything, or what only `root` asked for."""
        if root is None:
            c.jobs.clear()
            c.listen.clear()
        c.listen.discard(root)
        for path in [p for p in c.last if root is None or _under(p, root)]:
            if any(_under(path, other) for other in c.listen):
                continue
            del c.last[path]
            w = self.watches.get(path)
            if w is not None:
                w.clients.discard(c)
                if not w.clients:
                    w.unbind()
                    self._dirty.discard(w)
                    del self.watches[path]

    def _send(self, c, watch, v):
        if v is None or c.last.get(watch.path) == v:
            return
        c.last[watch.path] = v
        c.send_value(watch.path, osc.encode_message(watch.path, [v]))

    def _push(self, watch):
        if self.watches.get(watch.path) is not watch:
            return
        watch.bind()  # the object behind may have been replaced (another clip in the slot)
        v = watch.node.value()
        for c in list(watch.clients):
            self._send(c, watch, v)

    def _follow(self, deadline):
        now = time.monotonic()
        for key, s in list(self.subscribers.items()):
            for path in [p for p, t in s.expires.items() if t < now]:
                self._unsubscribe(key, path)
        while self._dirty:
            self._push(self._dirty.pop())
            if time.monotonic() >= deadline:
                break
        if self.watches:
            self._polled.run(lambda: [w for w in self.watches.values() if not w.live], self._push, deadline)
            self._verified.run(lambda: [w for w in self.watches.values() if w.live], self._push, deadline)

    # -- UDP -------------------------------------------------------------------------------------------------
    def _read_udp(self, deadline):
        for _ in range(8192):
            try:
                data, addr = self.udp.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:  # Windows reports here that a subscriber is gone
                continue
            if self._may_send(addr[0]):
                self._dispatch_osc(data, udp=addr)
            if time.monotonic() >= deadline:
                return

    def _may_send(self, ip):
        """OSC over UDP has no room for a password: with one, a computer may send while it has a WebSocket open."""
        if self.access.exempt(ip) or any(c.ws and c.addr[0] == ip for c in self.conns):
            return True
        self._log_refusal("OSC from %s refused: it needs the password or a place in trusted_addresses" % ip)
        return False

    def _dispatch_osc(self, data, udp=None, conn=None):
        for address, args in osc.decode(data):
            if udp is not None and address in ("/subscribe", "/unsubscribe"):
                self._subscription(address == "/subscribe", args, udp)
                continue
            for node in self.tree.match(address):
                if node.type is None:
                    continue
                try:
                    node.write(args)
                except Exception as e:  # a failing Live call must not stop the loop
                    self.log("write %s failed: %r" % (address, e))
                    continue
                if conn is not None and not self.echo and node.path() in conn.last:
                    conn.last[node.path()] = node.value()

    def _subscription(self, on, args, addr):
        """/subscribe <path> [port], for the OSC tools that have no WebSocket. Values go to the sender's IP only."""
        if not args or not isinstance(args[0], str):
            return
        port = args[1] if len(args) > 1 else addr[1]
        if type(port) is not int or not 0 < port < 65536:
            return
        key = (addr[0], port)
        node = self.tree.find(args[0])
        if node is None:
            return
        path = node.path()
        if not on:
            return self._unsubscribe(key, path)
        s = self.subscribers.get(key)
        if s is None:
            if len(self.subscribers) >= MAX_SUBSCRIBERS:
                self.log("too many UDP subscribers, %s refused" % addr[0])
                return
            s = self.subscribers[key] = _Subscriber(self.udp, key)
        s.expires[path] = time.monotonic() + LEASE
        if path not in s.listen:
            s.listen.add(path)
            s.jobs.append(self._listening(s, path, True))

    def _unsubscribe(self, key, path):
        s = self.subscribers.get(key)
        if s is None:
            return
        s.expires.pop(path, None)
        self._forget(s, path)
        if not s.expires:
            self._forget(self.subscribers.pop(key))

    # -- TCP -------------------------------------------------------------------------------------------------
    def _accept(self):
        for _ in range(16):
            try:
                s, addr = self.http.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            if len(self.conns) >= MAX_CONNECTIONS:
                s.close()
                continue
            s.setblocking(False)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 << 20)
            except OSError:
                pass
            self.conns.append(_Conn(s, addr))

    def _drop(self, c):
        if c in self.conns:
            self.conns.remove(c)
        c.answer = None
        self._forget(c)
        try:
            c.sock.close()
        except OSError:
            pass

    def _read_conn(self, c):
        try:
            data = c.sock.recv(1 << 18)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(c)
            return
        if not data:
            self._drop(c)
            return
        c.rbuf += data
        if not c.ws:
            if c.answer or c.close_after:
                c.rbuf.clear()  # one request per connection
                return
            i = c.rbuf.find(b"\r\n\r\n")
            if i < 0:
                if len(c.rbuf) > 65536:
                    self._drop(c)
                return
            head = c.rbuf[:i].decode("latin-1")
            del c.rbuf[:i + 4]
            self._http_request(c, head)
        if c.ws:
            self._read_frames(c)

    def _respond(self, c, status, body=b"", ctype="application/json", extra="", head_only=False):
        reasons = {200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
                   401: "Unauthorized", 405: "Method Not Allowed", 429: "Too Many Requests"}
        head = ("HTTP/1.1 %d %s\r\nContent-Type: %s; charset=utf-8\r\nContent-Length: %d\r\n%s"
                "Connection: close\r\n%s\r\n") % (status, reasons.get(status, ""), ctype, len(body),
                                                  getattr(c, "cors", ""), extra)
        c.wbuf += head.encode("latin-1") + (b"" if head_only else body)
        c.close_after = True

    def _http_request(self, c, head):
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                k = k.strip().lower()
                # two of these would let one be checked and the other used: neither passes
                headers[k] = "?" if k in headers and k in ("host", "origin") else v.strip()
        if len(parts) < 2:
            return self._respond(c, 400)
        try:
            served = c.sock.getsockname()[0]
        except OSError:
            served = ""
        if not self.guard.ok(headers, served):
            self._refuse(headers)
            return self._respond(c, 403)
        # only the origin that was checked is told that it may read, never "*"
        c.cors = "Vary: Origin\r\n"
        if headers.get("origin"):
            c.cors += ("Access-Control-Allow-Origin: %s\r\nAccess-Control-Allow-Methods: GET, HEAD, OPTIONS\r\n"
                       "Access-Control-Allow-Headers: Authorization\r\n" % headers["origin"])
        method, target = parts[0].upper(), parts[1]
        if method == "OPTIONS":
            return self._respond(c, 204)
        status = self.access.check(c.addr[0], headers, self.http_port)
        if status != 200:
            return self._respond(c, status, extra='WWW-Authenticate: Basic realm="Live", charset="UTF-8"\r\n'
                                 if status == 401 else "Retry-After: 60\r\n")
        if not self.access.exempt(c.addr[0]):
            c.cors += "Set-Cookie: %s; Path=/; HttpOnly; SameSite=Strict\r\n" % self.access.cookie(self.http_port)
        if method not in ("GET", "HEAD"):
            return self._respond(c, 405)
        if headers.get("upgrade", "").lower() == "websocket":
            return self._handshake(c, headers)
        head_only = method == "HEAD"
        path, _, query = target.split("#", 1)[0].partition("?")
        path, query = unquote(path) or "/", unquote(query).upper()
        if query == "HOST_INFO":
            return self._json(c, self.host_info(), head_only)
        if path == "/" and query == "UI" and self.page:
            return self._respond(c, 200, self.page, "text/html", "X-Frame-Options: DENY\r\n", head_only)
        node = self.tree.find(path)
        if node is None:
            return self._respond(c, 404)
        if query and (query != "CONTENTS" or node.type):
            a = attribute(node, query)
            return self._json(c, a, head_only) if a is not None else self._respond(c, 204)
        gzip = "gzip" in headers.get("accept-encoding", "").lower()
        c.answer = _Answer(json_pieces(node, bool(query)), gzip, head_only)

    def _refuse(self, headers):
        what = "Host %s, Origin %s" % (headers.get("host"), headers.get("origin"))
        self._log_refusal("web page refused (%s): see allowed_origins in the README" % what[:200])

    def _log_refusal(self, what):
        now = time.monotonic()
        if len(self._refused) > 100:
            self._refused.clear()
        if now - self._refused.get(what, -60.0) >= 60.0:
            self._refused[what] = now
            self.log(what)

    def _json(self, c, obj, head_only=False):
        self._respond(c, 200, json.dumps(obj, separators=(",", ":")).encode("utf-8"), head_only=head_only)

    # -- WebSocket -------------------------------------------------------------------------------------------
    def _handshake(self, c, headers):
        key = headers.get("sec-websocket-key")
        if not key:
            return self._respond(c, 400)
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode("latin-1")).digest()).decode("ascii")
        c.wbuf += ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode("ascii")
        c.ws = True

    def _read_frames(self, c):
        while c in self.conns and not c.close_after:
            b = c.rbuf
            if len(b) < 2:
                return
            final, opcode, n = b[0] & 0x80, b[0] & 0x0F, b[1] & 0x7F
            masked = bool(b[1] & 0x80)
            i = 2
            if n == 126:
                if len(b) < 4:
                    return
                n, i = struct.unpack(">H", b[2:4])[0], 4
            elif n == 127:
                if len(b) < 10:
                    return
                n, i = struct.unpack(">Q", b[2:10])[0], 10
            if n + (len(c.message[1]) if c.message else 0) > MAX_MESSAGE:
                return self._drop(c)
            need = i + (4 if masked else 0) + n
            if len(b) < need:
                return
            payload = _unmask(b[i + 4:need], b[i:i + 4]) if masked else bytes(b[i:need])
            del c.rbuf[:need]
            if opcode == 0x8:
                c.wbuf += _frame(0x8, payload[:2])
                c.close_after = True
                return
            elif opcode == 0x9:
                c.wbuf += _frame(0xA, payload)
            elif opcode in (0x0, 0x1, 0x2):
                if opcode:
                    c.message = [opcode, bytearray()]
                if c.message is None:
                    return self._drop(c)
                c.message[1] += payload
                if final:
                    (kind, data), c.message = c.message, None
                    if kind == 0x1:
                        self._command(c, bytes(data))
                    else:
                        self._dispatch_osc(bytes(data), conn=c)

    def _command(self, c, payload):
        try:
            o = json.loads(payload.decode("utf-8"))
            cmd, data = o.get("COMMAND"), o.get("DATA")
        except (ValueError, AttributeError):
            return
        if not isinstance(data, str):
            return
        node = self.tree.find(data)
        if node is None:
            return
        path = node.path()
        if cmd == "LISTEN" and path not in c.listen:
            c.listen.add(path)
            c.jobs.append(self._listening(c, path, False))
        elif cmd == "IGNORE" and path in c.listen:
            self._forget(c, path)

    def _broadcast_text(self, obj):
        data = _frame(0x1, json.dumps(obj).encode("utf-8"))
        for c in self.conns:
            if c.ws:
                c.wbuf += data

    def _flush(self):
        for c in list(self.conns):
            if c.wbuf:
                try:
                    for _ in range(8):
                        with memoryview(c.wbuf) as view:
                            sent = c.sock.send(view[:1 << 19])
                        del c.wbuf[:sent]
                        if not c.wbuf:
                            break
                except (BlockingIOError, InterruptedError):
                    pass
                except OSError:
                    self._drop(c)
                    continue
                if c.ws and len(c.wbuf) > MAX_BACKLOG:
                    self.log("%s does not read what it asked for: dropped" % c.addr[0])
                    self._drop(c)
                    continue
            if not c.wbuf and c.close_after:
                self._drop(c)
