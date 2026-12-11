"""Flow runner: executes JSON steps, each step can be verified, failures save a screenshot.

Step `name` labels come from apps/*.json and mostly quote on-screen Chinese UI text, so they stay Chinese."""
import datetime as dt
import time
from pathlib import Path

from .adb import Adb, SLEEP, SHOTS, AdbError, UnlockError
from . import screen as px
from . import state


class FlowError(RuntimeError):
    """code=1 ordinary failure (screenshot saved); code=42 needs calibration / handoff (stays on the page for alex)."""

    def __init__(self, step: str, msg: str, code: int = 1):
        super().__init__(f"[{step}] {msg}")
        self.step = step
        self.code = code


class Runner:
    def __init__(self, app: str, adb: "Adb|None" = None):
        self.app = app
        self.cfg = state.load_config(app)
        self.adb = adb or Adb()
        self.dry_run = False
        self.probes: "list[dict]" = []   # live button coordinates found by dry-run

    # ---------- basics ----------
    def log(self, msg: str) -> None:
        line = f"[{dt.datetime.now():%F %T}] [{self.app}] {msg}"
        print(line, flush=True)
        logf = state.STATE / f"run_{self.app}.log"
        logf.parent.mkdir(parents=True, exist_ok=True)
        with open(logf, "a") as f:
            f.write(line + "\n")

    def coord(self, name: str) -> "tuple[int, int]":
        c = self.cfg["coords"].get(name)
        if not c:
            raise FlowError(name, f"coordinate {name} not configured (null in coords), needs calibration by alex", code=42)
        return c[0], c[1]

    def snap(self, name: str) -> Path:
        p = SHOTS / f"{self.app}_{name}.png"
        self.adb.screencap(p)
        return p

    def die(self, step: str, msg: str) -> None:
        p = self.snap(f"fail_{step}")
        self.log(f"❌ failed at [{step}]: {msg}, screenshot {p}")
        raise FlowError(step, msg)

    # ---------- step actions ----------
    def _do_launch(self, s):
        self.adb.launch(self.cfg["package"], s.get("wait", 8))

    def _do_launch_pkg(self, s):
        self.adb.launch(s["package"], s.get("wait", 8))

    def _need_portrait(self, step: str) -> None:
        """Read back rotation before tapping: not portrait (even after re-locking) -> stop with a screenshot, never tap blindly. Also checked in dry-run."""
        try:
            self.adb.require_portrait()
        except AdbError as e:
            self.die(step, str(e))

    def _do_tap(self, s):
        self._need_portrait(s.get("name", "tap"))
        x, y = self.coord(s["coord"]) if isinstance(s["coord"], str) else s["coord"]
        (self.adb.tap2 if s.get("double") else self.adb.tap)(x, y)
        SLEEP(s.get("wait", 0))

    def _do_tap_text(self, s):
        """Tap a control located by its text (home layouts drift; text beats fixed coordinates).
        Falls back to the named fallback coordinate; dies if neither is available."""
        self._need_portrait(s.get("name", s["text"]))
        pos = self.adb.find_text(s["text"], s.get("exact", True))
        src = f"text '{s['text']}'"
        if pos is None and s.get("fallback"):
            pos = self.coord(s["fallback"])
            src = f"fallback coord {s['fallback']}"
        if pos is None:
            self.die(s.get("name", "tap_text"), f"text {s['text']} not found and no fallback")
        self.log(f"tap_text {src} -> {pos}")
        if self.dry_run:
            self.probes.append({"name": s.get("name", s["text"]), "text": s["text"],
                                "pos": list(pos), "src": src})
        (self.adb.tap2 if s.get("double") else self.adb.tap)(*pos)
        SLEEP(s.get("wait", 0))

    def _do_close_popup(self, s):
        """Softly close marketing popups, looping over consecutive ones (Wukong shows an ad on almost every cold start).
        Detection: close_id (resource-id; image popups still have ids) first, then marker texts.
        Closing: BACK by default (tapping Wukong's img_cancel X often fails, BACK closes it without leaving the app);
                 dismiss='tap' taps the close coordinate. Nothing detected -> skip (never press BACK and exit the app).
        Pitfall: the close button img_cancel is an image, so find_text misses it and once reported "no popup"."""
        close_id = s.get("close_id")
        markers = s.get("markers", [])
        dismiss = s.get("dismiss", "back")
        SLEEP(s.get("wait_appear", 0))   # ad popups often appear late; wait before detecting

        def present():
            if close_id and self.adb.find_id(close_id):
                return True
            return any(self.adb.find_text(m, exact=False) for m in markers)

        for attempt in range(s.get("max", 3)):
            if not present():
                self.log("no popup, skipping" if attempt == 0 else f"popups cleared (closed {attempt})")
                return
            self.log(f"popup detected (#{attempt + 1}), closing with {dismiss}")
            if dismiss == "back":
                self.adb.back()
            else:
                x, y = self.coord(s["close"]) if isinstance(s["close"], str) else s["close"]
                self.adb.tap(x, y)
            SLEEP(s.get("wait", 2))
        self.log("⚠️ popup close attempts exhausted (may remain); later checkpoints / alex will handle it")

    def _do_keyevent(self, s):
        self.adb.keyevent(s["key"])
        SLEEP(s.get("wait", 0))

    def _do_sleep(self, s):
        SLEEP(s["seconds"])

    def _do_swipe(self, s):
        """Swipe (e.g. scroll up on a short screen to reveal a lower button)."""
        self.adb.swipe(s["x1"], s["y1"], s["x2"], s["y2"], s.get("ms", 400))
        SLEEP(s.get("wait", 0))

    def _do_pick_random_poster(self, s):
        """Swipe left 0..max_swipes times on the poster carousel -> a different poster each time, more human.
        dry-run does not swipe (so probing before the commit point is unaffected), it only logs."""
        import random as _r
        n = _r.randint(0, s.get("max_swipes", 0))
        self.log(f"random poster: swipe left {n} times" + (" [dry-run skipped]" if self.dry_run else ""))
        if self.dry_run:
            return
        for _ in range(n):
            self.adb.swipe(s["x1"], s["y1"], s["x2"], s["y2"], s.get("ms", 300))
            SLEEP(s.get("wait_each", 0.8))
        SLEEP(s.get("wait", 0))

    def _do_snap(self, s):
        self.snap(s["name"])

    def _do_expect_focus(self, s):
        pattern, name, tries = s["pattern"], s["name"], s.get("tries", 5)
        for _ in range(tries):
            if pattern in self.adb.focus():
                self.log(f"✓ [{name}] focus matches {pattern}")
                return
            SLEEP(2)
        self.die(name, f"expected focus [{pattern}], got [{self.adb.focus()}]")

    # ---------- X5 WebView pages: recognise by pixels / title ----------
    def _screen(self):
        """Read screen pixels; None if unreadable (callers treat it as undecidable and rely on the later title check)."""
        try:
            return self.adb.screen()
        except AdbError as e:
            self.log(f"⚠️ reading screen pixels failed: {e}")
            return None

    def _do_dismiss_dim_popup(self, s):
        """Cold-start home-page popups (promo ads drawn inside the WebView, invisible to uiautomator) are recognised by
        the bottom tab bar being darkened by the dim overlay; tap close (the X at bottom center) and read back.
        Wait for the home page to finish loading first (uniform screen = still spinning). Cannot close -> die;
        never tap the next entry blindly through a popup."""
        name = s.get("name", "home popup check")
        scr = None
        for _ in range(s.get("settle_tries", 8)):
            scr = self._screen()
            if scr is None:
                return
            if not px.is_blank(scr):
                break
            SLEEP(2)
        else:
            self.die(name, "home page never finished loading (uniform screen)")
        for attempt in range(s.get("max", 2) + 1):
            st = px.dim_state(scr)
            if st != "dim":
                if st == "unknown":
                    self.log("home tab-bar colour cannot tell whether a popup is up; the entry step will check again")
                else:
                    self.log("no home popup" if attempt == 0 else f"home popups closed ({attempt})")
                return
            if attempt == s.get("max", 2):
                break
            self.snap(f"popup_{attempt + 1}")
            self.log(f"home popup detected (dim overlay, #{attempt + 1}), tapping {s['close']} to close")
            self.adb.tap(*self.coord(s["close"]))
            SLEEP(s.get("wait", 3))
            scr = self._screen()
            if scr is None:
                return
        self.die(name, "home popup will not close (still dimmed after tapping X)")

    def _do_tap_icon_row(self, s):
        """Find a row of same-coloured icons side by side (Wandou home "Share poster | Upload screenshot" icons) and tap column tap_x.
        The home card renders asynchronously and moves with redesigns / sticky headers, so fixed coordinates can hit a
        banner ad (and land on a promo page). Close dim popups while polling. Tab bar clear but row not found /
        screen unreadable -> fall back to the fallback coordinate (open_page's title check backs it up); still dimmed
        or tab bar colour unknown -> die, never tap blindly through a popup."""
        name = s.get("name", "tap_icon_row")
        self._need_portrait(name)
        tries = s.get("tries", 8)
        dim = None                         # dim state of the last screen read; None = screen unreadable
        for i in range(tries + 1):         # one extra read: after closing a popup in the last round, read back before deciding
            scr = self._screen()
            if scr is None:
                dim = None
                break
            dim = px.dim_state(scr)
            if dim == "clear":             # only look for the entry when the tab bar is clear; never tap on an accidental colour match when unknown
                y = px.find_icon_pair(scr, s["x"], s["pair_x"], tuple(s["rgb"]))
                if y is not None:
                    self.log(f"tap_icon_row found entry row y={y} -> ({s['tap_x']}, {y})")
                    self.adb.tap(s["tap_x"], y)
                    SLEEP(s.get("wait", 0))
                    return
            if i == tries:
                break
            if dim == "dim" and s.get("popup_close"):
                self.log(f"[{name}] popup appeared while waiting for the entry, tapping {s['popup_close']}")
                self.adb.tap(*self.coord(s["popup_close"]))
            SLEEP(s.get("every", 2.5))
        if dim == "dim":
            self.die(name, "home popup never closed; not tapping the entry through the overlay")
        if dim == "unknown":
            self.die(name, "cannot tell home state (tab bar colour does not look like home); not tapping blindly")
        if not s.get("fallback"):
            self.die(name, "entry icon row not found on the home page")
        pos = self.coord(s["fallback"])
        why = "screen unreadable" if dim is None else "entry icon row not recognised"
        self.log(f"⚠️ [{name}] {why}, falling back to coordinate {s['fallback']} -> {pos} (title check as backstop)")
        self.adb.tap(*pos)
        SLEEP(s.get("wait", 0))

    def _do_expect_share_buttons(self, s):
        """Before the commit point, confirm the poster has been generated: the generated page and the carousel share
        the "share poster, win rewards" title, so the title cannot tell them apart; while the poster bitmap is still rendering the
        two green round icons "WeChat friends | Moments" at the bottom are missing. Pass only when both icons are found by
        pixels and the tap coordinate lies inside the "Moments" circle; otherwise re-check every `every` seconds and die
        after `tries` (before the commit point, nothing posted). Unreadable screen = not found, ⛔ never pass.
        Also checked in dry-run."""
        name = s.get("name", "confirm poster generated")
        tx, ty = self.coord(s["tap"]) if isinstance(s["tap"], str) else s["tap"]
        tries = s.get("tries", 6)
        y = None
        for i in range(tries):
            scr = self._screen()
            y = px.find_share_buttons(scr, s.get("x", 426), s.get("pair_x", 654)) if scr is not None else None
            if y is not None:
                break
            if i < tries - 1:
                self.log(f"[{name}] share icons not recognised yet ({i + 1}/{tries}), checking again in {s.get('every', 3)}s")
                SLEEP(s.get("every", 3))
        if y is None:
            self.die(name, "bottom share icons (WeChat friends / Moments) not recognised (poster not generated / still rendering); not tapping Moments")
        # distance to the Moments circle center (not +/-r per axis: diagonal offsets leave the circle); icon radius ~75, use 50 for margin
        if (tx - s.get("pair_x", 654)) ** 2 + (ty - y) ** 2 > s.get("radius", 50) ** 2:
            self.die(name, f"Moments icon is at y={y}; {s['tap']}=({tx},{ty}) would miss it")
        self.log(f"✓ [{name}] share icons recognised, Moments circle center y={y}")

    def _await_title(self, want, via, tries):
        """Poll the WebViewActivity title bar. Matches want -> (True, title); matches via -> tap its coordinate and keep
        waiting (each via tapped once); any other non-empty title twice in a row -> wrong page (False, title)."""
        used, last, seen = set(), "", ""
        for _ in range(tries):
            t = self.adb.title()
            if t and any(w in t for w in want):
                return True, t
            hit = next((k for k in via if k in t and k not in used), None) if t else None
            if hit:
                v = via[hit]
                self.log(f"page 「{t}」 -> tapping {v['coord']} to continue")
                self._need_portrait(hit)
                self.adb.tap(*self.coord(v["coord"]))
                used.add(hit)
                SLEEP(v.get("wait", 6))
                continue
            if t and t == last:
                return False, t
            last = t
            if t:
                seen = t
            SLEEP(2)
        return False, last or seen

    def _do_open_page(self, s):
        """Enter a WebView page and **recognise it by the title-bar text** (not just the Activity: promo landing pages,
        the check-in page and the poster page are all WebViewActivity). entry = sub-steps that reach the page (starting
        from a cold start); on an unexpected page -> screenshot, cold-start back home and replay entry, at most
        `retries` times; still wrong -> die (before the commit point, nothing posted)."""
        name, want = s["name"], s["want"]
        entry = s.get("entry", [])
        if any(e.get("commit") for e in entry):
            raise FlowError(name, "open_page entry must not contain commit steps")
        retries = s.get("retries", 0) if entry else 0
        title = ""
        for attempt in range(retries + 1):
            for e in entry:
                self._exec(e)
            ok, title = self._await_title(want, s.get("via", {}), s.get("tries", 8))
            if ok:
                self.log(f"✓ [{name}] page title 「{title}」")
                return
            self.snap(f"wrong_page_{attempt + 1}")
            self.log(f"⚠️ [{name}] landed on unexpected page 「{title or 'title unreadable'}」 (focus {self.adb.focus()})")
            if attempt < retries:
                self.log(f"[{name}] cold-starting back to home and retrying ({attempt + 1}/{retries})")
        self.die(name, f"expected page title {want}, got 「{title or 'title unreadable'}」")

    def _do_mark_shared(self, s):
        if self.dry_run:
            self.log("[dry-run] skipping share-time record")
            return
        state.mark_shared(self.app)
        self.log("✅ share time recorded")

    def _do_require_share_age(self, s):
        if self.dry_run:
            self.log("[dry-run] skipping share-age gate (no real upload)")
            return
        ts = state.share_epoch(self.app)
        if ts is None:
            self.die("share-age check", "no last_share record")
        age = int(time.time()) - ts
        if age < s["min_seconds"]:
            raise FlowError("share-age check",
                            f"only {age // 60} min since posting, below {s['min_seconds'] // 60} min; refusing to upload")

    def _do_system_screenshot(self, s):
        """System screenshot into the gallery + verify by file mtime that it is fresh (never trust the first cell blindly)."""
        if self.dry_run:
            self.log("[dry-run] skipping system screenshot")
            return
        self.adb.keyevent("120")
        SLEEP(3)
        name, mtime = self.adb.newest_screenshot()
        if mtime < 0:
            self.log(f"⚠️ cannot read screenshot time (stat failed): {name}; alex must verify the picker visually")
            return
        age = int(time.time()) - mtime
        if age > s.get("max_age", 180):
            self.die("system screenshot", f"newest screenshot {name} is {age}s old; the screenshot did not take")
        self.log(f"screenshot saved to gallery: {name} ({age}s ago)")

    def _do_handoff_alex(self, s):
        """Unconditionally stop on the current page and hand over to alex (exit 42). Used by wukong phase2: the Wukong
        post is not necessarily the top of the Moments timeline (another post may sit above it), so a fixed framing
        swipe could frame the wrong post and an automatic upload would be rejected. Instead stop on Moments and let
        alex pick the right post (identified by its s.wukongedu.net link), frame it fully, verify, screenshot and
        upload. Skipped in dry-run."""
        if self.dry_run:
            self.log("[dry-run] skipping alex handoff point")
            return
        self.snap(s.get("snap", "p2_handoff"))
        self.log(f"⚠️ {s.get('name', 'handoff')}: stopping on Moments for alex to frame + verify + upload (exit 42)")
        raise FlowError("handoff to alex", s.get("name", "phase2 framing handed to alex"), code=42)

    def _do_require_calibrated(self, s):
        if self.dry_run:
            self.log("[dry-run] skipping picker calibration check")
            return
        missing = [k for k in s["keys"] if not self.cfg["coords"].get(k)]
        if missing:
            self.snap(s.get("snap", "picker"))
            self.log(f"⚠️ coordinates not calibrated: {missing}; staying on this page for alex to calibrate (exit 42)")
            raise FlowError("needs calibration", f"missing coordinates {missing}", code=42)

    def _probe_commit(self, s):
        """dry-run reached the commit point: record the button's live coordinate + screenshot, but do not tap it."""
        if s.get("text"):
            pos = self.adb.find_text(s["text"], s.get("exact", True))
            self.probes.append({"name": s.get("name", s["text"]), "text": s["text"],
                                "pos": list(pos) if pos else None, "commit": True})
        p = self.snap("dryrun_commit_point")
        self.log(f"[dry-run] commit-point screenshot {p}")

    # ---------- execution ----------
    def _exec(self, s, where: str = "sub-step") -> None:
        action = getattr(self, f"_do_{s['do']}", None)
        if action is None:
            raise FlowError(where, f"unknown action {s['do']}")
        action(s)

    def run_phase(self, phase: str, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        steps = self.cfg[f"{phase}_steps"]
        tag = "[dry-run] " if dry_run else ""
        self.log(f"===== {tag}{phase} start ({len(steps)} steps) =====")
        if not self.adb.ok():
            raise FlowError("device check", "phone not connected (adb finds no device)")
        ok = False
        try:
            try:
                self.adb.wake()
            except AdbError as e:
                self.die("unlock" if isinstance(e, UnlockError) else "wake", str(e))
            for i, s in enumerate(steps, 1):
                if dry_run and s.get("commit"):
                    self.log(f"[dry-run] reached commit point [{s.get('name', s['do'])}] -- stopping, not submitting")
                    self._probe_commit(s)
                    return
                self._exec(s, f"step {i}")
            ok = True
        finally:
            # wake() set `svc power stayon true` (stays awake over Wi-Fi adb without USB too). Release it on success,
            # failure and abort alike, or the phone stays lit and overrides the system screen timeout. Success ->
            # turn the screen off now; failure / abort / dry-run -> only release the lock, leaving the screen on for
            # alex to diagnose (the system timeout turns it off later).
            if not dry_run and ok:
                self.adb.sleep_screen()
            else:
                self.adb.release_stayon()
        if dry_run:
            self.log(f"===== [dry-run] {phase} probe finished (no commit point reached) =====")
        else:
            self.log(f"===== {phase} done ✅ (screen off) =====")
