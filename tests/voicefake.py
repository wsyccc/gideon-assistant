# -*- coding: utf-8 -*-
"""Fake NAS shared by the voice tests: "ssh nas <script>" runs under the local sh. The NAS directory in the config must point at a temp dir first."""
import subprocess


def local_nas(argv, **kw):
    assert argv[0] == "ssh" and argv[-2] == "nas"
    assert "/volume1" not in argv[-1], "a real NAS path in a test script: point cfg['profiles']['dir'] at a temp dir"
    return subprocess.run(["/bin/sh", "-c", argv[-1]], env={"PATH": "/usr/bin:/bin:/sbin:/usr/sbin"}, **kw)
