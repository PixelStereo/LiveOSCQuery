"""A stand-in for Live whose objects have listeners, like Live's: properties without one are named in SILENT."""
import collections

import mock_live

SILENT = {"is_playing_slot", "length", "fold_state"}


class Observed(object):
    """Mixed into a mock: add_X_listener / remove_X_listener for each attribute, called when it is set."""

    def __getattr__(self, name):
        for prefix in ("add_", "remove_"):
            if name.startswith(prefix) and name.endswith("_listener"):
                prop = name[len(prefix):-len("_listener")]
                if prop in SILENT or not hasattr(self, prop):
                    break
                listeners = self.__dict__.setdefault("_listeners", collections.defaultdict(list))
                return listeners[prop].append if prefix == "add_" else listeners[prop].remove
        raise AttributeError(name)

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)
        self.notify(name)

    def notify(self, name):
        for callback in list(self.__dict__.get("_listeners", {}).get(name, ())):
            callback()

    def listeners(self):
        return sum(len(v) for v in self.__dict__.get("_listeners", {}).values())


def observed(cls):
    return type(cls.__name__, (Observed, cls), {})


Param = observed(mock_live.Param)
Param.automation_state = 0
Param.str_for_value = lambda self, v: "-inf dB" if v <= 0 else "%.1f dB" % ((v - 0.85) * 40)
Param.value_items = property(lambda self: ["Off", "On"])
Device, Mixer, Slot, View, Track, Scene, Song, SongView = [observed(getattr(mock_live, n)) for n in (
    "Device", "Mixer", "Slot", "View", "Track", "Scene", "Song", "SongView")]


class Note(object):
    def __init__(self, o):
        self.__dict__.update(o)


class Clip(Observed):
    def __init__(self, length=4.0):
        self.name, self.color, self.looping, self.length = "clip", 0xFF0000, True, length
        self.is_midi_clip, self.is_audio_clip, self.muted = True, False, False
        self.loop_start, self.loop_end, self.notes = 0.0, length, []

    @property
    def warping(self):
        raise RuntimeError("Only audio clips have a warping")

    def get_notes_extended(self, pitch, pitch_span, start, span):
        return [n for n in self.notes if pitch <= n.pitch < pitch + pitch_span and start <= n.start_time < start + span]

    def add_new_notes(self, given):
        self.notes = self.notes + [Note(n) for n in given]

    def remove_notes_extended(self, *_all):
        self.notes = []


class Chain(Observed):
    def __init__(self, name):
        self.name, self.mute, self.solo, self.color = name, False, False, 0x00FF00
        self.mixer_device, self.devices = Mixer(0), [Device("Inside")]


class Rack(Device):
    can_have_chains = True

    def __init__(self, name):
        Device.__init__(self, name)
        self.chains = [Chain("A"), Chain("B")]


# what the mocks build inside themselves is observable too
for _class in (Param, Device, Mixer, Slot, View, Track, Scene, SongView, Clip):
    setattr(mock_live, _class.__name__, _class)


def song(tracks=3, scenes=3):
    """A Song whose every object is observable."""
    s = Song(tracks, scenes)
    s.cue_points, s.undo_steps = [], []
    s.begin_undo_step = lambda: s.undo_steps.append("begin")
    s.end_undo_step = lambda: s.undo_steps.append("end")
    return s
