# -*- coding: utf-8 -*-
"""Self-hosted Bark server (services/bark_server): start a real instance in a temp dir and verify it boots,
the private prefix is enforced, and device registration is persisted.
No APNs calls (that would push to a real phone). Skipped when node is not installed."""
from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]
SRV = ROOT / "services" / "bark_server" / "src" / "server.js"


def _node():
    hits = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")))
    return shutil.which("node") or (hits[-1] if hits else None)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def server(tmp_path):
    node = _node()
    if not node:
        pytest.skip("node not installed on this host")
    port = _free_port()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", BARK_DATA_DIR=str(tmp_path / "data"),
               BARK_PATH_PREFIX="testprefix123")
    p = subprocess.Popen([node, str(SRV)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/testprefix123/ping", timeout=1)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    yield base, tmp_path
    p.terminate()
    p.wait(timeout=5)


def test_bark_server_private_prefix_and_register(server):
    # Fails if the private prefix is not enforced (anyone could push to the owner's phone)
    # or device registration is not persisted (pushes would break after a restart).
    base, tmp = server
    ok = json.load(urllib.request.urlopen(base + "/testprefix123/ping", timeout=3))
    assert ok["code"] == 200
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(base + "/ping", timeout=3)              # no prefix -> rejected
    r = json.load(urllib.request.urlopen(base + "/testprefix123/register?devicetoken=" + "a" * 64, timeout=3))
    assert r["code"] == 200 and r["data"]["key"]
    assert (tmp / "data" / "devices.json").exists()


def test_bark_server_registered_as_pm2_on_server():
    sv = {s.id: s for s in D.load_services(ROOT)}["bark-server"]
    assert sv.kind == "pm2" and sv.host == "server" and sv.script == "services/bark_server/src/server.js"


def test_pm2_status_detects_wrong_code_path():
    sv = {s.id: s for s in D.load_services(ROOT)}["bark-server"]
    good = [{"name": "bark-server", "pm2_env": {"status": "online", "pm_exec_path": str(ROOT / sv.script)}}]
    assert D.pm2_status(sv, ROOT, good) == ""
    old = [{"name": "bark-server", "pm2_env": {"status": "online",
                                               "pm_exec_path": "/home/alex/services/bark_notification/src/server.js"}}]
    assert "expected repo's" in D.pm2_status(sv, ROOT, old)
    assert "not in pm2" in D.pm2_status(sv, ROOT, [])
