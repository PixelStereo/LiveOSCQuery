"""Security, live following, structure, clips, object model, settings and discovery, against an observable mock Live."""
import ast
import base64
import gzip
import json
import os
import pathlib
import socket
import struct
import sys
import tempfile
import time
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import observable_live as fake
from OSCQueryRemote import live_model, mdns, notes, object_model, osc, server as server_module, settings
from OSCQueryRemote.security import Guard
from OSCQueryRemote.server import Server
from test_all import WS, Rig


class LiveRig(Rig):
    def __init__(self, song=None, **options):
        self.song = song or fake.song()
        self.logs = []
        self.server = Server(live_model.build(self.song), "test", 0, 0, self.logs.append, **options)
        self.base = "http://127.0.0.1:%d" % self.server.http_port

    def raw(self, path="/", host=None, more="", pumps=20):
        s = socket.create_connection(("127.0.0.1", self.server.http_port))
        host = "127.0.0.1:%d" % self.server.http_port if host is None else host
        s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (path, host, more)).encode())
        self.pump(pumps)
        s.settimeout(0.5)
        out = b""
        try:
            while True:
                data = s.recv(65536)
                if not data:
                    break
                out += data
                self.server.poll()
        except socket.timeout:
            pass
        s.close()
        head, _, body = out.partition(b"\r\n\r\n")
        return int(head.split()[1]), head.decode("latin-1"), body

    def value(self, path):
        return self.get(path + "?VALUE")[1]["VALUE"][0]

    def rebuild(self):
        self.server.set_tree(live_model.build(self.song))


class Base(unittest.TestCase):
    options = {}

    def setUp(self):
        self.rig = LiveRig(**self.options)
        self.addCleanup(lambda: self.rig.server.close())

    def ws(self):
        ws = WS(self.rig)
        self.addCleanup(ws.s.close)
        return ws

    def values(self, ws):
        return [m for op, p in ws.frames() if op == 2 for m in osc.decode(p)]


UPGRADE = "Upgrade: websocket\r\nSec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n"


class Security(Base):
    options = {"allowed_origins": ["https://studio.example:8443"], "page": b"<html>"}

    def test_foreign_page_cannot_read_nor_connect(self):
        for origin in ("https://evil.example", "null", "http://127.0.0.1.evil.example", "http://localhost.evil.example",
                       "file://", "http://10.1.2.3:9101", "http://localhost@evil.example"):
            for more in ("", UPGRADE):
                status, head, body = self.rig.raw("/transport/tempo", more="Origin: %s\r\n%s" % (origin, more))
                self.assertEqual((status, body), (403, b""), origin)
                self.assertNotIn("Access-Control-Allow-Origin", head)
        self.assertTrue(any("evil.example" in m for m in self.rig.logs))

    def test_dns_rebinding(self):
        for host in ("evil.example", "evil.example:9101", "localhost.evil.example", "127.0.0.1.evil.example", "", "a b"):
            self.assertEqual(self.rig.raw("/", host=host)[0], 403, host)
            self.assertEqual(self.rig.raw("/", host=host, more="Origin: http://%s\r\n%s" % (host, UPGRADE))[0], 403)
        self.assertEqual(self.rig.raw("/", more="Host: evil.example\r\n")[0], 403)

    def test_allowed(self):
        port = self.rig.server.http_port
        for origin in ("http://localhost:3000", "http://127.0.0.1:%d" % port, "http://[::1]:80",
                       "https://studio.example:8443"):
            status, head, _ = self.rig.raw("/transport/tempo", more="Origin: %s\r\n" % origin)
            self.assertEqual(status, 200)
            self.assertIn("Access-Control-Allow-Origin: %s\r\n" % origin, head)
            self.assertEqual(self.rig.raw(more="Origin: %s\r\n%s" % (origin, UPGRADE))[0], 101)
        for host in ("localhost:9101", "192.168.1.20:9101", "[::1]", "studio.example"):
            self.assertEqual(self.rig.raw("/?HOST_INFO", host=host)[0], 200, host)
        status, head, _ = self.rig.raw("/?HOST_INFO")
        self.assertEqual(status, 200)
        self.assertNotIn("Access-Control-Allow-Origin", head)
        guard = Guard()
        self.assertTrue(guard.ok({}, "127.0.0.1"))
        self.assertTrue(guard.origin_ok("http://192.168.1.20:9101", "192.168.1.20"))
        self.assertFalse(guard.origin_ok("http://192.168.1.21:9101", "192.168.1.20"))
        self.assertEqual(self.rig.raw("/?UI")[2], b"<html>")


class Password(Base):
    options = {"password": "s\u00e9same", "page": b"<html>"}
    AUTH = "Authorization: Basic %s\r\n"

    def setUp(self):
        Base.setUp(self)
        self.ours = self.rig.server.access._is_ours
        self.rig.server.access._is_ours = lambda ip: False  # as seen from another computer

    @staticmethod
    def auth(password, user="x"):
        return Password.AUTH % base64.b64encode((user + ":" + password).encode("utf-8")).decode()

    def test_http_and_websocket(self):
        rig = self.rig
        for path in ("/", "/?UI", "/?HOST_INFO", "/transport/tempo"):
            for more in ("", UPGRADE, self.auth("wrong"), "Cookie: oscquery_%d=\r\n" % rig.server.http_port):
                status, head, body = rig.raw(path, more=more, pumps=4)
                self.assertEqual((status, body), (401, b""))
                self.assertNotIn("Set-Cookie", head)
                rig.server.access._failures.clear()
        self.assertIn("WWW-Authenticate: Basic", head)
        status, head, body = rig.raw("/?UI", more=self.auth("s\u00e9same"))
        self.assertEqual((status, body), (200, b"<html>"))
        cookie = head.split("Set-Cookie: ")[1].split(";")[0]
        self.assertIn("HttpOnly; SameSite=Strict", head)
        self.assertEqual(rig.raw(more="Cookie: a=b; %s\r\n%s" % (cookie, UPGRADE))[0], 101)
        self.assertEqual(rig.raw(more=self.auth("s\u00e9same") + UPGRADE)[0], 101)
        # the password does not open the door to other sites
        self.assertEqual(rig.raw(more="Origin: https://evil.example\r\nCookie: %s\r\n" % cookie)[0], 403)

    def test_guessing_is_slowed(self):
        for _ in range(10):
            self.assertEqual(self.rig.raw("/?HOST_INFO", more=self.auth("no"), pumps=3)[0], 401)
        self.assertEqual(self.rig.raw("/?HOST_INFO", more=self.auth("s\u00e9same"), pumps=3)[0], 429)
        self.rig.server.access._failures["127.0.0.1"][1] -= 61
        self.assertEqual(self.rig.raw("/?HOST_INFO", more=self.auth("s\u00e9same"), pumps=3)[0], 200)

    def test_udp(self):
        rig = self.rig
        rig.udp("/transport/tempo", 99.0)
        rig.udp("/subscribe", "/transport/tempo")
        self.assertEqual((rig.song.tempo, rig.server.subscribers), (120.0, {}))
        self.assertIn("trusted_addresses", rig.logs[-1])
        s = socket.create_connection(("127.0.0.1", rig.server.http_port))
        s.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\n%s%s\r\n" % (self.auth("s\u00e9same"), UPGRADE)).encode())
        rig.pump()
        rig.udp("/transport/tempo", 99.0)
        self.assertEqual(rig.song.tempo, 99.0)
        s.close()
        rig.pump()
        rig.udp("/transport/tempo", 98.0)
        self.assertEqual(rig.song.tempo, 99.0)
        rig.server.access.trusted.add("127.0.0.1")
        rig.udp("/transport/tempo", 97.0)
        self.assertEqual((rig.song.tempo, rig.raw()[0]), (97.0, 200))

    def test_this_computer_is_exempt(self):
        self.rig.server.access._is_ours = self.ours
        self.assertEqual(self.rig.raw()[0], 200)
        self.assertFalse(self.rig.server.access.exempt("192.0.2.7"))


class Following(Base):
    def test_listeners_only_while_followed(self):
        rig, ws = self.rig, self.ws()
        volume = rig.song.tracks[0].mixer_device.volume
        ws.send_text({"COMMAND": "LISTEN", "DATA": "/tracks/0/volume"})
        other = self.ws()
        other.send_text({"COMMAND": "LISTEN", "DATA": "/tracks/0/volume"})
        self.assertEqual(volume.listeners(), 1)
        self.assertTrue(rig.server.watches["/tracks/0/volume"].live)
        volume.value = 0.25
        self.assertEqual(self.values(ws), [("/tracks/0/volume", [0.25])])
        self.assertEqual(self.values(other), [("/tracks/0/volume", [0.25])])
        ws.send_text({"COMMAND": "IGNORE", "DATA": "/tracks/0/volume"})
        self.assertEqual(volume.listeners(), 1)
        other.s.close()
        rig.pump()
        self.assertEqual((volume.listeners(), rig.server.watches), (0, {}))

    def test_without_listener_is_polled(self):
        ws = self.ws()
        slot = self.rig.song.tracks[0].clip_slots[0]
        ws.send_text({"COMMAND": "LISTEN", "DATA": "/tracks/0/clips/0/length"})
        self.assertFalse(self.rig.server.watches["/tracks/0/clips/0/length"].live)
        slot.clip.length = 8.0
        self.assertEqual(self.values(ws), [("/tracks/0/clips/0/length", [8.0])])

    def test_container_follows_what_appears_and_a_replaced_track(self):
        rig, ws = self.rig, self.ws()
        ws.send_text({"COMMAND": "LISTEN", "DATA": "/tracks"})
        gone = rig.song.tracks[0]
        rig.song.tracks = [rig.song.tracks[1], rig.song.tracks[2], fake.Track("A"), fake.Track("New")]
        rig.rebuild()
        frames = ws.frames()
        while True:
            more = ws.frames()
            if not more:
                break
            frames += more
        commands = [json.loads(p) for op, p in frames if op == 1]
        self.assertIn({"COMMAND": "PATH_ADDED", "DATA": "/tracks/3"}, commands)
        self.assertIn({"COMMAND": "PATH_CHANGED", "DATA": "/tracks/0"}, commands)
        values = dict((a, v) for op, p in frames if op == 2 for a, v in osc.decode(p))
        self.assertEqual(values["/tracks/0/name"], ["T1"])
        self.assertEqual(values["/tracks/3/name"], ["New"])
        self.assertEqual(gone.mixer_device.volume.listeners(), 0)
        rig.song.tracks[3].name = "Again"
        self.assertIn(("/tracks/3/name", ["Again"]), self.values(ws))

    def test_unchanged_branches_are_kept(self):
        tree = self.rig.server.tree
        kept, touched = tree.find("/tracks/0"), tree.find("/tracks/1")
        kept.children, touched.children
        self.rig.song.tracks[1].devices = self.rig.song.tracks[1].devices + [fake.Device("New")]
        self.rig.rebuild()
        self.assertIs(self.rig.server.tree.find("/tracks/0"), kept)
        self.assertIsNot(self.rig.server.tree.find("/tracks/1"), touched)
        self.assertIsNotNone(self.rig.server.tree.find("/tracks/1/devices/1/parameters/0"))

    def test_osc_patterns(self):
        self.rig.udp("/tracks/*/mute", True)
        self.assertEqual([t.mute for t in self.rig.song.tracks], [True] * 3)
        self.rig.udp("/tracks/[0-1]/solo", True)
        self.rig.udp("/tracks/{0,2}/arm", True)
        self.assertEqual([(t.solo, t.arm) for t in self.rig.song.tracks], [(True, True), (True, False), (False, True)])
        self.rig.udp("/tracks/[z-a]/mute", False)  # malformed

    def test_udp_subscription(self):
        rig = self.rig
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.settimeout(0.5)
        to = ("127.0.0.1", rig.server.osc_port)
        s.sendto(osc.encode_message("/subscribe", ["/transport/tempo"]), to)
        rig.pump()
        self.assertEqual(osc.decode(s.recv(999)), [("/transport/tempo", [120.0])])
        rig.song.tempo = 90.0
        rig.pump()
        self.assertEqual(osc.decode(s.recv(999)), [("/transport/tempo", [90.0])])
        s.sendto(osc.encode_message("/unsubscribe", ["/transport/tempo"]), to)
        rig.pump()
        self.assertEqual((rig.server.subscribers, rig.song.listeners()), ({}, 0))
        s.sendto(osc.encode_message("/subscribe", ["/transport/tempo"]), to)
        rig.pump()
        next(iter(rig.server.subscribers.values())).expires["/transport/tempo"] = 0
        rig.pump()
        self.assertEqual(rig.server.subscribers, {})

    def test_no_echo(self):
        for echo in (True, False):
            self.rig.server.echo = echo
            ws, other = self.ws(), self.ws()
            for w in (ws, other):
                w.send_text({"COMMAND": "LISTEN", "DATA": "/tracks/0/pan"})
            packet = osc.encode_message("/tracks/0/pan", [0.5 if echo else -0.5])
            ws.s.sendall(struct.pack(">BB", 0x82, 0x80 | len(packet)) + b"\0\0\0\0" + packet)
            self.rig.pump()
            self.assertEqual(len(self.values(ws)), int(echo))
            self.assertEqual(len(self.values(other)), 1)

    def test_fragmented_message(self):
        ws = self.ws()
        packet = osc.encode_message("/transport/tempo", [77.0])
        for opcode, part in ((0x02, packet[:9]), (0x80, packet[9:])):
            ws.s.sendall(struct.pack(">BB", opcode, 0x80 | len(part)) + b"\0\0\0\0" + part)
        self.rig.pump()
        self.assertEqual(self.rig.song.tempo, 77.0)


class Content(Base):
    def test_clip_and_notes(self):
        rig, base = self.rig, "/tracks/0/clips/0/clip"
        clip = rig.song.tracks[0].clip_slots[0].clip
        self.assertEqual(rig.get("/tracks/0/clips/0")[1]["CONTENTS"]["clip"]["CONTENTS"], {})
        content = rig.get(base)[1]["CONTENTS"]
        self.assertEqual(content["loop_end"]["VALUE"], [4.0])
        self.assertNotIn("VALUE", content["warping"])
        rig.udp(base + "/add_note", 60, 0.0, 1.0)
        rig.udp(base + "/add_note", 64, 1.0, 0.5, 90.0, True)
        got = json.loads(rig.value(base + "/notes"))["notes"]
        self.assertEqual([(n["pitch"], n["velocity"], n["mute"]) for n in got], [(60, 100.0, False), (64, 90.0, True)])
        rig.udp(base + "/notes", '{"notes":[{"pitch":61,"start_time":0,"duration":2},{"pitch":200,"start_time":0,"duration":1}]}')
        self.assertEqual(len(clip.notes), 2)  # one is wrong: nothing changed
        self.assertIn("pitch", rig.logs[-1])
        rig.udp(base + "/notes", '{"notes":[{"pitch":61,"start_time":0,"duration":2}]}')
        self.assertEqual([n.pitch for n in clip.notes], [61])
        self.assertEqual(rig.song.undo_steps, ["begin", "end"] * 3)
        rig.udp(base + "/clear_notes")
        self.assertEqual(clip.notes, [])
        rig.udp("/tracks/0/clips/1/clip/add_note", 60, 0.0, 1.0)
        self.assertIn("no MIDI clip", rig.logs[-1])

    def test_followed_clip_is_replaced(self):
        rig, ws = self.rig, self.ws()
        slot = rig.song.tracks[0].clip_slots[0]
        first = slot.clip
        ws.send_text({"COMMAND": "LISTEN", "DATA": "/tracks/0/clips/0/name"})
        slot.clip = fake.Clip()
        slot.clip.name = "Second"
        slot.notify("has_clip")
        self.assertEqual(self.values(ws), [("/tracks/0/clips/0/name", ["Second"])])
        self.assertEqual((first.listeners(), slot.clip.listeners()), (0, 1))

    def test_arrangement(self):
        rig, track = self.rig, self.rig.song.tracks[0]
        track.arrangement_clips = [fake.Clip(2.0)]
        rig.rebuild()
        rig.server.tree.root.add(live_model.build(rig.song).root.child("tracks"))
        self.assertEqual(rig.value("/tracks/0/arrangement/0/length"), 2.0)
        self.assertEqual(rig.get("/tracks/0/arrangement/1")[0], 404)
        track.arrangement_clips = [fake.Clip(3.0), fake.Clip(5.0)]
        self.assertEqual(rig.value("/tracks/0/arrangement/1/length"), 5.0)
        self.assertEqual(sorted(rig.get("/tracks/0/arrangement")[1]["CONTENTS"]), ["0", "1"])

    def test_decibels(self):
        volume, path = self.rig.song.tracks[0].mixer_device.volume, "/tracks/0/volume_db"
        self.assertAlmostEqual(self.rig.value(path), 0.0)
        self.rig.udp(path, -6.0)
        self.assertAlmostEqual(volume.value, 0.7, 3)
        self.rig.udp(path, -200.0)
        self.assertEqual((volume.value, self.rig.value(path)), (0.0, -70.0))

    def test_volume_scale(self):
        scale = dict(json.loads(self.rig.value("/master/volume_scale")))
        self.assertEqual(list(scale), [6, 0, -6, -12, -24])  # the mock stops at -34 dB, then silence
        self.assertAlmostEqual(scale[0], 0.85, 3)
        self.assertAlmostEqual(scale[-12], 0.55, 3)

    def test_device_and_rack(self):
        rig, track = self.rig, self.rig.song.tracks[0]
        track.devices = [fake.Rack("Rack")]
        rig.rebuild()
        base = "/tracks/0/devices/0"
        rig.udp(base + "/chains/1/volume", 0.1)
        self.assertAlmostEqual(track.devices[0].chains[1].mixer_device.volume.value, 0.1, 5)
        self.assertEqual(rig.value(base + "/chains/0/devices/0/name"), "Inside")
        before = live_model.signature(rig.song)
        track.devices[0].chains[0].devices = []
        self.assertNotEqual(live_model.signature(rig.song), before)
        self.assertEqual(rig.value(base + "/texts/1"), "-14.0 dB")
        self.assertEqual(json.loads(rig.value(base + "/items/0")), ["Off", "On"])
        rig.udp(base + "/normalized/1", 0.75)
        self.assertEqual(track.devices[0].parameters[1].value, 0.75)

    def test_routing(self):
        rig, track = self.rig, self.rig.song.tracks[0]
        kinds = [types.SimpleNamespace(display_name=n) for n in ("Ext. In", "No Input")]
        track.input_routing_type, track.available_input_routing_types = kinds[0], kinds
        rig.server.set_tree(live_model.build(rig.song))
        fresh = live_model.build(rig.song)
        rig.server.tree = fresh
        node = rig.get("/tracks/0/routing/input_type")[1]
        self.assertEqual((node["VALUE"], node["RANGE"]), (["Ext. In"], [{"VALS": ["Ext. In", "No Input"]}]))
        rig.udp("/tracks/0/routing/input_type", "No Input")
        self.assertIs(track.input_routing_type, kinds[1])

    def test_persistent_ids(self):
        class Track(object):
            def __init__(self, data=None):
                self.data = dict(data or {})
            def get_data(self, key, default):
                return self.data.get(key, default)
            def set_data(self, key, value):
                self.data[key] = value
        a, b = Track(), Track()
        self.assertEqual(live_model.TrackIds(True).update([a, b]), ["0", "1"])
        self.assertEqual(live_model.TrackIds(True).update([b, Track(b.data), a]), ["1", "2", "0"])
        c = Track()
        live_model.TrackIds().update([c])
        self.assertEqual(c.data, {})

    def test_large_answer_is_sliced_complete_and_compressed(self):
        song = fake.song(24, 16)
        rig = LiveRig(song)
        self.addCleanup(rig.server.close)
        slowest = 0.0
        s = socket.create_connection(("127.0.0.1", rig.server.http_port))
        self.addCleanup(s.close)
        s.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nAccept-Encoding: gzip\r\n\r\n")
        s.setblocking(False)
        out, ticks = b"", 0
        while ticks < 20000:
            start = time.perf_counter()
            rig.server.poll()
            slowest = max(slowest, time.perf_counter() - start)
            ticks += 1
            try:
                data = s.recv(1 << 20)
                if not data:
                    break
                out += data
            except BlockingIOError:
                pass
        head, _, body = out.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Encoding: gzip", head)
        self.assertEqual(json.loads(gzip.decompress(body)), server_describe(rig.server.tree.root))
        self.assertGreater(ticks, 5)
        self.assertLess(slowest, 0.25)


def server_describe(node):
    from OSCQueryRemote.tree import describe
    return json.loads(json.dumps(describe(node)))


class Lom(object):
    """What Live's classes look like: properties, methods with Boost.Python docstrings, a parent."""
    def __init__(self, parent=None, name=""):
        self._parent, self._name, self._items, self._picked, self.calls = parent, name, [], None, []
    canonical_parent = property(lambda self: self._parent)
    name = property(lambda self: self._name, lambda self, v: setattr(self, "_name", v))
    length = property(lambda self: 4.0)
    items = property(lambda self: tuple(self._items))
    picked = property(lambda self: self._picked, lambda self, v: setattr(self, "_picked", v))
    broken = property(lambda self: 1 / 0)
    def add_name_listener(self, f): pass
    def fire(self):
        "fire( (Lom)arg1) -> None :\n    Launches."
        self.calls.append("fire")
    def jump(self, *a):
        "jump( (Lom)self, (float)beats [, (bool)now=False]) -> None :"
        self.calls.append(a)
    def take(self, *a):
        "take( (Lom)self, (Lom)other) -> None :"
        self.calls.append(a)
    def odd(self, *a):
        "odd( (Lom)self, (tuple)things) -> None :"


class ObjectModel(unittest.TestCase):
    def setUp(self):
        self.song = Lom(name="Song")
        self.song._items = [Lom(self.song, "A"), Lom(self.song, "B")]
        self.model = object_model.ObjectModel({"song": lambda: self.song})
        self.rig = LiveRig()
        self.addCleanup(self.rig.server.close)
        self.rig.server.tree.root.add(self.model.node())

    def test_browse_read_write(self):
        rig, (a, b) = self.rig, self.song._items
        self.assertEqual(rig.get("/")[1]["CONTENTS"]["lom"]["CONTENTS"], {})
        o = rig.get("/lom/song")[1]["CONTENTS"]
        self.assertEqual(sorted(o), ["fire", "items", "jump", "length", "name", "picked", "take"])
        self.assertEqual((o["length"]["ACCESS"], o["name"]["ACCESS"], o["fire"]["TYPE"], o["jump"]["TYPE"]), (1, 3, "N", "fT"))
        self.assertEqual(rig.value("/lom/song/items/1/name"), "B")
        self.assertEqual(rig.get("/lom/song/items/2")[0], 404)
        rig.udp("/lom/song/items/0/name", "Z")
        self.assertEqual(a.name, "Z")
        rig.udp("/lom/song/picked", "/lom/song/items/1")
        self.assertIs(self.song.picked, b)
        self.assertEqual(rig.value("/lom/song/picked"), "/lom/song/items/1")
        rig.udp("/lom/song/picked", "/nowhere")
        self.assertIs(self.song.picked, b)
        rig.udp("/lom/song/fire")
        rig.udp("/lom/song/jump", 2.0)
        rig.udp("/lom/song/jump", 2.0, True)
        rig.udp("/lom/song/jump")  # an argument is missing
        rig.udp("/lom/song/take", "/lom/song/items/0")
        self.assertEqual(self.song.calls, ["fire", (2.0,), (2.0, True), (a,)])

    def test_followed_path_leaves(self):
        ws = WS(self.rig)
        self.addCleanup(ws.s.close)
        ws.send_text({"COMMAND": "LISTEN", "DATA": "/lom/song/items/1/name"})
        self.song._items.pop(0)
        self.song._items.append(Lom(self.song, "C"))
        self.rig.server.recheck_on_demand()
        self.assertEqual([osc.decode(p) for op, p in ws.frames() if op == 2], [[("/lom/song/items/1/name", ["C"])]])
        self.song._items = []
        self.rig.server.recheck_on_demand()
        self.assertIn(b"PATH_REMOVED", ws.frames()[0][1])


class Script(unittest.TestCase):
    """The control surface itself, with a stand-in for Live's framework."""

    def test_life(self):
        class Guarded(object):
            def __enter__(self): pass
            def __exit__(self, *_a): pass

        class ControlSurface(object):
            def __init__(self, song): self._song, self.logs = song, []
            def song(self): return self._song
            def component_guard(self): return Guarded()
            def log_message(self, m): self.logs.append(m)
            def show_message(self, m): pass
            def update_display(self): pass
            def disconnect(self): pass

        timers = []

        class Timer(object):
            def __init__(self, callback, interval, repeat): self.callback, self.on = callback, False; timers.append(self)
            def start(self): self.on = True
            def stop(self): self.on = False

        saved = dict(sys.modules)
        try:
            framework = types.ModuleType("_Framework.ControlSurface")
            framework.ControlSurface = ControlSurface
            live = types.ModuleType("Live")
            live.Base = types.SimpleNamespace(Timer=Timer)
            sys.modules.update({"_Framework": types.ModuleType("_Framework"), "_Framework.ControlSurface": framework,
                                "Live": live})
            for name in [n for n in sys.modules if n.startswith("OSCQueryRemote")]:
                del sys.modules[name]
            import OSCQueryRemote
            from OSCQueryRemote import settings as fresh
            fresh.load = lambda log=None: dict(fresh.DEFAULTS, name="t", network="local")
            song = fake.song()
            surface = OSCQueryRemote.create_instance(song)
            self.addCleanup(surface.disconnect)
            self.assertIsNotNone(surface._server, surface.logs)
            self.assertTrue(timers[0].on)
            self.assertTrue(surface._structure.complete)
            self.assertIn(b"<html", surface._server.page)
            timers[0].callback()
            song.tracks = song.tracks + [fake.Track("New")]
            timers[0].callback()
            self.assertIsNotNone(surface._server.tree.find("/tracks/3"))
            song.tracks[1].view.selected_device = song.tracks[1].devices[0]
            song.view.selected_track = song.tracks[1]
            surface._next_selection = 0
            surface.update_display()  # the timer ran since: nothing to do
            surface.update_display()  # it did not: ticks by itself
            self.assertEqual(surface._device, song.tracks[1].devices[0])
            self.assertIsNotNone(surface._server.tree.find("/lom/song"))
            self.assertEqual([m for m in surface.logs if "failed" in m], [])
            surface.disconnect()
            self.assertFalse(timers[0].on)
            self.assertEqual(song.listeners() + sum(t.listeners() for t in song.tracks), 0)
        finally:
            for name in [n for n in sys.modules if n not in saved]:
                del sys.modules[name]
            sys.modules.update(saved)


class Settings(unittest.TestCase):
    def load(self, text):
        logs = []
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.json")
            if text is not None:
                pathlib.Path(path).write_text(text, encoding="utf-8")
            return settings.load(path, logs.append), logs

    def test_settings(self):
        s, logs = self.load(None)
        self.assertEqual((s["osc_port"], s["network"], logs), (9100, "all", []))
        self.assertTrue(s["name"].startswith("Live "))
        s, logs = self.load('{"name":"Stage","osc_port":80,"network":"local","echo":0,"nope":1,"http_port":true}')
        self.assertEqual((s["name"], s["osc_port"], s["http_port"], s["network"], s["echo"]), ("Stage", 9100, 9101, "local", True))
        self.assertEqual(len(logs), 4)
        # when what limits access cannot be read, nothing is open to the network
        for text in ("{", '{"password":1234}', '{"network":"Local"}', '{"password":["secret"],"network":"all"}'):
            s, logs = self.load(text)
            self.assertEqual((s["network"], len(logs)), ("local", 1), text)
            self.assertNotIn("secret", logs[0])
        self.assertEqual(self.load('{"trusted_addresses":["studio"]}')[0]["trusted_addresses"], [])
        self.assertEqual(len(self.load('{"allowed_origins":["studio.example"]}')[1]), 1)


class Discovery(unittest.TestCase):
    def test_direct_answer(self):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        r = mdns.Responder("Live v1.2 test", 9101, addresses=["127.0.0.1"], group=(mdns.GROUP, port))
        r.start()
        self.addCleanup(r.stop)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.settimeout(1)
        ask = lambda name, kind: struct.pack(">6H", 7, 0, 1, 0, 0, 0) + mdns._labels(name.split(".")) + struct.pack(">HH", kind, 1)
        s.sendto(ask("_http._tcp.local", mdns.PTR), ("127.0.0.1", port))
        s.sendto(b"\0" * 5, ("127.0.0.1", port))
        s.sendto(ask("_oscjson._TCP.local", mdns.PTR), ("127.0.0.1", port))
        r.poll()
        data = s.recv(9000)
        id_, flags, questions, answers = struct.unpack_from(">4H", data)
        self.assertEqual((id_, flags, questions, answers), (7, 0x8400, 1, 4))
        i, found = 12, {}
        _, i = mdns.read_name(data, i)
        i += 4
        for _ in range(answers):
            name, i = mdns.read_name(data, i)
            kind, _c, _ttl, n = struct.unpack_from(">HHIH", data, i)
            i += 10
            found[kind] = (name, i)
            i += n
        self.assertEqual(i, len(data))
        self.assertEqual(mdns.read_name(data, found[mdns.PTR][1])[0][0], "Live v1.2 test")
        self.assertEqual(struct.unpack_from(">H", data, found[mdns.SRV][1] + 4)[0], 9101)
        self.assertEqual(data[found[mdns.A][1]:found[mdns.A][1] + 4], b"\x7f\0\0\x01")


class Python37(unittest.TestCase):
    def test_syntax(self):  # Live 11 runs Python 3.7
        for path in (ROOT / "OSCQueryRemote").glob("*.py"):
            ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 7))


if __name__ == "__main__":
    unittest.main()
