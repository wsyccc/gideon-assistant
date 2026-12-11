# -*- coding: utf-8 -*-
"""muse.chat with images (design: docs/design/muse-photo.md): put images from the phone album Gideon-<id> into the Meta AI app's input box
as chat attachments via the system photo picker (not sent yet), reading back N attachments. Sending, reading back the image count in the bubble and archiving live in musechat.

Muse is a cloud agent and can't see the phone album (a publish attempt returned CANNOT "Please attach the photo in chat"). "+" -> "照片" (Photos) -> the system
PhotoPicker (Android 15; the app can only read what is selected). The picker's "Albums" tab only has screenshots etc., no per-folder Gideon-<id> album
-> cells can only be identified by capture time on the "Photos" tab: cell content-desc = "拍摄于 <local time>的照片" (taken at …), time = media store datetaken (date_modified
when empty); two images in the same second (incl. wall-clock repeats when DST falls back) can't be told apart, so nothing is sent. Any wrong step: clean up, then raise BeforeEffectError (not sent).
Error messages are Chinese by design (relayed to owner cards and matched by tests); picker labels match the Chinese / English phone UI."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

from ..core.executor import BeforeEffectError
from .musechat import PICKER_ID, Phone, Screen, _box, _center, _screen, norm, parse

ALBUM_RE = re.compile(r"Gideon-[A-Za-z0-9][A-Za-z0-9_-]{0,60}")   # only send albums Gideon pushed itself; never reach the owner's private photos
ALBUM_ROOT = "/storage/emulated/0/Pictures"
PHOTO_MAX = 10           # a Marketplace listing has at most 10 photos
# The menu from "+" (camera / photos / video / files) isn't in the uiautomator dump (separate window; two dumps with the menu open were identical),
# so its position is inferred from the "add attachment" button: the "照片" item center = button top-left + (224, -364). After tapping, the picker must be read back as open.
MENU_PHOTOS_DX, MENU_PHOTOS_DY = 224, -364
PICK_WAIT = 6            # max seconds to read back after tapping "照片" / "添加"
GRID_SCROLLS = 25        # max screens to scroll in the picker looking for one image


@dataclass
class Tile:
    when: datetime | None    # local time from the cell label (no zone, to the second); unrecognized = None
    selected: bool
    box: tuple[int, int, int, int]


@dataclass
class Picker:
    shown: bool = False
    tiles: list[Tile] = field(default_factory=list)
    grid: tuple[int, int, int, int] | None = None
    add_xy: tuple[int, int] | None = None
    add_count: int = 0       # N in "添加(N 项)" (Add (N)); no button = 0
    bar_top: int | None = None   # top edge of the button bar that appears at the bottom after selecting (covers cells below)
    cancel_xy: tuple[int, int] | None = None
    photos_tab: tuple[int, int] | None = None
    photos_tab_on: bool = False


_ZH_TIME = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(凌晨|早上|上午|中午|下午|晚上)?\s*(\d{1,2}):(\d{2}):(\d{2})")
_EN_TIME = re.compile(r"([A-Z][a-z]{2})[a-z]*\.? (\d{1,2}),? (\d{4}),?(?: at)? (\d{1,2}):(\d{2}):(\d{2})\s*([AP]\.?M\.?)?",
                      re.I)
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def label_time(label: str) -> datetime | None:
    """Picker cell label -> local time. Both the Chinese UI ("拍摄于 2026年12月4日 上午10:58:37的照片") and English UI are recognized;
    no seconds / unrecognized -> None (never guess by the minute: several images in one minute would be mis-selected)."""
    if m := _ZH_TIME.search(label or ""):
        y, mo, d, half, h, mi, sec = m.groups()
        h = int(h)
        if half in ("下午", "晚上") and h < 12:
            h += 12
        elif half in ("凌晨", "早上", "上午") and h == 12:
            h = 0
    elif m := _EN_TIME.search(label or ""):
        mon, d, y, h, mi, sec, ap = m.groups()
        mo, h = _MONTHS.get(mon.lower()), int(h)
        if mo is None:
            return None
        ap = (ap or "").upper().replace(".", "")
        if ap == "PM" and h < 12:
            h += 12
        elif ap == "AM" and h == 12:
            h = 0
    else:
        return None
    try:
        return datetime(int(y), int(mo), int(d), h, int(mi), int(sec))
    except ValueError:
        return None


def parse_picker(xml: str) -> Picker:
    pk = Picker()
    try:
        root = ET.fromstring(xml[xml.find("<"):xml.rfind(">") + 1] if "<" in xml else "")
    except ET.ParseError:
        return pk
    for n in root.iter("node"):
        rid, text, desc = n.get("resource-id", ""), n.get("text", ""), n.get("content-desc", "").strip()
        if rid.startswith(PICKER_ID):
            pk.shown = True
        short = rid.removeprefix(PICKER_ID)
        box = _box(n.get("bounds", ""))
        if short == "picker_tab_recyclerview":
            pk.grid = box
        elif short == "button_add":
            pk.add_xy = _center(n.get("bounds", ""))
            m = re.search(r"(\d+)", text)
            pk.add_count = int(m.group(1)) if m else 0
        elif short == "picker_bottom_bar" and box:
            pk.bar_top = box[1]
        elif n.get("class", "").endswith("ImageButton") and desc in ("取消", "Cancel"):
            pk.cancel_xy = _center(n.get("bounds", ""))
        elif desc in ("照片", "Photos") and box and box[1] < 600:
            pk.photos_tab, pk.photos_tab_on = _center(n.get("bounds", "")), n.get("selected") == "true"
        elif n.get("clickable") == "true" and box and desc.startswith(("拍摄于", "Photo taken")):
            pk.tiles.append(Tile(label_time(desc), n.get("selected") == "true", box))
    return pk


_ROW = re.compile(r"(\w+)=(.*?)(?=, \w+=|$)")


def media_rows(out: str) -> list[dict]:
    """`content query` output -> [{column: value}]; NULL -> None."""
    rows = []
    for line in (out or "").splitlines():
        line = line.strip()
        if line.startswith("Row:"):
            rows.append({k: (None if v == "NULL" else v) for k, v in _ROW.findall(line.split(" ", 2)[-1])})
    return rows


def _stamp(row: dict) -> int | None:
    """Time shown on the cell (epoch seconds): datetaken (ms) first, else date_modified (s) — e.g. 01.jpg had
    datetaken=NULL, date_modified=1796410717 -> cell "12月4日 上午10:58:37"."""
    try:
        if row.get("datetaken") not in (None, "", "0"):
            return int(row["datetaken"]) // 1000
        return int(row["date_modified"])
    except (KeyError, TypeError, ValueError):
        return None


# During a DST fall-back the wall clock repeats: two images 30 / 60 minutes apart may get the same picker label (local time only) -> convert via the phone's date and compare
# wall-clock times; failed conversion counts as a clash.
DST_SHIFTS = (1800, 3600)


_LOCAL = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$")


def phone_local(phone: Phone, stamps: list[int]) -> list[datetime | None]:
    """Epoch seconds -> the phone's own local time (never the server's zoneinfo: the server's tz database put local 2026-12 at -07:00
    while the phone was PST -08:00, so cells were off by an hour). Unreadable images -> None."""
    out = phone.shell("; ".join(f"date -d @{t} '+%Y-%m-%d %H:%M:%S'" for t in stamps)).splitlines()
    got = [m.groups() for line in out if (m := _LOCAL.match(line.strip()))]
    if len(got) != len(stamps):
        return [None] * len(stamps)
    return [datetime(*map(int, g)) for g in got]


def album_plan(phone: Phone, album: str) -> list[datetime]:
    """Images to send from the album (filename order) -> each one's picker cell time. Unreadable / too many / not in the media store / same second as another image
    -> BeforeEffectError (UI not touched yet)."""
    cloud = re.search(r"mCloudProvider=(\S+)", phone.shell(f"dumpsys activity provider {PICKER_ID.split(':')[0]}"))
    if not cloud or cloud.group(1) != "null":
        # The duplicate check only sees the local media store; if the picker includes a cloud album (Google Photos etc.), same-second private cloud photos would mix into the cells
        raise BeforeEffectError("系统照片选择器接了云端相册(或读不到是否接了),同一秒的云端照片分不清,图没发"
                                + (f"(mCloudProvider={cloud.group(1)})" if cloud else ""))
    d = f"{ALBUM_ROOT}/{album}"
    out = phone.shell(f"ls -1 {d}")
    files = sorted(x for x in out.split() if not x.startswith("."))
    if not files or "No such file" in out or "ls:" in out:
        raise BeforeEffectError(f"手机相簿 {album} 里没有图(或读不到),这次没发")
    if len(files) > PHOTO_MAX:
        raise BeforeEffectError(f"相簿 {album} 有 {len(files)} 张,超过 {PHOTO_MAX} 张,这次没发")
    rows = media_rows(phone.shell("content query --uri content://media/external/images/media "
                                  "--projection _id:_data:datetaken:date_modified"))
    inside = [r for r in rows if (r.get("_data") or "").startswith(d + "/")]
    mine = {(r.get("_data") or "").rsplit("/", 1)[-1]: r for r in inside}
    missing = [f for f in files if f not in mine]
    if missing:
        raise BeforeEffectError(f"相簿 {album} 里 {', '.join(missing)} 还没进媒体库,选择器里看不到,这次没发")
    stamps = [_stamp(mine[f]) for f in files]
    if None in stamps:
        raise BeforeEffectError(f"相簿 {album} 有图读不到拍摄时间,选择器里认不出,这次没发")
    others = [_stamp(r) for r in rows if r not in inside]
    plan = phone_local(phone, stamps)
    if None in plan:
        raise BeforeEffectError("手机没把拍摄时间换算成本地时间(date -d 读不出),选择器里认不出,这次没发")
    near = sorted({u for u in [*stamps, *others] if u is not None and any(0 < abs(u - t) <= max(DST_SHIFTS) and
                                                                         abs(u - t) in DST_SHIFTS for t in stamps)})
    wall = dict(zip(near, phone_local(phone, near))) if near else {}
    clash = []
    for i, (f, t) in enumerate(zip(files, stamps)):
        rest = [*stamps[:i], *stamps[i + 1:], *others]
        if t in rest or any(u in wall and (wall[u] is None or wall[u] == plan[i]) for u in rest if u != t
                            and abs(u - t) in DST_SHIFTS):
            clash.append(f)
    if clash:
        raise BeforeEffectError(f"相簿 {album} 的 {', '.join(clash)} 跟别的图拍摄时间同一秒,选择器里分不清,这次没发")
    return plan


def _picker(phone: Phone, sleep) -> Picker:
    pk = Picker()
    for _ in range(3):
        pk = parse_picker(phone.dump())
        if pk.shown:
            return pk
        sleep(1)
    return pk


def _cancel_picker(phone: Phone, pk: Picker, sleep) -> None:
    if pk.cancel_xy:
        phone.tap(*pk.cancel_xy)
        sleep(2)


def _lane_y(pk: Picker) -> tuple[int, int]:
    lo, hi = (pk.grid[1], pk.grid[3]) if pk.grid else (500, 1900)
    return lo, min(hi, pk.bar_top or hi)


def _visible(pk: Picker, t: Tile) -> bool:
    """Tap a cell only if it is fully inside the grid and not covered by the bottom button bar (a half-visible cell might hit the bar)."""
    lo, hi = _lane_y(pk)
    return t.box[1] >= lo and t.box[3] <= hi


def _select(phone: Phone, sleep, plan: list[datetime]) -> Picker:
    """On the "Photos" tab, tap images in plan order, reading back after each tap: that cell selected and "添加(N 项)" = number selected.
    Cells are sorted new -> old: target newer than everything on screen -> scroll back; older than everything -> scroll down; in between but missing = not in the picker."""
    pk = _picker(phone, sleep)
    if pk.photos_tab and not pk.photos_tab_on:
        phone.tap(*pk.photos_tab)
        sleep(2)
        pk = _picker(phone, sleep)
    if pk.add_count:
        raise BeforeEffectError(f"选择器一打开就已选了 {pk.add_count} 张(不是这次选的),没发")
    for i, want in enumerate(plan):
        for _ in range(GRID_SCROLLS):
            hit = [t for t in pk.tiles if t.when == want]
            if len(hit) > 1:
                raise BeforeEffectError(f"选择器里有 {len(hit)} 格同一拍摄时间,分不清第 {i + 1} 张,没发")
            if hit and _visible(pk, hit[0]):
                if not hit[0].selected:
                    x1, y1, x2, y2 = hit[0].box
                    phone.tap((x1 + x2) // 2, (y1 + y2) // 2)
                    sleep(1.5)
                    pk = _picker(phone, sleep)
                now = [t for t in pk.tiles if t.when == want]
                if not (now and now[0].selected and pk.add_count == i + 1):
                    raise BeforeEffectError(f"选第 {i + 1} 张没读回选中(添加按钮显示 {pk.add_count} 项),没发")
                break
            whens = [t.when for t in pk.tiles if t.when]
            for _ in range(3):                         # cells may not be rendered right after opening / scrolling (the first dump was empty on the device)
                if whens:
                    break
                sleep(1.5)
                pk = _picker(phone, sleep)
                whens = [t.when for t in pk.tiles if t.when]
            if not whens:
                raise BeforeEffectError("选择器里读不到照片格子的拍摄时间,没发")
            hit = [t for t in pk.tiles if t.when == want]
            if hit and _visible(pk, hit[0]):
                continue
            lo, hi = _lane_y(pk)
            if hit and hit[0].box[3] > hi:            # on screen but covered at the bottom: scroll down a little
                phone.swipe(540, (lo + hi) // 2, 540, lo + 100)
            elif hit or want > max(whens):            # on screen but cut at the top / newer than everything on screen: scroll back
                phone.swipe(540, lo + 100, 540, hi - 100)
            elif want < min(whens):
                phone.swipe(540, hi - 100, 540, lo + 100)
            else:
                raise BeforeEffectError(f"选择器里找不到第 {i + 1} 张(拍摄于 {want:%m-%d %H:%M:%S}),没发")
            sleep(1.5)
            pk = _picker(phone, sleep)
        else:
            raise BeforeEffectError(f"选择器里翻了 {GRID_SCROLLS} 屏还没找到第 {i + 1} 张,没发")
    return pk


def _remove_attachments(phone: Phone, sleep) -> bool:
    """Best effort to remove attachments above the input box (cleanup when nothing was sent, so the next message doesn't carry the images) -> whether the chat page reads back with no attachments.
    An unreadable chat page never counts as cleared; unconfirmed removals are reported by the caller as "may still be there" (the next muse.chat's leftover-attachment gate will block)."""
    for _ in range(PHOTO_MAX + 2):
        s = _screen(phone, sleep)
        if s.chat and not s.attachments:
            return True
        if s.attachments:
            phone.tap(*s.attachments[0])
        sleep(1)
    s = _screen(phone, sleep)
    return s.chat and not s.attachments


def _left(removed: bool) -> str:
    return "已移掉" if removed else "附件没确认移掉,输入框上方可能还留着图(下次发话会先被拦下)"


def attach_album(phone: Phone, s: Screen, album: str, n: int | None, sleep) -> Screen:
    """Chat page -> put album images (tapped in filename order) into the input box as attachments (not sent), reading back exactly N attachments above the box.
    Any wrong step: clean up (close picker / remove attachments), then raise BeforeEffectError — send hasn't been tapped, nothing went out."""
    plan = album_plan(phone, album)
    if n is not None and len(plan) != n:
        raise BeforeEffectError(f"相簿 {album} 里有 {len(plan)} 张,不是要发的 {n} 张,没发")
    s = _screen(phone, sleep)                 # the media query takes seconds: judge by the current UI, never by an earlier snapshot
    if not s.chat or not s.attach_box:
        raise BeforeEffectError("聊天页没找到「添加附件」按钮,图没发")
    if s.attachments or norm(s.input_text):
        raise BeforeEffectError("输入框里已有没发的附件 / 草稿,图没发")
    x1, y1, x2, y2 = s.attach_box
    menu_xy = (x1 + MENU_PHOTOS_DX, y1 + MENU_PHOTOS_DY)
    _blind_ok(s, menu_xy)
    phone.tap((x1 + x2) // 2, (y1 + y2) // 2)
    sleep(2)
    under = _screen(phone, sleep)             # with the menu open the dump shows the chat page underneath: check once more before tapping
    try:
        if not under.chat:
            raise BeforeEffectError("点「添加附件」后读不到聊天页,不盲点菜单,图没发")
        _blind_ok(under, menu_xy)
    except BeforeEffectError:
        phone.tap((x1 + x2) // 2, (y1 + y2) // 2)   # tap "+" again to close the menu (the button isn't covered by the menu)
        raise
    phone.tap(*menu_xy)
    pk = Picker()
    for _ in range(PICK_WAIT):
        sleep(1)
        pk = parse_picker(phone.dump())
        if pk.shown:
            break
    if not pk.shown:
        raise BeforeEffectError("点「添加附件 → 照片」后没出现系统照片选择器,图没发")
    try:
        pk = _select(phone, sleep, plan)
    except BeforeEffectError:
        _cancel_picker(phone, _picker(phone, sleep), sleep)
        raise
    phone.tap(*pk.add_xy)
    s = Screen()
    for _ in range(PICK_WAIT):
        sleep(1)
        s = parse(phone.dump())
        if s.chat and s.input_xy and len(s.attachments) == len(plan):
            return s
    if s.picker:
        _cancel_picker(phone, _picker(phone, sleep), sleep)
    gone = _remove_attachments(phone, sleep)
    raise BeforeEffectError(f"点「添加」后输入框上方读回 {len(s.attachments)} 个附件,不是 {len(plan)} 个,{_left(gone)},没发")


def _blind_ok(s: Screen, xy: tuple[int, int]) -> None:
    """The menu isn't in the dump, so the tap is a blind offset; if the menu didn't open, the tap lands on the chat page — so no risk is taken when Muse awaits "Allow"
    or that spot covers something tappable."""
    if s.approvals:
        raise BeforeEffectError("Muse 正在等「允许」,不附图(⛔ 不碰它的审批),没发")
    if any(b[0] <= xy[0] <= b[2] and b[1] <= xy[1] <= b[3] for b in s.clickables):
        raise BeforeEffectError("「照片」菜单项的位置在聊天页上压着可点的控件,盲点有风险,图没发")


def check_album(params: dict) -> tuple[str, int | None]:
    """album / photos params -> (album name, count or None); no album = no images."""
    album = str(params.get("album") or "").strip()
    n = params.get("photos")
    if not album:
        if n:
            raise BeforeEffectError("给了 photos 没给 album(要发哪个相簿)")
        return "", None
    if not ALBUM_RE.fullmatch(album):
        raise BeforeEffectError(f"album 只能是 Gideon 推上手机的相簿(Gideon-<id>),不是「{album[:40]}」")
    if n is not None and not (1 <= int(n) <= PHOTO_MAX):
        raise BeforeEffectError(f"photos 要在 1–{PHOTO_MAX}")
    return album, (int(n) if n is not None else None)
