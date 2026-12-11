# -*- coding: utf-8 -*-
"""Runs on the HA host (swscan remote inventory): read-only list of core / OS / supervisor / add-on versions
(the supervisor API includes version_latest) and HACS custom integration versions (/config/custom_components/*/manifest.json).
The token is read only inside this process and never printed; only GETs four fixed paths, takes no arbitrary arguments,
changes nothing. Prints JSON on the last line. Python 3.8 compatible, stdlib only."""
import glob
import json
import os
import urllib.request

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"


def get(path, token):
    req = urllib.request.Request("http://supervisor" + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)["data"]


def main():
    out = {"core": None, "os": None, "supervisor": None, "addons": [], "custom": [], "errors": []}
    try:
        token = open(TOKEN_FILE).read().strip()
    except OSError as e:
        return {"error": "cannot read token: %s" % e}
    for key, path in (("core", "/core/info"), ("os", "/os/info"), ("supervisor", "/supervisor/info")):
        try:
            d = get(path, token)
            out[key] = {"version": d.get("version"), "latest": d.get("version_latest"), "update": bool(d.get("update_available"))}
        except (OSError, ValueError, KeyError, TypeError) as e:
            out["errors"].append("%s: %s" % (path, e))
    try:
        for a in get("/addons", token)["addons"]:
            out["addons"].append({"slug": a.get("slug"), "name": a.get("name"), "version": a.get("version"),
                                  "latest": a.get("version_latest"), "update": bool(a.get("update_available"))})
    except (OSError, ValueError, KeyError, TypeError) as e:
        out["errors"].append("/addons: %s" % e)
    for f in sorted(glob.glob("/config/custom_components/*/manifest.json")):
        try:
            out["custom"].append({"name": os.path.basename(os.path.dirname(f)), "version": str(json.load(open(f)).get("version", ""))})
        except (OSError, ValueError, KeyError, TypeError) as e:
            out["errors"].append("%s: %s" % (f, e))
    return out


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False))
