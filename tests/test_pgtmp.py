"""When pgtmp uses docker, teardown must also remove the anonymous volume. Does not start a real container."""
import subprocess

from tests import pgtmp


def test_docker_stop_removes_anonymous_volume(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(list(argv)))
    c = pgtmp.Cluster.__new__(pgtmp.Cluster)
    c.bin, c.dir, c.ctr = None, "", "gideon-test-pg-x"
    c.stop()
    assert calls == [["docker", "rm", "-f", "-v", "gideon-test-pg-x"]]
