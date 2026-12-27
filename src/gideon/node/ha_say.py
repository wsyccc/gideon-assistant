# -*- coding: utf-8 -*-
"""Runs on the HA host (hassio@HA, python3 from the ssh add-on): make the given speakers say one Chinese sentence.
Default voice is Azure Xiaoxiao with a warm, friendly style; cloned voice and replay are optional.

Args: {"entities": ["media_player.xxx", ...], "message": "text to speak", "voice": {...} (optional), "local": {...} (optional),
       "voice_id": "elsa" (optional), "op": "replay" (optional)}
Cloned-voice audio synthesized by the connector (base64 WAV) arrives in GIDEON_BUNDLE (stdin, not argv).
- With voice (all fields come from config/sayroom.toml [voice], never secrets): read the Azure speech key from
  /config/secrets.yaml on this host -> issueToken -> POST SSML (mstts:express-as style / styledegree + prosody pitch / rate)
  -> write the mp3 to /config/www/<dir>/ (random file name) -> media_player.play_media (url = HA /local/..., type music).
  The key lives only in this process's memory: never printed, never in output or argv; errors carry only the step name +
  HTTP code / exception type. Any Azure step failing (speakers have received nothing yet) -> fall back to
  tts.speak (tts.microsoft_text_to_speech, HA's built-in Microsoft TTS, no speaking style), noted via engine / azure_error.
- Without voice: tts.speak (tts.microsoft_text_to_speech) directly.
- With local (config/sayroom.toml [local]): cloned-voice audio and the replay copy stay in this host's private directory
  (700 / 600, never /config/www); speakers get the URL of a small per-use temporary server (bound to the home LAN address,
  random file name, only the allow subnet, deny entries and requests with reverse-proxy headers refused, exits on its own
  after playback so the URL dies). A speaker that never fetched the audio does not count as played. If the server cannot
  start -> fall back to Xiaoxiao (engine / clone_error). Each speaker keeps its latest item for replay_s seconds;
  op=replay plays that audio again without re-synthesis; deleted when due.
File cleanup: before writing a new file, delete this script's own old files in the directory (older than delete_after_s or
beyond the newest keep_files); each new file also gets a detached `sleep N; rm` delayed delete (/local is unauthenticated
and reachable from outside via ha.home.example, hence random names and short lifetime).
Out of scope: arbitrary services / URLs / paths. The only write calls are POST /services/tts/speak (fixed
tts.microsoft_text_to_speech) or /services/media_player/play_media (media_content_id is always the URL of the file just
written or the temporary server just started). Speakers run in parallel; after the call, poll state for up to ~12 s as
readback: playing / buffering or a changed content id = played=True. Per speaker call = ok / rejected (HA refused, not
played) / unknown (timeout / disconnect, may have played). Prints JSON on the last line, never the token / key.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape, quoteattr

GIDEON_BUNDLE = {}  # gideon:bundle
TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
SECRETS_FILE = "/config/secrets.yaml"
BASE = "http://supervisor/core/api"
TTS_ENTITY = "tts.microsoft_text_to_speech"
PRIVATE_DIR = "/tmp/gideon_say"                 # private dir of the add-on container: not readable from the HA web / outside
SPEAKER_RE = re.compile(r"^media_player\.[a-z0-9_]+$")
LAST_RE = re.compile(r"^last_(media_player\.[a-z0-9_]+)\.[0-9a-f]+\.json$")
AUDIO_GRACE = 150                               # private audio outlives the replay window by this (covers one temp server lifetime)
MAX_CHARS = 200
POLL_SECONDS = 12
PLAYING = ("playing", "buffering")
STOPPED = ("idle", "off", "paused", "standby")      # if the speaker was playing, only a real stop counts as a new start (not unavailable / unknown)
FILE_RE = re.compile(r"^s_[0-9a-f]{32}\.mp3$")      # only clean up files this script named

# whitelist for voice fields (they go into SSML / URL / path, so no arbitrary characters)
VOICE_RULES = {
    "name": re.compile(r"^[a-z]{2}-[A-Z]{2}-[A-Za-z]+Neural$"),
    "lang": re.compile(r"^[a-z]{2}-[A-Z]{2}$"),
    "style": re.compile(r"^[a-z-]{1,30}$"),
    "pitch": re.compile(r"^[+-]\d{1,2}%$"),
    "rate": re.compile(r"^[+-]\d{1,2}%$"),
    "region": re.compile(r"^[a-z0-9]{2,20}$"),
    "secret_key": re.compile(r"^[a-z0-9_]{1,40}$"),
    "output_format": re.compile(r"^[a-z0-9-]{5,60}$"),
    "dir": re.compile(r"^/config/www/[a-z0-9_]{1,30}$"),
    "url_base": re.compile(r"^http://[0-9.]{7,15}:\d{2,5}/local/[a-z0-9_]{1,30}/$"),
}

# Temporary audio server (a detached python): serves one file and exits when due. The parent binds the listening socket and passes it down (port known at once).
SERVE_SRC = r'''
import http.server, ipaddress, os, re, socket, sys, threading, time

def serve(sock, path, name, ttl, allow, deny):
    net = ipaddress.ip_network(allow)
    got, lock = [], threading.Lock()             # byte ranges sent completely

    def sent(start, end, size):
        """Record a range; fetched only once the ranges cover the whole file (probing just the head / tail does not count)."""
        with lock:
            got.append((start, end))
            reach = 0
            for s, e in sorted(got):
                if s > reach:
                    break
                reach = max(reach, e + 1)
            return reach >= size

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 20

        def log_message(self, *a):
            pass

        def reply(self, head):
            ip = self.client_address[0]
            if ipaddress.ip_address(ip) not in net or ip in deny or self.headers.get("X-Forwarded-For"):
                return self.send_error(403)
            if self.path != "/" + name:
                return self.send_error(404)
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self.send_error(404)
            size, start, end = len(data), 0, len(data) - 1
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), end) if m.group(2) else end
                else:
                    start = max(size - int(m.group(2)), 0)
                if start > end:
                    return self.send_error(416)
                self.send_response(206)
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            else:
                self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if name.endswith(".wav") else "audio/mpeg")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(data[start:end + 1])       # record after sending; a broken transfer raises and leaves no marker
                self.wfile.flush()
                if sent(start, end, size):
                    with open(os.path.join(os.path.dirname(path), name + ".fetched"), "w") as fh:
                        fh.write(ip)

        def do_GET(self):
            self.reply(False)

        def do_HEAD(self):
            self.reply(True)

    httpd = http.server.ThreadingHTTPServer(sock.getsockname(), H, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(ttl)
    httpd.shutdown()
    httpd.server_close()

if __name__ == "__main__":
    fd, path, name, ttl, allow, deny = sys.argv[1:7]
    serve(socket.socket(fileno=int(fd)), path, name, float(ttl), allow, set(filter(None, deny.split(","))))
'''


class AzureError(Exception):
    """The Azure path failed (speakers have received nothing yet); message is step name + HTTP code / exception type only, never the key."""


def _req(path, data=None, timeout=30):
    with open(TOKEN_FILE) as fh:
        token = fh.read().strip()
    headers = {"Authorization": "Bearer " + token}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _http(url, body, headers, timeout=20):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check_voice(v):
    """-> problem description; None = valid."""
    if not isinstance(v, dict):
        return "voice must be an object"
    for k, rx in VOICE_RULES.items():
        if not isinstance(v.get(k), str) or not rx.match(v[k]):
            return "invalid voice.%s" % k
    if v["dir"].rsplit("/", 1)[1] != v["url_base"].rstrip("/").rsplit("/", 1)[1]:
        return "voice.dir does not match the url_base directory"
    d = v.get("styledegree")
    if isinstance(d, bool) or not isinstance(d, (int, float)) or not 0.01 <= d <= 2:
        return "voice.styledegree must be a number 0.01-2"
    for k, lo in (("keep_files", 1), ("delete_after_s", 60)):     # deleting too soon -> speaker hasn't fetched the file yet
        if isinstance(v.get(k), bool) or not isinstance(v.get(k), int) or not lo <= v[k] <= 3600:
            return "invalid voice.%s" % k
    return None


def check_local(c):
    """→ problem description; None = valid. Bind private addresses only; allow must be a private subnet."""
    if not isinstance(c, dict):
        return "local must be an object"
    try:
        host, net = ipaddress.ip_address(c["host"]), ipaddress.ip_network(c["allow"])
        for x in c.get("deny") or []:
            ipaddress.ip_address(x)
    except (KeyError, TypeError, ValueError):
        return "local.host / allow / deny are not valid addresses"
    if not (host.version == 4 and host.is_private and net.is_private and net.prefixlen >= 16 and host in net):
        return "local.host must be inside a private IPv4 allow subnet"
    r = c.get("replay_s")
    if isinstance(r, bool) or not isinstance(r, int) or not 60 <= r <= 900:
        return "local.replay_s must be 60-900 seconds"
    return None


def ssml(text, v):
    return ("<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' "
            "xmlns:mstts='https://www.w3.org/2001/mstts' xml:lang=%s>"
            "<voice name=%s><mstts:express-as style=%s styledegree=%s>"
            "<prosody pitch=%s rate=%s>%s</prosody></mstts:express-as></voice></speak>") % (
        quoteattr(v["lang"]), quoteattr(v["name"]), quoteattr(v["style"]), quoteattr("%g" % v["styledegree"]),
        quoteattr(v["pitch"]), quoteattr(v["rate"]), escape(text))


def read_key(name, path=SECRETS_FILE):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^%s\s*:\s*(.+?)\s*$" % re.escape(name), line)
            if m:
                return m.group(1).strip("'\"")
    raise AzureError("%s not in secrets" % name)


def synthesize(text, v, http=_http, key_path=SECRETS_FILE):
    """-> mp3 bytes. Raises AzureError on failure (step + HTTP code / exception type only)."""
    try:
        key = read_key(v["secret_key"], key_path)
    except AzureError:
        raise
    except Exception as e:
        raise AzureError("reading key failed %s" % type(e).__name__) from None
    sts = "https://%s.api.cognitive.microsoft.com/sts/v1.0/issueToken" % v["region"]
    try:
        tok = http(sts, b"", {"Ocp-Apim-Subscription-Key": key, "Content-Length": "0"}).decode()
    except urllib.error.HTTPError as e:
        raise AzureError("issueToken HTTP %s" % e.code) from None
    except Exception as e:
        raise AzureError("issueToken %s" % type(e).__name__) from None
    url = "https://%s.tts.speech.microsoft.com/cognitiveservices/v1" % v["region"]
    headers = {"Authorization": "Bearer " + tok, "Content-Type": "application/ssml+xml",
               "X-Microsoft-OutputFormat": v["output_format"], "User-Agent": "gideon-say"}
    try:
        audio = http(url, ssml(text, v).encode("utf-8"), headers, 30)
    except urllib.error.HTTPError as e:
        raise AzureError("tts HTTP %s" % e.code) from None
    except Exception as e:
        raise AzureError("tts %s" % type(e).__name__) from None
    if len(audio) < 1000:
        raise AzureError("tts response too short (%d bytes)" % len(audio))
    return audio


MIN_AGE = 120        # count-based cleanup skips files this new (speaker may not have fetched it / still playing)


def prune(d, keep, max_age, now=None):
    """Delete this script's old files: older than max_age s, or beyond the newest keep and older than MIN_AGE s. -> number deleted."""
    now = time.time() if now is None else now
    try:
        names = [n for n in os.listdir(d) if FILE_RE.match(n)]
    except OSError:
        return 0
    stamped = []
    for n in names:
        try:
            stamped.append((os.path.getmtime(os.path.join(d, n)), n))
        except OSError:                # already removed by a delayed delete / another announce: skip
            pass
    files = sorted(stamped, reverse=True)
    gone = 0
    for i, (mt, n) in enumerate(files):
        if now - mt > max_age or (i >= keep and now - mt > MIN_AGE):
            try:
                os.remove(os.path.join(d, n))
                gone += 1
            except OSError:
                pass
    return gone


def schedule_delete(path, after, popen=subprocess.Popen):
    """Delayed delete detached from the ssh session (path is a name generated here, passed as "$2", never spliced into the command)."""
    popen(["sh", "-c", 'sleep "$1"; rm -f -- "$2"', "gideon-tts-rm", str(int(after)), path],
          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def make_audio(text, v, http=_http, key_path=SECRETS_FILE, popen=subprocess.Popen):
    """Azure synthesis -> clean old files -> write random-named file -> schedule delayed delete. -> (url, path). Raises AzureError on failure."""
    audio = synthesize(text, v, http, key_path)
    prune(v["dir"], v["keep_files"] - 1, v["delete_after_s"])
    name = "s_%s.mp3" % secrets.token_hex(16)
    path = os.path.join(v["dir"], name)
    try:
        with open(path, "wb") as fh:
            fh.write(audio)
    except OSError as e:
        try:
            os.remove(path)            # don't leave a half-written file (disk full) in the public directory
        except OSError:
            pass
        raise AzureError("write file failed %s" % type(e).__name__) from None
    try:
        schedule_delete(path, v["delete_after_s"], popen)
    except Exception as e:  # delayed delete failed to start: public file must not linger -> delete it, fall back to tts.speak
        try:
            os.remove(path)
        except OSError:
            pass
        raise AzureError("delayed delete failed to start %s" % type(e).__name__) from None
    return v["url_base"] + name, path


# ---------------------------------------------------------------- audio only the home network can fetch

def _is_own_dir():
    """Read / delete inside it only if it is our own real directory (not a symlink, not someone else's)."""
    try:
        st = os.lstat(PRIVATE_DIR)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def private_dir():
    os.makedirs(PRIVATE_DIR, mode=0o700, exist_ok=True)
    if not _is_own_dir():
        raise OSError("private directory is not our own")
    os.chmod(PRIVATE_DIR, 0o700)
    return PRIVATE_DIR


def _write_private(path, data):
    tmp = "%s.%s.part" % (path, secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:                   # write / rename failed: leave no half file holding the words or audio
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def prune_private(max_age, now=None):
    """Delete expired audio / records / fetch markers."""
    now = time.time() if now is None else now
    if not _is_own_dir():
        return
    try:
        names = os.listdir(PRIVATE_DIR)
    except OSError:
        return
    for n in names:
        p = os.path.join(PRIVATE_DIR, n)
        try:
            if now - os.path.getmtime(p) > max_age:
                os.remove(p)
        except OSError:
            pass


def store_audio(data, ext, keep_s, popen=subprocess.Popen):
    """→ path in the private directory. Kept AUDIO_GRACE seconds beyond the record (a late replay must still fetch it); if the delayed delete cannot start, keep nothing and raise OSError."""
    path = os.path.join(private_dir(), "a_%s.%s" % (secrets.token_hex(16), ext))
    _write_private(path, data)
    _delete_later(path, keep_s + AUDIO_GRACE, popen)
    return path


def _delete_later(path, after, popen):
    try:
        schedule_delete(path, after, popen)
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise OSError("delayed delete failed to start") from None


def duration_s(path):
    try:
        if path.endswith(".wav"):
            with wave.open(path, "rb") as w:
                return w.getnframes() / float(w.getframerate())
        return os.path.getsize(path) / 12000.0          # Azure 96kbps mp3
    except Exception:
        return 60.0


def publish(path, local, popen=subprocess.Popen):
    """Give this audio a temporary URL → (url, fetch marker). The server exits after duration + 30 s (30-120 s) and the URL dies."""
    name = "%s.%s" % (secrets.token_hex(16), path.rsplit(".", 1)[1])
    ttl = int(min(max(duration_s(path) + 30, 30), 120))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((local["host"], 0))
        sock.listen(8)
        port = sock.getsockname()[1]
        popen([sys.executable or "python3", "-c", SERVE_SRC, str(sock.fileno()), path, name, str(ttl),
               local["allow"], ",".join(local.get("deny") or [])], pass_fds=(sock.fileno(),),
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    finally:
        sock.close()
    url = "http://%s:%d/%s" % (local["host"], port, name)
    return url, os.path.join(os.path.dirname(path), name + ".fetched")


def probe(url):
    """HEAD before playing: if the server is not up, do not send the speaker to it (HEAD is not a fetch). Raise OSError."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(15):
        try:
            with opener.open(urllib.request.Request(url, method="HEAD"), timeout=2):
                return
        except Exception:
            time.sleep(0.2)
    raise OSError("temporary audio server did not start")


def _snap(req, entity, timeout=10):
    s = req("/states/" + entity, None, timeout)
    return s.get("state"), (s.get("attributes") or {}).get("media_content_id")


def say_one(entity, message, req=_req, sleep=time.sleep, clock=time.monotonic, url=None):
    out = {"entity_id": entity, "call": "unknown", "states": [], "played": False}
    if url:
        path, data = "/services/media_player/play_media", {
            "entity_id": entity, "media_content_id": url, "media_content_type": "music"}
    else:
        try:
            tts_st = (req("/states/" + TTS_ENTITY, None, 5) or {}).get("state")
        except urllib.error.HTTPError as e:
            out["call"] = "rejected"
            out["error"] = "TTS entity unavailable HTTP %s" % e.code
            return out
        except Exception as e:
            out["call"] = "rejected"
            out["error"] = "reading TTS entity failed %s" % type(e).__name__
            return out
        if not tts_st or tts_st == "unavailable":
            out["call"] = "rejected"
            out["error"] = "TTS entity unavailable (%s)" % (tts_st or "empty")
            return out
        path, data = "/services/tts/speak", {
            "entity_id": TTS_ENTITY, "media_player_entity_id": entity, "message": message}
    try:
        before = _snap(req, entity, 5)
        out["before"] = before[0]
    except Exception:  # unreadable pre-play state does not block playback
        before = (None, None)
    try:
        req(path, data, 40)
        out["call"] = "ok"
        out["at"] = time.time()             # when HA accepted it: a later order replaces an earlier one on the same speaker; replay sorts by it
    except urllib.error.HTTPError as e:
        out["call"] = "rejected"
        out["error"] = "HTTP %s" % e.code
        return out
    except Exception as e:  # timeout / disconnect: request may have taken effect
        out["error"] = type(e).__name__
        return out
    before_known = before[0] in STOPPED or before[0] in PLAYING
    saw_stopped = before[0] in STOPPED
    deadline = clock() + POLL_SECONDS
    while clock() < deadline:
        try:
            st, cid = _snap(req, entity)
        except Exception:
            sleep(1)
            continue
        if not out["states"] or out["states"][-1] != st:
            out["states"].append(st)
        if st in STOPPED or (before[0] == "playing" and st == "buffering"):
            saw_stopped = True
        changed = bool(cid and ((url and cid == url) or (before_known and cid != before[1])))
        started = (st == "playing" if before[0] == "playing" else st in PLAYING) and saw_stopped
        if started or changed:
            out["played"] = True
            break
        sleep(0.5)
    return out


def prepare(entities, path, local, pub=None, check=None):
    """Start and probe a temporary server for every speaker before touching any → {speaker: (url, fetch marker)}. Raises if one fails, while the caller can still switch to Xiaoxiao."""
    served = {e: (pub or publish)(path, local) for e in entities}
    with ThreadPoolExecutor(max_workers=max(len(served), 1)) as ex:     # probe in parallel: the URL lifetime is already running
        list(ex.map(lambda v: (check or probe)(v[0]), served.values()))
    return served


def play_prepared(entity, message, served, say, sleep=time.sleep):
    """→ result of say_one; a speaker that never fetched the audio did not play it."""
    url, marker = served
    out = say(entity, message, url=url)
    fetched = os.path.exists(marker)
    for _ in range(16):
        if fetched or out.get("call") == "rejected":
            break
        sleep(0.5)
        fetched = os.path.exists(marker)
    out["fetched"] = fetched
    if out.get("played") and not fetched:
        out["played"] = False
        out["error"] = "speaker never fetched the audio"
    return out


def remember(results, rec, keep_s, popen=subprocess.Popen):
    """Record this item (one file per speaker: the old record's delayed delete cannot hit the new one; concurrent ones go by time). Only
    confirmed playback (played) is recorded, with that speaker's own `at`; failing to record does not affect this announcement."""
    try:
        for r in results:
            if not r.get("played"):
                continue
            path = os.path.join(private_dir(), "last_%s.%s.json" % (r["entity_id"], rec["id"]))
            mine = {**rec, "t": r.get("at") or rec["t"]}
            _write_private(path, json.dumps(mine, ensure_ascii=False).encode("utf-8"))
            _delete_later(path, keep_s, popen)
    except Exception:
        pass


def recall(entities, keep_s, now=None):
    """→ (speakers, record); None if nothing is still in the window. Empty entities = the latest item across all speakers.
    Each speaker only counts its own latest one (older ones are not dug up)."""
    now = time.time() if now is None else now
    if not _is_own_dir():
        return None
    newest = {}
    for n in os.listdir(PRIVATE_DIR):
        m = LAST_RE.match(n)
        if not m or (entities and m.group(1) not in entities):
            continue
        try:
            with open(os.path.join(PRIVATE_DIR, n), encoding="utf-8") as fh:
                rec = json.load(fh)
            if 0 <= now - rec["t"] <= keep_s and (m.group(1) not in newest or rec["t"] > newest[m.group(1)]["t"]):
                newest[m.group(1)] = rec
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if not newest:
        return None
    last = max(newest.values(), key=lambda r: r["t"])
    return sorted(e for e, r in newest.items() if r["id"] == last["id"]), last


def replay(p, say, pub=None, check=None):
    local = p["local"]
    prune_private(local["replay_s"] + AUDIO_GRACE)
    got = recall(p.get("entities") or [], local["replay_s"])
    if not got:
        return {"replay": "none", "results": []}
    targets, rec = got
    served, why = None, ""                      # play only the recorded audio, say so if missing; ⛔ no re-synthesis / other voice
    audio = os.path.join(PRIVATE_DIR, os.path.basename(rec.get("audio") or "-"))
    if not os.path.isfile(audio):
        why = "no recording was kept for that one"
    else:
        try:
            served = prepare(targets, audio, local, pub, check)
        except Exception as e:
            why = "temporary audio server %s" % type(e).__name__

    def one(e):
        if why:
            return {"entity_id": e, "call": "rejected", "played": False, "error": why}
        return play_prepared(e, rec["text"], served[e], say)
    with ThreadPoolExecutor(max_workers=len(targets)) as ex:
        results = list(ex.map(one, targets))
    for r in results:
        r.pop("at", None)                       # only for ordering replay records, not in the receipt
    return {"replay": "ok", "engine": rec.get("engine") or "", "text": rec["text"], "voice": rec.get("voice") or "",
            "speakers": targets, "results": results}


def main(make=make_audio, say=say_one, pub=None, check=None):
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    ents, msg, voice = p.get("entities") or [], p.get("message") or "", p.get("voice")
    local, again = p.get("local"), p.get("op") == "replay"
    if not (ents or again) or not all(isinstance(e, str) and SPEAKER_RE.match(e) for e in ents):
        return {"error": "entities must be a list of media_player.xxx"}
    if local is not None:
        bad = check_local(local)
        if bad:
            return {"error": bad}
    if again:
        return replay(p, say, pub, check) if local else {"error": "replay needs local"}
    if not isinstance(msg, str) or not msg.strip() or len(msg) > MAX_CHARS:
        return {"error": "message empty or longer than %d chars" % MAX_CHARS}
    if voice is not None:
        bad = check_voice(voice)
        if bad:
            return {"error": bad}
    out = {"engine": "tts_speak"}
    url, served, keep = None, None, None        # served = temp servers for private audio; keep = copy recorded for replay
    if local is not None:
        prune_private(local["replay_s"] + AUDIO_GRACE)
        if GIDEON_BUNDLE.get("wav"):            # cloned voice: used only if it can be placed and the server starts, else Xiaoxiao below
            try:
                keep = store_audio(base64.b64decode(GIDEON_BUNDLE["wav"], validate=True), "wav", local["replay_s"])
                served = prepare(ents, keep, local, pub, check)
                out["engine"] = "clone"
            except Exception as e:
                keep, served, out["clone_error"] = None, None, type(e).__name__
    if served is None and voice is not None:
        try:
            url, path = make(msg, voice)
            out["engine"] = "azure"
            if local is not None:               # private copy for replay; if it cannot be stored, replay says there is none
                try:
                    with open(path, "rb") as fh:
                        keep = store_audio(fh.read(), "mp3", local["replay_s"])
                except OSError:
                    keep = None
        except AzureError as e:
            out["azure_error"] = str(e)[:120]
        except Exception as e:  # unexpected cleanup / write error: speakers untouched, still fall back; report type only
            out["azure_error"] = "unexpected %s" % type(e).__name__

    def one(e):
        r = play_prepared(e, msg, served[e], say) if served else say(e, msg, url=url)
        r.setdefault("at", time.time())         # fallback if no send time; each speaker records its own, a slow one delays no other
        return r
    with ThreadPoolExecutor(max_workers=len(ents)) as ex:
        out["results"] = list(ex.map(one, ents))
    if local is not None:
        voice_id = {"clone": p.get("voice_id") or "", "azure": "xiaoxiao"}.get(out["engine"], "")
        said = p.get("spoken") if out["engine"] == "clone" else None      # the words the cloned voice actually read (rewritten before synthesis)
        # The audio was stored before the record; AUDIO_GRACE covers the gap
        remember(out["results"], {"id": secrets.token_hex(8), "t": time.time(),
                                  "text": said[:MAX_CHARS] if isinstance(said, str) and said.strip() else msg,
                                  "engine": out["engine"], "voice": voice_id,
                                  "audio": os.path.basename(keep) if keep else None}, local["replay_s"])
    for r in out["results"]:
        r.pop("at", None)
    return out


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:
        res = {"error": type(e).__name__}       # never return str(e): it could leak the key / request headers
    print(json.dumps(res, ensure_ascii=False))
