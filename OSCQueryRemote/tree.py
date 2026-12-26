"""The OSCQuery tree: nodes, lookup, and the JSON description (attribute names as pxs-core writes them)."""
import json
import re

from .osc import RGBA


# OSC type -> how a written value is coerced
def _coerce(t, v):
    if t == "r":
        if not isinstance(v, RGBA):
            raise ValueError("expected OSC RGBA")
        return v
    if t == "f":
        return float(v)
    if t == "i":
        return int(round(float(v)))
    if t == "T":
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "t", "yes", "on")
        return bool(v)
    if t == "s":
        return str(v)
    return v


def _plain(t, v):
    """A value read in Live (possibly an enum), as the plain type the node announces."""
    if v is None or t == "r":
        return v
    if t == "f":
        return float(v)
    if t == "i":
        return int(v)
    if t == "T":
        return bool(v)
    return str(v)


class Node(object):
    """A container (type None) or a parameter.

    type: 'f' float, 'i' int, 's' string, 'T' boolean, 'r' color, 'N' trigger (no value). A write-only node may
        take several arguments ("fff"); the last `optional` ones may be left out.
    get(): the current value, or None. set(value): applies a coerced value (set(None) for a trigger, set([..]) for
        several arguments).
    description, vals: a value or a callable returning one. vals: the strings a 's' node accepts.
    sources(): the (Live object, property) pairs the value depends on, so that a client's LISTEN can rest on Live's
        own listeners. None: unknown, the value is polled. An empty list: the value never changes.
    load(node): fills a container the first time somebody looks inside.
    key: what the content of a container was built from. Two containers of equal keys are interchangeable.
    on_demand: a container read only when asked by its own path, never as a part of its parent.
    """

    def __init__(self, name, type=None, get=None, set=None, range=None, description=None, sources=None, vals=None,
                 unit=None, load=None, key=None, on_demand=False, optional=0):
        self.name = name
        self.parent = None
        self.type = type
        self.get = get
        self.set = set
        self.range = range
        self.description = description
        self.sources = sources
        self.vals = vals
        self.unit = unit
        self.key = key
        self.on_demand = on_demand
        self.optional = optional
        self._load = load
        self._children = {}  # insertion ordered

    @property
    def loaded(self):
        return self._load is None

    @property
    def children(self):
        if self._load is not None:
            load, self._load = self._load, None
            load(self)
        return self._children

    def child(self, name):
        return self.children.get(name)

    @property
    def access(self):
        if self.type is None:
            return 0
        if self.type == "N":
            return 2
        return (1 if self.get else 0) | (2 if self.set else 0)

    @property
    def readable(self):
        return bool(self.type and self.type != "N" and self.get)

    def add(self, node):
        node.parent = self
        self.children[node.name] = node
        return node

    def path(self):
        parts = []
        n = self
        while n is not None and n.parent is not None:
            parts.append(n.name)
            n = n.parent
        return "/" + "/".join(reversed(parts))

    def value(self):
        if not self.get:
            return None
        try:
            return _plain(self.type, self.get())
        except Exception:
            return None

    def write(self, args):
        """Applies an incoming OSC message. Returns True when something was done."""
        if self.set is None or self.type is None:
            return False
        if self.type == "N":
            self.set(None)
            return True
        if len(self.type) > 1 or self.optional:
            if not len(self.type) - self.optional <= len(args) <= len(self.type):
                raise ValueError("expected %d argument(s), got %d" % (len(self.type), len(args)))
            self.set([_coerce(t, a) for t, a in zip(self.type, args)])
            return True
        if not args:
            return False
        v = _coerce(self.type, args[0])
        if v != v:
            raise ValueError("not a number")
        if self.range and self.type in "fi":
            v = max(self.range[0], min(self.range[1], v))
            if self.type == "i":
                v = int(v)
        self.set(v)
        return True

    def walk(self):
        """This node and everything below, but the containers that are read on demand."""
        yield self
        for n in list(self.children.values()):
            if not n.on_demand:
                for d in n.walk():
                    yield d


_WILD = re.compile(r"[*?\[{]")


def _pattern(part):
    """One part of an OSC 1.0 address pattern, as a compiled regular expression."""
    out, i = "", 0
    while i < len(part):
        c = part[i]
        end = part.find({"[": "]", "{": "}"}.get(c, "\0"), i + 1)
        if c == "*":
            if not out.endswith(".*"):
                out += ".*"
        elif c == "?":
            out += "."
        elif c == "[" and end > i + 1:
            inside = part[i + 1:end]
            negated = inside[0] == "!" and len(inside) > 1
            inside = inside[1:] if negated else inside
            out += "[%s%s]" % ("^" if negated else "", re.sub(r"([\\\]\[^&~|])", r"\\\1", inside))
            i = end
        elif c == "{" and end > 0:
            out += "(?:%s)" % "|".join(re.escape(s) for s in part[i + 1:end].split(","))
            i = end
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out + r"\Z")


class Tree(object):
    def __init__(self):
        self.root = Node("")

    def find(self, path):
        node = self.root
        for part in path.split("/"):
            if part:
                node = node.child(part)
                if node is None:
                    return None
        return node

    def match(self, address):
        """The nodes an OSC address names: one, or several when it is a pattern (/tracks/*/mute)."""
        if not _WILD.search(address):
            node = self.find(address)
            return [node] if node is not None else []
        nodes = [self.root]
        for part in [p for p in address.split("/") if p]:
            if _WILD.search(part):
                try:
                    wanted = _pattern(part)
                except re.error:
                    return []
                nodes = [c for n in nodes for name, c in list(n.children.items()) if wanted.match(name)]
            else:
                nodes = [c for c in (n.child(part) for n in nodes) if c is not None]
        return nodes


def merge(old, new, path=""):
    """Compares two builds of a branch; the parts of `new` that did not change are replaced by those of `old`, with
    what is loaded in them. Returns the topmost paths (removed, added, changed)."""
    removed, added, changed = [], [], []
    if not old.loaded:  # nobody ever looked inside: there is nobody to tell
        return removed, added, changed
    before, after = old.children, new.children
    for name in before:
        if name not in after:
            removed.append(path + "/" + name)
    for name, node in list(after.items()):
        previous = before.get(name)
        if previous is None:
            added.append(path + "/" + name)
        elif node.type is None and previous.type is None:
            if node.key is not None and node.key == previous.key:
                after[name] = previous
                previous.parent = new
                continue
            r, a, c = merge(previous, node, path + "/" + name)
            removed += r
            added += a
            # the same address now leads to another Live object
            if node.key and previous.key and node.key[0] != previous.key[0]:
                changed.append(path + "/" + name)
            else:
                changed += c
    return removed, added, changed


def _json_value(t, v):
    if t == "r":
        return "#%08X" % v
    if t == "T":
        return bool(v)
    if t == "i":
        return int(v)
    if t == "f":
        v = float(v)
        return v if v == v and abs(v) != float("inf") else 0.0
    return "" if v is None else str(v)


def _call(v):
    try:
        return v() if callable(v) else v
    except Exception:
        return None


def _own(node, path):
    """Every attribute of a node but its CONTENTS."""
    o = {"FULL_PATH": path, "ACCESS": node.access}
    d = _call(node.description)
    if d:
        o["DESCRIPTION"] = str(d)
    if node.type:
        o["TYPE"] = node.type
        if node.readable:
            v = node.value()
            if v is not None:
                o["VALUE"] = [_json_value(node.type, v)]
        if node.range is not None and node.type in ("f", "i"):
            o["RANGE"] = [{"MIN": node.range[0], "MAX": node.range[1]}]
        elif node.vals is not None:
            vals = _call(node.vals)
            if vals:
                o["RANGE"] = [{"VALS": list(vals)}]
        if node.unit:
            o["UNIT"] = [node.unit]
    return o


def describe(node, contents=True):
    path = node.path()
    o = _own(node, path)
    if not node.type and contents:
        o["CONTENTS"] = dict((n.name, describe(n) if not n.on_demand else dict(_own(n, n.path()), CONTENTS={}))
                             for n in list(node.children.values()))
    return o


def json_pieces(node, only_contents=False):
    """describe(node) as JSON text, in small pieces, so that a large tree can be written over several ticks."""
    def dumps(o):
        return json.dumps(o, separators=(",", ":"))

    base = node.path()
    base = "" if base == "/" else base
    if only_contents:
        yield '{"CONTENTS":{'
    else:
        text = dumps(_own(node, base or "/"))
        if node.type:
            yield text
            return
        yield text[:-1] + ',"CONTENTS":{'
    stack = [(base, iter(list(node.children.values())))]
    first = True
    while stack:
        path, nodes = stack[-1]
        n = next(nodes, None)
        if n is None:
            stack.pop()
            yield "}}"
            first = False
            continue
        here = path + "/" + n.name
        text = ("" if first else ",") + dumps(n.name) + ":" + dumps(_own(n, here))
        first = False
        if n.type:
            yield text
        elif n.on_demand:
            yield text[:-1] + ',"CONTENTS":{}}'
        else:
            yield text[:-1] + ',"CONTENTS":{'
            stack.append((here, iter(list(n.children.values()))))
            first = True


def attribute(node, name):
    """The one-attribute answer ({"VALUE": [...]}), or None when the node has no such attribute."""
    name = name.upper()
    o = describe(node, name == "CONTENTS")
    if name in o:
        return {name: o[name]}
    return None
