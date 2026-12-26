"""OSCQuery remote script: exposes the whole Live set over OSC with OSCQuery discovery.

Install: copy this folder into  <User Library>/Remote Scripts/  and pick it in Live's Link/Tempo/MIDI preferences.
"""
import os
import time

try:
    from _Framework.ControlSurface import ControlSurface
except ImportError:  # outside Live (tests)
    ControlSurface = None

TICK_MS = 15              # Live's timer; without it, update_display() ticks every 100 ms
SELECTION_EVERY = 0.1     # seconds between two looks at the selected device
RECHECK_EVERY = 1.0       # the same for the followed paths of /lom
STRUCTURE_EVERY = 0.5     # the same for the structure of the set, when a listener is missing
STRUCTURE_SAFETY = 5.0    # and when Live tells by itself

if ControlSurface is not None:
    from . import live_model, settings
    from .mdns import Advertiser
    from .object_model import ObjectModel
    from .server import Server
    from .tree import Tree

    class OSCQueryRemote(ControlSurface):
        def __init__(self, c_instance):
            ControlSurface.__init__(self, c_instance)
            self._signature = None
            self._device = None
            self._server = None
            self._advertiser = None
            self._timer = None
            self._timer_ticks = 0
            self._seen_ticks = 0
            self._ticking = False
            self._next_selection = self._next_structure = self._next_recheck = 0.0
            self._structure = live_model.Structure()
            with self.component_guard():
                try:
                    s = settings.load(log=self.log_message)
                    self._track_ids = live_model.TrackIds(s["persistent_ids"])
                    self._model = self._object_model() if s["object_model"] else None
                    self._server = Server(Tree(), s["name"], s["osc_port"], s["http_port"], self.log_message,
                                          local=s["network"] == "local", allowed_origins=s["allowed_origins"],
                                          echo=s["echo"], page=self._page(),
                                          password=s["password"], trusted=s["trusted_addresses"])
                    self._rebuild()
                    if s["network"] != "local":
                        self._advertiser = Advertiser(s["name"], self._server.http_port, self.log_message)
                        self._advertiser.start()
                    self._start_timer()
                    self.log_message("OSCQuery: HTTP %d, OSC %d" % (self._server.http_port, self._server.osc_port))
                    self.show_message("OSCQuery: http port %d" % self._server.http_port)
                except Exception as e:
                    self.log_message("OSCQuery failed to start: %r" % (e,))

        def _object_model(self):
            roots = {"song": self.song}
            try:
                import Live
                roots["application"] = Live.Application.get_application
            except (ImportError, AttributeError):
                pass
            return ObjectModel(roots)

        @staticmethod
        def _page():
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mixer.html"), "rb") as f:
                    return f.read()
            except OSError:
                return None

        def _start_timer(self):
            try:
                import Live
                self._timer = Live.Base.Timer(callback=self._on_timer, interval=TICK_MS, repeat=True)
                self._timer.start()
            except Exception as e:
                self._timer = None
                self.log_message("OSCQuery: no timer (%r), 100 ms ticks" % (e,))

        def _on_timer(self):
            self._timer_ticks += 1
            self._tick()

        def update_display(self):
            ControlSurface.update_display(self)
            if self._timer_ticks == self._seen_ticks:  # no timer, or it does not run
                self._tick()
            self._seen_ticks = self._timer_ticks

        def _rebuild(self):
            song = self.song()
            signature = live_model.signature(song)
            device = live_model.selected_device(song)
            tree = live_model.build(song, self._track_ids, signature)
            if self._model is not None:
                tree.root.add(self._model.node())
            self._server.set_tree(tree)
            self._structure.follow(song, signature)
            self._signature = signature
            self._device = device

        def _look_at_structure(self, now):
            if now >= self._next_selection:
                self._next_selection = now + SELECTION_EVERY
                device = live_model.selected_device(self.song())
                if device != self._device:
                    self._device = device
                    self._server.set_branch(live_model.view_branch(self.song()))
            if now >= self._next_recheck:
                self._next_recheck = now + RECHECK_EVERY
                self._server.recheck_on_demand()
            if self._structure.changed or now >= self._next_structure:
                self._structure.changed = False
                self._next_structure = now + (STRUCTURE_SAFETY if self._structure.complete else STRUCTURE_EVERY)
                if live_model.signature(self.song()) != self._signature:
                    self._rebuild()

        def _tick(self):
            if self._server is None or self._ticking:
                return
            self._ticking = True  # some Live calls run Live's own event loop
            try:
                self._look_at_structure(time.monotonic())
                if self._advertiser is not None:
                    self._advertiser.poll()
                self._server.poll()
            except Exception as e:
                self.log_message("OSCQuery tick failed: %r" % (e,))
            finally:
                self._ticking = False

        def disconnect(self):
            if self._timer is not None:
                try:
                    self._timer.stop()
                except Exception:
                    pass
                self._timer = None
            self._structure.stop()
            if self._advertiser is not None:
                self._advertiser.stop()
            if self._server is not None:
                self._server.close()
                self._server = None
            ControlSurface.disconnect(self)

    def create_instance(c_instance):
        return OSCQueryRemote(c_instance)
