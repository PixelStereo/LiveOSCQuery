"""Optional settings, in OSCQueryRemote.json beside the script's folder so that an update of the folder keeps them."""
import ipaddress
import json
import os
import socket

DEFAULTS = {
    "name": "",               # announced name; empty: "Live <computer>"
    "osc_port": 9100,
    "http_port": 9101,
    "network": "all",         # "all", or "local": this computer only
    "password": "",           # asked to other computers; empty: none
    "trusted_addresses": [],  # IP addresses that do not need the password
    "allowed_origins": [],    # web pages of other machines, e.g. "http://studio.lan:8080"
    "echo": True,             # false: a WebSocket client does not get its own writes back
    "object_model": True,     # serves /lom
    "persistent_ids": False,  # stores the ids of /tracks_by_id in the Live set
}


def _origin(v):
    return isinstance(v, str) and v.lower().startswith(("http://", "https://"))


def _ip(v):
    try:
        return isinstance(v, str) and str(ipaddress.IPv4Address(v)) == v
    except ValueError:
        return False


def _port(v):
    return type(v) is int and 1024 <= v <= 65535


_VALID = {
    "name": lambda v: isinstance(v, str) and len(v.encode("utf-8")) <= 63,
    "osc_port": _port,
    "http_port": _port,
    "network": lambda v: v in ("all", "local"),
    "password": lambda v: isinstance(v, str),
    "trusted_addresses": lambda v: isinstance(v, list) and all(_ip(a) for a in v),
    "allowed_origins": lambda v: isinstance(v, list) and all(_origin(o) for o in v),
}


def default_path():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "OSCQueryRemote.json")


def load(path=None, log=lambda m: None):
    """The settings of the file over the defaults. A faulty key is logged and keeps its default; but when what limits
    access cannot be read, only this computer has access."""
    out = dict(DEFAULTS)
    try:
        with open(path or default_path(), encoding="utf-8") as f:
            given = json.load(f)
        if not isinstance(given, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        given = {}
    except (OSError, ValueError) as e:
        log("settings ignored, access limited to this computer: %s" % e)
        given = {"network": "local"}
    closed = False
    for key, value in given.items():
        valid = _VALID.get(key, lambda v: isinstance(v, bool))
        if key not in DEFAULTS:
            log("settings: unknown key %r" % key)
        elif not valid(value) and key in ("network", "password"):
            log("settings: %s is not valid, access limited to this computer" % key)
            closed = True
        elif not valid(value):
            log("settings: %s cannot be %r, default used" % (key, value))
        else:
            out[key] = value
    if closed:
        out["network"] = "local"
    if not out["name"]:
        out["name"] = "Live %s" % socket.gethostname().split(".")[0]
    return out
