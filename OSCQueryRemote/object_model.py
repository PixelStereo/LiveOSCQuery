"""/lom: Live's object model as Live's own Python classes describe it, for what the main tree does not name.

/lom/song and /lom/application are browsed one level at a time: an answer gives the values of an object and the
names of the objects under it, never the whole model at once. Nodes are made when asked for and hold nothing.
An object that belongs elsewhere is given as its address, a string.
"""
import json
import re

from .tree import Node

HIDDEN = {"canonical_parent"}
PLAIN = ((bool, "T"), (int, "i"), (float, "f"), (str, "s"))
ARGUMENTS = {"bool": "T", "int": "i", "float": "f", "str": "s"}
_classes = {}


def _type(value):
    return next((t for c, t in PLAIN if isinstance(value, c)), None)


def _members(obj):
    """name -> (is a property, can be written, docstring)."""
    cls = type(obj)
    if cls not in _classes:
        found = {}
        for name in dir(cls):
            if name.startswith("_") or name.endswith("_listener") or name in HIDDEN:
                continue
            member = getattr(cls, name, None)
            if isinstance(member, property):
                found[name] = (True, member.fset is not None, member.__doc__)
            elif callable(member) and not isinstance(member, type):
                found[name] = (False, False, member.__doc__)
        _classes[cls] = found
    return _classes[cls]


def signature(doc):
    """The arguments of a method, from the first line Boost.Python writes in its docstring:
    "fire( (ClipSlot)self [, (float)record_length [, ...]]) -> None". Returns ([(type, name)], number of optional
    ones), or None when it cannot be told."""
    line = next((ln for ln in (doc or "").splitlines() if ln.strip()), "")
    if "->" not in line or "(" not in line:
        return None
    inside = line.split("(", 1)[1].rsplit("->", 1)[0]
    required = inside.split("[", 1)[0]
    find = re.compile(r"\((\w+)\)\s*(\w+)").findall
    everything, needed = find(inside), find(required)
    if not everything:
        return None
    return everything[1:], len(everything) - max(1, len(needed))


class ObjectModel(object):
    def __init__(self, roots):
        self.roots = roots  # name -> a function giving the object

    def node(self):
        root = Node("lom", description="Live's object model, one level per request", on_demand=True, key=("lom",))
        for name, get in self.roots.items():
            root.add(ObjectNode(self, name, get()))
        return root

    # -- objects <-> addresses -----------------------------------------------------------------------------------
    def address(self, obj):
        """The path of a Live object, found from its parents; "" when it has none."""
        parts = []
        for _ in range(32):
            for name, get in self.roots.items():
                if obj == get():
                    return "/lom/" + "/".join([name] + parts[::-1])
            parent = getattr(obj, "canonical_parent", None)
            place = self._place(parent, obj) if parent is not None else None
            if place is None:
                return ""
            parts.append(place)
            obj = parent
        return ""

    @staticmethod
    def _place(parent, obj):
        for name, (is_property, writable, _d) in _members(parent).items():
            if not is_property or writable:
                continue
            try:
                value = getattr(parent, name)
                if is_object(value):
                    if value == obj:
                        return name
                elif is_list(value):
                    for i, item in enumerate(value):
                        if type(item) is type(obj) and item == obj:
                            return "%s/%d" % (name, i)
            except Exception:
                continue
        return None

    def object_at(self, path):
        parts = [p for p in path.split("/") if p]
        if len(parts) < 2 or parts[0] != "lom" or parts[1] not in self.roots:
            raise ValueError("not the address of a Live object: %s" % path)
        obj = self.roots[parts[1]]()
        for part in parts[2:]:
            if part.isdigit():
                obj = obj[int(part)]
            elif part in _members(obj):
                obj = getattr(obj, part)
            else:
                raise ValueError("not the address of a Live object: %s" % path)
        if not is_object(obj):
            raise ValueError("not a Live object: %s" % path)
        return obj


def is_object(value):
    return value is not None and hasattr(value, "canonical_parent")


def is_list(value):
    return not isinstance(value, (str, bytes)) and hasattr(value, "__len__") and hasattr(value, "__getitem__")


class ObjectNode(Node):
    def __init__(self, model, name, obj):
        Node.__init__(self, name, on_demand=True, description=lambda: getattr(obj, "name", None) or type(obj).__name__)
        self.model, self.obj = model, obj

    @property
    def children(self):
        found = ((name, self.child(name)) for name in _members(self.obj))
        return dict((name, node) for name, node in found if node is not None)

    def child(self, name):
        member = _members(self.obj).get(name)
        if member is None:
            return None
        is_property, writable, doc = member
        try:
            node = self._property(name, writable) if is_property else self._function(name, doc)
        except Exception:  # Live refuses some properties on some objects
            return None
        if node is not None:
            node.parent = self
        return node

    def _property(self, name, writable):
        obj, model = self.obj, self.model
        value = getattr(obj, name)

        def leaf(type, get, set_):
            return Node(name, type, get, set_ if writable else None, sources=lambda: [(obj, name)])

        type_ = _type(value)
        if type_:
            return leaf(type_, lambda: getattr(obj, name), lambda v: setattr(obj, name, v))
        if value is None or is_object(value):
            # what can be assigned is a choice among objects that live elsewhere, never a part of this one
            if value is not None and not writable and getattr(value, "canonical_parent", None) == obj:
                return ObjectNode(model, name, value)

            def get():
                target = getattr(obj, name)
                return "" if target is None else model.address(target)
            return leaf("s", get, lambda path: setattr(obj, name, model.object_at(path) if path else None))
        if is_list(value):
            items = list(value)
            if items and all(is_object(i) for i in items) and items[0].canonical_parent == obj:
                return ListNode(model, name, obj)
            if items and all(is_object(i) for i in items):
                return Node(name, "s", lambda: json.dumps([model.address(i) for i in getattr(obj, name)]),
                            sources=lambda: [(obj, name)])
            if all(_type(i) for i in items):
                return Node(name, "s", lambda: json.dumps(list(getattr(obj, name))), sources=lambda: [(obj, name)])
            return None
        if hasattr(value, "display_name"):
            return Node(name, "s", lambda: getattr(obj, name).display_name, sources=lambda: [(obj, name)])
        return None

    def _function(self, name, doc):
        call = getattr(self.obj, name)
        arguments = signature(doc)
        if arguments is None:
            return Node(name, "N", set=lambda _v: call())
        arguments, optional = arguments
        if not arguments:
            return Node(name, "N", set=lambda _v: call())
        types = [ARGUMENTS.get(t) for t, _n in arguments]
        # an argument that is neither plain nor an object has no OSC form; at the end and optional, it is left out
        objects = [t is None and _n_type[0].isupper() for t, (_n_type, _n) in zip(types, arguments)]
        known = next((i for i, t in enumerate(types) if t is None and not objects[i]), len(types))
        if known < len(types) - optional:
            return None
        optional -= len(types) - known
        types = "".join(t or "s" for t in types[:known])
        if not types:
            return Node(name, "N", set=lambda _v: call())

        def run(values):
            values = values if isinstance(values, list) else [values]
            call(*[self.model.object_at(v) if objects[i] else v for i, v in enumerate(values)])

        names = ", ".join("%s (%s)" % (n, t) for t, n in arguments[:known])
        return Node(name, types, set=run, description=names, optional=optional)


class ListNode(Node):
    def __init__(self, model, name, owner):
        Node.__init__(self, name, on_demand=True)
        self.model, self.owner = model, owner

    @property
    def children(self):
        return dict((str(i), self._item(i, o)) for i, o in enumerate(getattr(self.owner, self.name)))

    def child(self, name):
        try:
            return self._item(int(name), getattr(self.owner, self.name)[int(name)]) if name.isdigit() else None
        except Exception:
            return None

    def _item(self, i, obj):
        node = ObjectNode(self.model, str(i), obj)
        node.parent = self
        return node
