"""Following values: Live's own listeners where Live has them, polling where it does not."""
import time


class Watch(object):
    """One followed address, whatever the number of clients that listen to it."""

    def __init__(self, path, node, dirty):
        self.path = path
        self.node = node
        self.clients = set()
        self.live = False      # True: Live tells when the value changes, polling is only a safety net
        self._dirty = dirty    # the set of the watches to read again
        self._bound = []       # (remove function, callback)
        self._sources = None
        self.bind()

    def _changed(self):
        # called by Live in the middle of its own work: note it and leave
        self._dirty.add(self)

    def _current_sources(self):
        if self.node.sources is None:
            return None
        try:
            return list(self.node.sources())
        except Exception:
            return None

    def bind(self):
        """(Re)attaches to Live's listeners when the objects behind the value are not the same any more."""
        sources = self._current_sources()
        if sources is not None and sources == self._sources:
            return
        self.unbind()
        self._sources = sources
        self.live = sources is not None
        for obj, name in sources or ():
            callback = lambda: self._changed()  # one distinct function per listener
            try:
                getattr(obj, "add_%s_listener" % name)(callback)
                self._bound.append((getattr(obj, "remove_%s_listener" % name), callback))
            except Exception:
                self.live = False

    def unbind(self):
        bound, self._bound, self._sources = self._bound, [], None
        for remove, callback in bound:
            try:
                remove(callback)
            except Exception:  # the object is gone, its listeners with it
                pass


class Ring(object):
    """Visits items in turn, a round at most every `period` seconds, never past a deadline."""

    def __init__(self, period):
        self.period = period
        self._items = iter(())
        self._next = 0.0

    def run(self, items, visit, deadline):
        while True:
            item = next(self._items, None)
            if item is None:
                now = time.monotonic()
                if now < self._next:
                    return
                self._next = now + self.period
                round_ = items()
                if not round_:
                    return
                self._items = iter(round_)
                continue
            visit(item)
            if time.monotonic() >= deadline:
                return
