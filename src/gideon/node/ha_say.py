# -*- coding: utf-8 -*-
"""Runs on the HA host (hassio@HA, python3 from the ssh add-on): make the given speakers say one Chinese sentence.
Design decision: default voice is Azure Xiaoxiao with a warm, friendly style.

Args: {"entities": ["media_player.xxx", ...], "message": "text to speak", "voice": {...} (optional)}
- With voice (all fields come from config/sayroom.toml [voice], never secrets): read the Azure speech key from
  /config/secrets.yaml on this host -> issueToken -> POST SSML (mstts:express-as style / styledegree + prosody pitch / rate)
  -> write the mp3 to /config/www/<dir>/ (random file name) -> media_player.play_media (url = HA /local/..., type music).
  The key lives only in this process's memory: never printed, never in output or argv; errors carry only the step name +
  HTTP code / exception type. Any Azure step failing (speakers have received nothing yet) -> fall back to
  tts.microsoft_say (HA's built-in Microsoft TTS, no speaking style), noted via engine / azure_error in the output.
- Without voice: tts.microsoft_say directly (legacy behaviour).
File cleanup: before writing a new file, delete this script's own old files in the directory (older than delete_after_s or
beyond the newest keep_files); each new file also gets a detached `sleep N; rm` delayed delete (/local is unauthenticated
and reachable from outside via ha.home.example, hence random names and short lifetime).
Out of scope: arbitrary services / URLs / paths. The only write calls are POST /services/tts/microsoft_say or
/services/media_player/play_media (media_content_id is always the URL of the file this script just wrote). Speakers run
in parallel; after the call, poll state for up to ~12 s as readback: playing / buffering or a changed content id =
played=True. Per speaker call = ok / rejected (HA refused, not played) / unknown (timeout / disconnect, may have played).
Prints JSON on the last line, never the token / key.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape, quoteattr

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
SECRETS_FILE = "/config/secrets.yaml"
BASE = "http://supervisor/core/api"
SPEAKER_RE = re.compile(r"^media_player\.[a-z0-9_]+$")
MAX_CHARS = 200
POLL_SECONDS = 12
PLAYING = ("playing", "buffering")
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
    """Delayed delete detached from the ssh session (path is a random name generated here, passed as "$2", never spliced into the command)."""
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
    except Exception as e:  # delayed delete failed to start: public file must not linger -> delete it, fall back to microsoft_say
        try:
            os.remove(path)
        except OSError:
            pass
        raise AzureError("delayed delete failed to start %s" % type(e).__name__) from None
    return v["url_base"] + name, path


def _snap(req, entity):
    s = req("/states/" + entity, None, 10)
    return s.get("state"), (s.get("attributes") or {}).get("media_content_id")


def say_one(entity, message, req=_req, sleep=time.sleep, clock=time.monotonic, url=None):
    out = {"entity_id": entity, "call": "unknown", "states": [], "played": False}
    try:
        before = _snap(req, entity)
        out["before"] = before[0]
    except Exception:  # unreadable pre-play state doesn't block playback
        before = (None, None)
    if url:
        path, data = "/services/media_player/play_media", {
            "entity_id": entity, "media_content_id": url, "media_content_type": "music"}
    else:
        path, data = "/services/tts/microsoft_say", {"entity_id": entity, "message": message}
    try:
        req(path, data, 40)
        out["call"] = "ok"
    except urllib.error.HTTPError as e:
        out["call"] = "rejected"
        out["error"] = "HTTP %s" % e.code
        return out
    except Exception as e:  # timeout / disconnect: request may have taken effect
        out["error"] = type(e).__name__
        return out
    deadline = clock() + POLL_SECONDS
    while clock() < deadline:
        try:
            st, cid = _snap(req, entity)
        except Exception:
            sleep(1)
            continue
        if not out["states"] or out["states"][-1] != st:
            out["states"].append(st)
        if st in PLAYING or (cid and cid != before[1]):
            out["played"] = True
            break
        sleep(0.5)
    return out


def main(make=make_audio, say=say_one):
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    ents, msg, voice = p.get("entities") or [], p.get("message") or "", p.get("voice")
    if not ents or not all(isinstance(e, str) and SPEAKER_RE.match(e) for e in ents):
        return {"error": "entities must be a list of media_player.xxx"}
    if not isinstance(msg, str) or not msg.strip() or len(msg) > MAX_CHARS:
        return {"error": "message empty or longer than %d chars" % MAX_CHARS}
    if voice is not None:
        bad = check_voice(voice)
        if bad:
            return {"error": bad}
    out = {"engine": "microsoft_say"}
    url = None
    if voice is not None:
        try:
            url, _ = make(msg, voice)
            out["engine"] = "azure"
        except AzureError as e:
            out["azure_error"] = str(e)[:120]
        except Exception as e:  # unexpected cleanup / write error: speakers untouched, still fall back; report type only
            out["azure_error"] = "unexpected %s" % type(e).__name__
    with ThreadPoolExecutor(max_workers=len(ents)) as ex:
        out["results"] = list(ex.map(lambda e: say(e, msg, url=url), ents))
    return out


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:
        res = {"error": type(e).__name__}       # never return str(e): it could leak the key / request headers
    print(json.dumps(res, ensure_ascii=False))
