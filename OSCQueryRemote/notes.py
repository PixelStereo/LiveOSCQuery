"""The notes of a MIDI clip as JSON: {"notes": [{"pitch": 60, "start_time": 0.0, "duration": 1.0, ...}]}."""
import json

# field -> (type, lowest, highest, default); no default: required
FIELDS = (
    ("pitch", int, 0, 127, None),
    ("start_time", float, -1e9, 1e9, None),
    ("duration", float, 1e-6, 1e9, None),
    ("velocity", float, 0.0, 127.0, 100.0),
    ("mute", bool, 0, 1, False),
    ("probability", float, 0.0, 1.0, 1.0),
    ("velocity_deviation", float, -127.0, 127.0, 0.0),
    ("release_velocity", float, 0.0, 127.0, 64.0),
)
EVERYTHING = (0, 128, -1e6, 2e6)  # from pitch, pitch span, from time, time span


def read(clip):
    if clip is None or not clip.is_midi_clip:
        return None
    notes = []
    for note in clip.get_notes_extended(*EVERYTHING):
        o = {}
        for name, type_, _lo, _hi, _default in FIELDS:
            o[name] = type_(getattr(note, name))
        notes.append(o)
    notes.sort(key=lambda o: (o["start_time"], o["pitch"]))
    return json.dumps({"notes": notes}, separators=(",", ":"))


def check(note):
    """The complete note, or a ValueError that says what is wrong."""
    if not isinstance(note, dict):
        raise ValueError("a note is a JSON object")
    out = {}
    for name, type_, lo, hi, default in FIELDS:
        value = note.get(name, default)
        if value is None:
            raise ValueError("%s is missing" % name)
        if isinstance(value, str):
            raise ValueError("%s is not a number" % name)
        value = type_(value)
        if not lo <= value <= hi:
            raise ValueError("%s is not between %s and %s" % (name, lo, hi))
        out[name] = value
    return out


def _add(clip, notes):
    try:
        from Live.Clip import MidiNoteSpecification
    except ImportError:  # outside Live (tests)
        MidiNoteSpecification = dict
    clip.add_new_notes(tuple(MidiNoteSpecification(**n) for n in notes))


def _one_undo(song, action):
    song.begin_undo_step()
    try:
        action()
    finally:
        song.end_undo_step()


def write(song, clip, text):
    """Replaces every note. Nothing is touched unless the whole text is valid."""
    if clip is None or not clip.is_midi_clip:
        raise ValueError("no MIDI clip here")
    given = json.loads(text)
    given = given.get("notes") if isinstance(given, dict) else given
    if not isinstance(given, list):
        raise ValueError('expected {"notes": [...]}')
    notes = [check(n) for n in given]

    def replace():
        clip.remove_notes_extended(*EVERYTHING)
        if notes:
            _add(clip, notes)
    _one_undo(song, replace)


def add(song, clip, values):
    if clip is None or not clip.is_midi_clip:
        raise ValueError("no MIDI clip here")
    note = check(dict(zip(("pitch", "start_time", "duration", "velocity", "mute"), values)))
    _one_undo(song, lambda: _add(clip, [note]))


def clear(song, clip):
    write(song, clip, "[]")
