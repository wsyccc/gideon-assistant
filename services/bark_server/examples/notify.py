#!/usr/bin/env python3
"""Minimal example of pushing a Bark notification to a phone (zero dependencies, stdlib only).

Usage:
    1. Set BASE / DEVICE_KEY below to your own (copy from the iOS Bark app home screen).
    2. python3 notify.py            # send one test notification
    3. Or from your own script:  from notify import bark; bark("content", title="title")
"""
import json
import urllib.request

# ==== set these to your own ====
# BASE = domain + private prefix (the server address you entered in the app)
BASE = "https://your-domain/<BARK_PATH_PREFIX>"
# DEVICE_KEY = the key shown on the app home screen
DEVICE_KEY = "paste-the-device_key-from-the-app-here"


def bark(body, title=None, subtitle=None, **params):
    """Push one notification.

    Common params:
      title / subtitle / body   title / subtitle / body text
      sound   ringtone, e.g. "minuet", "alarm", "bell" (without .caf)
      group   group name; notifications in a group collapse together, e.g. "monitoring"
      url     link opened when the notification is tapped
      icon    image URL for a custom icon on the left
      level   "active" (default) / "timeSensitive" (rings even in Focus mode) / "passive" (silently queued)
      badge   app badge number
      copy    content copied on long-press
      isArchive  "1" saves to history
      id      the same id replaces an existing notification instead of adding one
    """
    payload = {"device_key": DEVICE_KEY, "body": str(body)}
    if title:
        payload["title"] = title
    if subtitle:
        payload["subtitle"] = subtitle
    payload.update(params)

    req = urllib.request.Request(
        f"{BASE}/push",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


if __name__ == "__main__":
    result = bark(
        "Script finished ✅",
        title="Task notification",
        group="my-scripts",
        sound="minuet",
    )
    print(result)  # on success returns {'code': 200, 'message': 'success', ...}
