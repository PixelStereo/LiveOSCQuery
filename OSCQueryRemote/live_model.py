"""Builds the OSCQuery tree from Live's object model (Live 11 and 12).

Paths are index based (/tracks/0/volume) and carry the name as a value, so a rename never moves a path.
The content of a track or of a device is built the first time a client looks inside, and kept as long as the track or
the device keeps its shape. What this version of Live does not have is left out.
"""
import json

from . import notes
from .osc import RGBA
from .tree import Node, Tree


def _has(obj, name):
    """hasattr() that also survives the RuntimeErrors Live raises (the main track has no arm)."""
    try:
        getattr(obj, name)
        return True
    except Exception:
        return False


def _try(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _setter(obj, name):
    def set_(v):
        setattr(obj, name, v)
    return set_


# never changes during the life of the object: nothing to follow
FIXED = {"class_name", "class_display_name", "type", "is_midi_clip", "is_audio_clip", "has_midi_input",
         "can_compare_ab"}


def prop(parent, name, obj, attr, type, rng=None, rw=True, desc=None, unit=None):
    return parent.add(Node(name, type, lambda: getattr(obj, attr), _setter(obj, attr) if rw else None, rng, desc,
                           sources=lambda: [] if attr in FIXED else [(obj, attr)], unit=unit))


def props(parent, obj, table):
    """Adds the properties of a table (name, type, range, writable[, attribute]) this Live has."""
    for row in table:
        attr = row[4] if len(row) > 4 else row[0]
        if _has(obj, attr):
            prop(parent, row[0], obj, attr, row[1], row[2], row[3])


def constant(parent, name, type, value, desc=None):
    return parent.add(Node(name, type, lambda: value, description=desc, sources=lambda: []))


def trigger(parent, name, fn, desc=None):
    return parent.add(Node(name, "N", None, lambda _v: fn(), None, desc))


def triggers(parent, obj, names):
    for name in names:
        if callable(_try(lambda: getattr(obj, name))):
            trigger(parent, name, getattr(obj, name))


def container(parent, name, desc=None, load=None, key=None, on_demand=False):
    return parent.add(Node(name, description=desc, load=load, key=key, on_demand=on_demand))


# -- device parameters ---------------------------------------------------------------------------------------------

def param(parent, name, p):
    """A DeviceParameter: its value is the raw one, RANGE says min and max."""
    try:
        lo, hi = float(p.min), float(p.max)
        quantized = bool(p.is_quantized)
    except Exception:
        lo, hi, quantized = 0.0, 1.0, False

    def set_(v):
        p.value = float(v)

    n = parent.add(Node(name, "i" if quantized else "f", lambda: p.value, set_,
                        (int(lo), int(hi)) if quantized else (lo, hi), lambda: p.name,
                        sources=lambda: [(p, "value")]))
    if quantized:
        n.get = lambda: int(round(p.value))
    return n


DB_MIN = -70.0  # stands for -inf


def _decibels(p, value):
    """The dB Live displays for a volume."""
    text = p.str_for_value(value).lower().replace("db", "").replace(",", ".").replace(u"\u2212", "-").strip()
    db = float(text)
    return max(DB_MIN, db) if db == db else DB_MIN


def _edge(p, before):
    """The lowest raw value whose dB is no longer `before`."""
    lo, hi = float(p.min), float(p.max)
    for _ in range(20):
        middle = (lo + hi) / 2
        if before(_decibels(p, middle)):
            lo = middle
        else:
            hi = middle
    return hi


def _raw(p, db):
    """The middle of the raw values Live displays as this dB."""
    if db <= DB_MIN:
        return float(p.min)
    return (_edge(p, lambda x: x < db) + _edge(p, lambda x: x <= db)) / 2


SCALE = (6, 0, -6, -12, -24, -48)


def volume_scale(parent, p):
    """Where the dB marks of a fader go, read from Live: it documents no formula. Every volume has the same curve."""
    if _try(lambda: _decibels(p, p.max)) is None:
        return
    found = []

    def get():
        if not found:
            marks = [(db, _raw(p, db)) for db in SCALE]
            # only the marks this fader reaches
            found.append(json.dumps([[db, round(raw, 4)] for db, raw in marks if abs(_decibels(p, raw) - db) < 0.5]))
        return found[0]
    parent.add(Node("volume_scale", "s", get, sources=lambda: [],
                    description="The dB marks of a fader, as JSON: [[dB, raw volume], ...]"))


def volume_db(parent, p, name="volume_db"):
    """The volume in dB. Live only converts from the raw value: writing searches for the value that gives the dB."""
    if _try(lambda: _decibels(p, p.max)) is None:
        return

    def set_(db):
        p.value = _raw(p, db)

    parent.add(Node(name, "f", lambda: _decibels(p, p.value), set_, (DB_MIN, _decibels(p, p.max)),
                    "-70 stands for silence", sources=lambda: [(p, "value")], unit="gain.db"))


def _normalized(parent, name, p):
    def get():
        return (p.value - p.min) / (p.max - p.min) if p.max > p.min else 0.0

    def set_(v):
        v = p.min + v * (p.max - p.min)
        p.value = float(round(v)) if p.is_quantized else v

    parent.add(Node(name, "f", get, set_, (0.0, 1.0), lambda: p.name, sources=lambda: [(p, "value")]))


# -- devices -------------------------------------------------------------------------------------------------------

def _chain_lists(device):
    if not getattr(device, "can_have_chains", False):
        return ()
    return tuple(tuple((c, tuple(_try(lambda: c.mixer_device.sends, ())), devices_shape(c)) for c in chains)
                 for chains in (_try(lambda: device.chains, ()), _try(lambda: device.return_chains, ())))


def devices_shape(track):
    return tuple((d, tuple(d.parameters), _chain_lists(d)) for d in track.devices)


def devices(parent, track, shape=None):
    shape = devices_shape(track) if shape is None else shape

    def load(node):
        for i, key in enumerate(shape):
            _device(node, str(i), key)
    return container(parent, "devices", load=load, key=(track, shape))


def _device(parent, name, key):
    device, parameters, chain_lists = key

    def each(node, add):
        for i, p in enumerate(parameters):
            add(node, str(i), p)

    def load(d):
        prop(d, "name", device, "name", "s", rw=False)
        prop(d, "class_name", device, "class_name", "s", rw=False)
        props(d, device, (("type", "i", None, False), ("is_active", "T", None, False),
                          ("class_display_name", "s", None, False),
                          ("can_compare_ab", "T", None, False), ("is_using_compare_preset_b", "T", None, True)))
        each(container(d, "parameters"), param)
        each(container(d, "automation_state"),
             lambda n, i, p: prop(n, i, p, "automation_state", "i", rw=False))
        each(container(d, "normalized", "The parameters from 0 to 1", on_demand=True), _normalized)
        each(container(d, "texts", "The values of the parameters as Live displays them", on_demand=True),
             lambda n, i, p: n.add(Node(i, "s", lambda: p.str_for_value(p.value), description=lambda: p.name,
                                        sources=lambda: [(p, "value")])))
        items = container(d, "items", "The names of the values of the parameters that are lists, as JSON",
                          on_demand=True)
        for i, p in enumerate(parameters):
            if _try(lambda: p.is_quantized, False):
                items.add(Node(str(i), "s", lambda p=p: json.dumps([str(v) for v in p.value_items]),
                               description=lambda p=p: p.name, sources=lambda: []))
        triggers(d, device, ("save_preset_to_compare_ab_slot", "add_macro", "remove_macro", "randomize_macros",
                             "store_variation", "recall_selected_variation", "recall_last_used_variation",
                             "delete_selected_variation"))
        props(d, device, (("variation_count", "i", None, False), ("selected_variation_index", "i", None, True),
                          ("visible_macro_count", "i", None, False)))
        for label, chains in zip(("chains", "return_chains"), chain_lists):
            if chains:
                box = container(d, label)
                for i, (chain, _sends, shape) in enumerate(chains):
                    container(box, str(i), load=lambda n, c=chain, s=shape: _chain(n, c, s), key=(chain, shape))
    return container(parent, name, load=load, key=key)


def _chain(n, chain, shape):
    props(n, chain, (("name", "s", None, True), ("mute", "T", None, True), ("solo", "T", None, True),
                     ("in_note", "i", (-1, 127), True), ("out_note", "i", (0, 127), True),
                     ("choke_group", "i", (0, 16), True)))
    _color(n, chain, "color")
    mixer = _try(lambda: chain.mixer_device)
    if mixer is not None:
        param(n, "volume", mixer.volume)
        volume_db(n, mixer.volume)
        param(n, "pan", mixer.panning)
        sends = container(n, "sends")
        for i, s in enumerate(_try(lambda: mixer.sends, ())):
            param(sends, str(i), s)
    devices(n, chain, shape)


# -- tracks --------------------------------------------------------------------------------------------------------

def _rgba(rgb):
    return RGBA((int(rgb) & 0xFFFFFF) << 8 | 0xFF)


def _color(parent, obj, attr, rw=True):
    if not _has(obj, attr):
        return
    parent.add(Node("color", "r", lambda: _rgba(getattr(obj, attr)),
                    (lambda v: setattr(obj, attr, v >> 8)) if rw else None, sources=lambda: [(obj, attr)]))
    prop(parent, "color_rgb", obj, attr, "i", (0, 0xFFFFFF), rw)


def _meter(parent, track):
    audio = getattr(track, "has_audio_output", False)
    if audio or getattr(track, "has_midi_output", False):
        prop(parent, "output_meter", track, "output_meter_level", "f", (0.0, 1.0), rw=False)
    if audio:
        for channel in ("output_meter_left", "output_meter_right"):
            prop(parent, channel, track, channel, "f", (0.0, 1.0), rw=False)


def _routing(parent, track):
    """Inputs and outputs, chosen by the name Live displays; VALS lists the names."""
    def add(name):
        choices = "available_%ss" % name

        def names():
            return [str(r.display_name) for r in getattr(track, choices)]

        def set_(wanted):
            for r in getattr(track, choices):
                if str(r.display_name) == wanted:
                    setattr(track, name, r)
                    return
            raise ValueError("no such routing: %s" % wanted)

        if _has(track, name) and _has(track, choices):
            box.add(Node(name.replace("_routing", ""), "s", lambda: getattr(track, name).display_name, set_,
                         vals=names, sources=lambda: [(track, name)]))

    box = container(parent, "routing")
    for name in ("input_routing_type", "input_routing_channel", "output_routing_type", "output_routing_channel"):
        add(name)


def _mixer(parent, track, with_arm=False, with_sends=True, shape=None):
    _meter(parent, track)
    m = track.mixer_device
    prop(parent, "name", track, "name", "s")
    param(parent, "volume", m.volume)
    volume_db(parent, m.volume)
    param(parent, "pan", m.panning)
    prop(parent, "mute", track, "mute", "T")
    prop(parent, "solo", track, "solo", "T")
    if with_arm and getattr(track, "can_be_armed", False):
        prop(parent, "arm", track, "arm", "T")
        props(parent, track, (("monitoring", "i", (0, 2), True, "current_monitoring_state"),))
    _color(parent, track, "color")
    props(parent, m, (("crossfade_assign", "i", (0, 2), True),))
    if with_sends:
        sends = container(parent, "sends")
        for i, s in enumerate(m.sends):
            param(sends, str(i), s)
        if _try(lambda: _decibels(m.volume, m.volume.max)) is not None:
            decibels = container(parent, "sends_db")
            for i, s in enumerate(m.sends):
                volume_db(decibels, s, str(i))
    _routing(parent, track)
    devices(parent, track, shape)


# name, type, range, writable; a value the clip does not have (warping of a MIDI clip) is left out of the answer
CLIP = (
    ("name", "s", None, True), ("length", "f", None, False), ("looping", "T", None, True),
    ("loop_start", "f", None, True), ("loop_end", "f", None, True),
    ("start_marker", "f", None, True), ("end_marker", "f", None, True),
    ("start_time", "f", None, False), ("end_time", "f", None, False),
    ("playing_position", "f", None, False), ("is_playing", "T", None, False), ("is_recording", "T", None, False),
    ("is_midi_clip", "T", None, False), ("is_audio_clip", "T", None, False),
    ("muted", "T", None, True), ("has_envelopes", "T", None, False), ("has_groove", "T", None, False),
    ("signature_numerator", "i", (1, 99), True), ("signature_denominator", "i", (1, 16), True),
    ("launch_mode", "i", (0, 3), True), ("launch_quantization", "i", (0, 14), True),
    ("legato", "T", None, True), ("velocity_amount", "f", (0.0, 1.0), True),
    ("warping", "T", None, True), ("warp_mode", "i", (0, 6), True), ("ram_mode", "T", None, True),
    ("gain", "f", (0.0, 1.0), True), ("gain_display_string", "s", None, False),
    ("pitch_coarse", "i", (-48, 48), True), ("pitch_fine", "f", (-50.0, 49.0), True),
    ("file_path", "s", None, False),
)


def clip_nodes(node, song, get, sources, delete=None):
    """Everything there is to a clip. get(): the clip, or None; sources(attribute): what tells it changed."""
    def existing():
        clip = get()
        if clip is None:
            raise ValueError("no clip here")
        return clip

    def add(name, type, rng, rw):
        node.add(Node(name, type, lambda: getattr(existing(), name),
                      (lambda v: setattr(existing(), name, v)) if rw else None, rng, sources=lambda: sources(name)))

    for row in CLIP:
        add(*row)
    node.add(Node("color", "r", lambda: _rgba(existing().color), lambda v: setattr(existing(), "color", v >> 8),
                  sources=lambda: sources("color")))
    node.add(Node("notes", "s", lambda: notes.read(get()), lambda text: notes.write(song, get(), text),
                  description="The notes of a MIDI clip, as JSON; writing replaces them all",
                  sources=lambda: sources("notes")))
    node.add(Node("add_note", "ifffT", set=lambda v: notes.add(song, get(), v), optional=2,
                  description="pitch, start and duration in beats, velocity, mute"))
    trigger(node, "clear_notes", lambda: notes.clear(song, get()))
    for name in ("fire", "stop", "crop", "duplicate_loop", "clear_all_envelopes"):
        trigger(node, name, lambda name=name: getattr(existing(), name)())
    node.add(Node("quantize", "if", set=lambda v: existing().quantize(*v),
                  description="Live's quantization grid (1 to 8), amount from 0 to 1"))
    node.add(Node("move_playing_pos", "f", set=lambda v: existing().move_playing_pos(v), description="In beats"))
    if delete is not None:
        trigger(node, "delete", delete)


def _slot(parent, name, song, slot, midi_track):
    s = container(parent, name)
    trigger(s, "fire", slot.fire)
    trigger(s, "stop", slot.stop)
    if midi_track and callable(getattr(slot, "create_clip", None)):
        def create_midi_clip(length):
            if not slot.has_clip and 0 < length < float("inf"):
                slot.create_clip(length)

        s.add(Node("create_midi_clip", "f", set=create_midi_clip, description="Length in beats"))
    s.add(Node("record", "f", set=lambda beats: slot.fire(beats), range=(0.25, 4096.0),
               description="Launches the slot, a recording lasting this many beats"))
    s.add(Node("has_clip", "T", lambda: slot.has_clip, sources=lambda: [(slot, "has_clip")]))
    s.add(Node("playing", "T", lambda: slot.is_playing))  # Live has no listener for this one
    s.add(Node("triggered", "T", lambda: slot.is_triggered, sources=lambda: [(slot, "is_triggered")]))

    def clip():
        return slot.clip if slot.has_clip else None

    def sources(attr):
        c = clip()
        return [(slot, "has_clip")] + ([(c, attr)] if c is not None and attr not in FIXED else [])

    def add(name, type, attr, default, rw=True, rng=None):
        def get():
            c = clip()
            return _try(lambda: getattr(c, attr), default) if c is not None else default

        def set_(v):
            c = clip()
            if c is not None:
                setattr(c, attr, v)

        return s.add(Node(name, type, get, set_ if rw else None, rng, sources=lambda: sources(attr)))

    add("name", "s", "name", "")
    rgb = add("color_rgb", "i", "color", 0, rng=(0, 0xFFFFFF))
    s.add(Node("color", "r", lambda: _rgba(rgb.get()), lambda v: rgb.set(v >> 8), sources=lambda: sources("color")))
    add("is_midi_clip", "T", "is_midi_clip", False, rw=False)
    add("looping", "T", "looping", False)
    add("length", "f", "length", 0.0, rw=False)
    container(s, "clip", "Everything there is to the clip: read this path to get it", on_demand=True,
              load=lambda n: clip_nodes(n, song, clip, sources, lambda: slot.delete_clip()))


class _Arrangement(Node):
    """The clips of the arrangement of a track, by order in time: as many children as there are clips now."""

    def __init__(self, song, track):
        Node.__init__(self, "arrangement", description="The clips of the arrangement", on_demand=True)
        self.song, self.track = song, track

    def _clip(self, i):
        clips = self.track.arrangement_clips
        return clips[i] if i < len(clips) else None

    def _sources(self, i, attr):
        c = self._clip(i)
        return [(self.track, "arrangement_clips")] + ([(c, attr)] if c is not None and attr not in FIXED else [])

    @property
    def children(self):
        count = _try(lambda: len(self.track.arrangement_clips), 0)
        for i in range(len(self._children), count):
            node = Node(str(i), on_demand=True, load=lambda n, i=i: clip_nodes(
                n, self.song, lambda: self._clip(i), lambda attr: self._sources(i, attr),
                lambda: self.track.delete_clip(self._clip(i))))
            node.parent = self
            self._children[node.name] = node
        for i in range(count, len(self._children)):
            del self._children[str(i)]
        return self._children


def _index_of(items, obj):
    for i, o in enumerate(items):
        if o == obj:
            return i
    return -1


class TrackIds(object):
    """Allocates track IDs without depending on Live proxy hashing: session-local, or kept in the Live set."""

    KEY = "OSCQueryRemote.id"

    def __init__(self, persistent=False):
        self.entries = []
        self.next_id = 0
        self.persistent = persistent

    def _stored(self, track):
        value = _try(lambda: track.get_data(self.KEY, None)) if self.persistent else None
        return value if isinstance(value, str) and value.isdigit() else None

    def update(self, tracks):
        known = [next((key for obj, key in self.entries if track == obj), None) for track in tracks]
        taken = set(k for k in known if k is not None)
        for i, track in enumerate(tracks):
            if known[i] is None:
                key = self._stored(track)
                if key is not None and key not in taken:  # a duplicated track carries the ID of the original
                    known[i] = key
                    taken.add(key)
        if taken:
            self.next_id = max(self.next_id, max(int(k) for k in taken) + 1)
        for i, track in enumerate(tracks):
            if known[i] is None:
                known[i] = str(self.next_id)
                self.next_id += 1
            if self.persistent and self._stored(track) != known[i]:
                _try(lambda: track.set_data(self.KEY, known[i]))
        self.entries = list(zip(tracks, known))
        return known


# -- the whole tree ------------------------------------------------------------------------------------------------

TRANSPORT = (
    ("record", "T", None, True, "record_mode"), ("session_record", "T", None, True),
    ("overdub", "T", None, True, "arrangement_overdub"), ("loop", "T", None, True),
    ("loop_start", "f", (0.0, 1e9), True), ("loop_length", "f", (0.0, 1e9), True),
    ("metronome", "T", None, True),
    ("punch_in", "T", None, True), ("punch_out", "T", None, True),
    ("nudge_up", "T", None, True), ("nudge_down", "T", None, True),
    ("signature_numerator", "i", (1, 99), True), ("signature_denominator", "i", (1, 16), True),
    ("clip_trigger_quantization", "i", (0, 13), True), ("midi_recording_quantization", "i", (0, 8), True),
    ("groove_amount", "f", (0.0, 1.3), True), ("swing_amount", "f", (0.0, 1.0), True),
    ("root_note", "i", (0, 11), True), ("scale_name", "s", None, True), ("scale_mode", "T", None, True),
    ("back_to_arranger", "T", None, True), ("session_automation_record", "T", None, True),
    ("is_counting_in", "T", None, False), ("session_record_status", "i", None, False),
    ("can_undo", "T", None, False), ("can_redo", "T", None, False), ("song_length", "f", None, False),
)


def _transport(root, song):
    t = container(root, "transport", "Song transport")
    t.add(Node("play", "T", lambda: song.is_playing, lambda v: song.start_playing() if v else song.stop_playing(),
               sources=lambda: [(song, "is_playing")]))
    trigger(t, "stop", song.stop_playing)
    trigger(t, "continue", song.continue_playing)
    trigger(t, "stop_all_clips", song.stop_all_clips)
    prop(t, "tempo", song, "tempo", "f", (20.0, 999.0), unit="time.bpm")
    prop(t, "position", song, "current_song_time", "f", (0.0, 1e9), desc="Beats")
    props(t, song, TRANSPORT)
    triggers(t, song, ("tap_tempo", "undo", "redo", "play_selection", "capture_midi", "re_enable_automation",
                       "jump_to_next_cue", "jump_to_prev_cue", "set_or_delete_cue", "trigger_session_record"))
    for name in ("jump_by", "scrub_by"):
        if callable(_try(lambda: getattr(song, name))):
            t.add(Node(name, "f", set=getattr(song, name), description="Beats"))


def _set(root, song):
    """What changes the structure of the Live set."""
    s = container(root, "set", "Creates, duplicates and deletes tracks and scenes")
    for name in ("create_midi_track", "create_audio_track", "create_scene", "duplicate_track", "duplicate_scene",
                 "delete_track", "delete_scene", "delete_return_track"):
        if callable(_try(lambda: getattr(song, name))):
            create = name.startswith("create")
            s.add(Node(name, "i", set=getattr(song, name),
                       description="Index; -1: at the end" if create else "Index"))
    triggers(s, song, ("create_return_track", "capture_and_insert_scene"))


def view_branch(song):
    v = Node("view", description="What is selected in Live")
    view = song.view

    def selection(name, all_, attr, desc=None):
        def set_(i):
            items = all_()
            if 0 <= i < len(items):
                setattr(view, attr, items[i])
        v.add(Node(name, "i", lambda: _index_of(all_(), getattr(view, attr)), set_,
                   (0, max(0, len(all_()) - 1)), desc, sources=lambda: [(view, attr)]))

    selection("selected_track", lambda: list(song.tracks), "selected_track",
              "Index in /tracks, -1 when a return or the master")
    selection("selected_return", lambda: list(song.return_tracks), "selected_track",
              "Index in /returns, -1 when it is not a return")
    selection("selected_scene", lambda: list(song.scenes), "selected_scene")
    props(v, view, (("follow_song", "T", None, True), ("draw_mode", "T", None, True)))
    trigger(v, "select_master", lambda: setattr(view, "selected_track", song.master_track))
    if callable(getattr(view, "select_device", None)):
        def select_device(at):
            view.select_device(song.tracks[at[0]].devices[at[1]])
        v.add(Node("select_device", "ii", set=select_device, description="Index of the track, index of the device"))
    dev = selected_device(song)
    if dev is not None:
        _device(v, "selected_device", (dev, tuple(dev.parameters), _chain_lists(dev)))
    return v


def build(song, track_ids=None, shape=None):
    """shape: signature(song), when it has just been read."""
    tree = Tree()
    root = tree.root
    scenes, tracks, returns, master, cues = signature(song) if shape is None else shape

    _transport(root, song)
    _set(root, song)

    tr = container(root, "tracks")
    live_tracks = [t[0][0] for t in tracks]
    ids = (track_ids if track_ids is not None else TrackIds()).update(live_tracks)
    stable = container(root, "tracks_by_id", "Track addresses stable during this session")
    for i, (traits, slots) in enumerate(tracks):
        track, group = traits[0], traits[1]
        group_index = _index_of(live_tracks, group) if group is not None else -1
        group_id = ids[group_index] if group_index >= 0 else ""

        def load(n, track=track, slots=slots, shape=traits[-1], id=ids[i], group_id=group_id):
            _mixer(n, track, with_arm=True, shape=shape)
            constant(n, "id", "s", id)
            constant(n, "group_id", "s", group_id)
            if getattr(track, "is_foldable", False):
                prop(n, "folded", track, "fold_state", "T")
            props(n, track, (("playing_slot", "i", None, False, "playing_slot_index"),
                             ("fired_slot", "i", None, False, "fired_slot_index"),
                             ("is_frozen", "T", None, False), ("has_midi_input", "T", None, False)))
            trigger(n, "stop", track.stop_all_clips)
            trigger(n, "select", lambda: setattr(song.view, "selected_track", track))
            midi_track = bool(getattr(track, "has_midi_input", False))
            clips = container(n, "clips")
            for j, slot in enumerate(slots):
                _slot(clips, str(j), song, slot, midi_track)
            if _has(track, "arrangement_clips"):
                n.add(_Arrangement(song, track))

        key = (track, traits, slots, ids[i], group_id)
        for branch, name in ((tr, str(i)), (stable, ids[i])):
            container(branch, name, desc=lambda track=track: track.name, load=load, key=key)

    rt = container(root, "returns")
    for i, traits in enumerate(returns):
        container(rt, str(i), desc=lambda track=traits[0]: track.name, key=traits,
                  load=lambda n, t=traits: _mixer(n, t[0], with_sends=False, shape=t[-1]))

    m = container(root, "master")
    mm = master[0]
    _meter(m, mm)
    param(m, "volume", mm.mixer_device.volume)
    volume_db(m, mm.mixer_device.volume)
    volume_scale(m, mm.mixer_device.volume)
    param(m, "pan", mm.mixer_device.panning)
    for name, attr in (("cue_volume", "cue_volume"), ("crossfader", "crossfader")):
        if _has(mm.mixer_device, attr):
            param(m, name, getattr(mm.mixer_device, attr))
    _color(m, mm, "color")
    devices(m, mm, master[-1])

    sc = container(root, "scenes")
    for i, scene in enumerate(scenes):
        n = container(sc, str(i), key=(scene,))
        prop(n, "name", scene, "name", "s")
        _color(n, scene, "color")
        props(n, scene, (("is_empty", "T", None, False), ("is_triggered", "T", None, False),
                         ("tempo", "f", (20.0, 999.0), True), ("tempo_enabled", "T", None, True),
                         ("signature_numerator", "i", (1, 99), True, "time_signature_numerator"),
                         ("signature_denominator", "i", (1, 16), True, "time_signature_denominator"),
                         ("signature_enabled", "T", None, True, "time_signature_enabled")))
        trigger(n, "fire", scene.fire)
        trigger(n, "select", lambda scene=scene: setattr(song.view, "selected_scene", scene))

    if cues is not None:
        cu = container(root, "cues", "The locators of the arrangement")
        for i, cue in enumerate(cues):
            n = container(cu, str(i), key=(cue,))
            prop(n, "name", cue, "name", "s")
            prop(n, "time", cue, "time", "f", rw=False, desc="Beats")
            trigger(n, "jump", cue.jump)

    root.add(view_branch(song))
    return tree


def selected_device(song):
    try:
        return song.view.selected_track.view.selected_device
    except Exception:
        return None


def _track_shape(track):
    return (track, getattr(track, "group_track", None),
            bool(getattr(track, "is_foldable", False)),
            bool(getattr(track, "can_be_armed", False)),
            bool(getattr(track, "has_midi_input", False)),
            bool(getattr(track, "has_audio_output", False)),
            bool(getattr(track, "has_midi_output", False)),
            tuple(track.mixer_device.sends), devices_shape(track))


def signature(song):
    """Keep Live object references so replacements with the same shape are detected."""
    cues = _try(lambda: tuple(song.cue_points))
    if cues is not None:
        cues = tuple(sorted(cues, key=lambda c: c.time))
    return (
        tuple(song.scenes),
        tuple((_track_shape(t), tuple(t.clip_slots)) for t in song.tracks),
        tuple(_track_shape(t) for t in song.return_tracks),
        _track_shape(song.master_track),
        cues,
    )


class Structure(object):
    """Tells when signature() is worth reading again, from Live's listeners on what holds other objects."""

    def __init__(self):
        self.changed = True
        self.complete = False  # False: some listener is missing, look regularly
        self._bound = []

    def _note(self):
        self.changed = True

    def follow(self, song, shape):
        self.stop()
        self.complete = True
        for name in ("tracks", "return_tracks", "scenes", "cue_points"):
            self._bind(song, name)
        for traits in [t[0] for t in shape[1]] + list(shape[2]) + [shape[3]]:
            self._bind(traits[0], "devices")
            self._devices(traits[-1])
        for traits, _slots in shape[1]:
            self._bind(traits[0], "clip_slots")

    def _devices(self, shape):
        for device, _parameters, chain_lists in shape:
            self._bind(device, "parameters")
            if chain_lists:
                self._bind(device, "chains")
            for chains in chain_lists:
                for chain, _sends, inside in chains:
                    self._bind(chain, "devices")
                    self._devices(inside)

    def _bind(self, obj, name):
        callback = lambda: self._note()
        try:
            getattr(obj, "add_%s_listener" % name)(callback)
            self._bound.append((getattr(obj, "remove_%s_listener" % name), callback))
        except Exception:
            self.complete = False

    def stop(self):
        bound, self._bound = self._bound, []
        for remove, callback in bound:
            _try(lambda: remove(callback))
