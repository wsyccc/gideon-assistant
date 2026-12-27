"""Home Assistant integration for the "Gideon models" panel. Logic in core.py; design doc (Gideon repo) docs/design/ha-model-panel.md.

It does only three things: registers an admin-only sidebar panel, two admin-only websocket commands, and asks Gideon over aiohttp.
The user_id in change requests comes from HA's logged-in connection, never from the page (the API accepts only Alex's HA user);
don't turn this into rest_command / script: any logged-in user could call them directly and fill in their own user_id.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import aiohttp
import voluptuous as vol
from homeassistant.components import panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from . import core

DOMAIN = "gideon_models"
PANEL_PATH = "gideon-models"
JS_URL = "/gideon_models_static/panel.js"
CONNECT_TIMEOUT_S = 8
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({
    vol.Required("api_url"): cv.string, vol.Required("api_authorization"): cv.string,
    vol.Required("usage_url"): cv.string, vol.Required("usage_authorization"): cv.string,
})}, extra=vol.ALLOW_EXTRA)


def _requester(hass):
    session = async_get_clientsession(hass)

    async def request(method, url, headers, body, timeout):
        try:
            async with session.request(method, url, headers=headers, json=body,
                                       timeout=aiohttp.ClientTimeout(total=timeout,
                                                                     connect=CONNECT_TIMEOUT_S)) as resp:
                return resp.status, await resp.json(content_type=None)
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as e:
            raise core.Unreachable(type(e).__name__) from None      # never pass the raw exception (with address) out
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise core.Unclear(type(e).__name__) from None
    return request


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "gideon_models/view"})
@websocket_api.async_response
async def ws_view(hass, connection, msg):
    data = hass.data[DOMAIN]
    view, view_error, status, status_error = await core.load(data["conf"], _requester(hass))
    async with data["lock"]:
        if data["seen"] is None:
            data["seen"] = await data["store"].async_load() or {}
        now = time.time()
        if view and view.get("live"):
            data["seen"], changed = core.update_seen(data["seen"], view.get("catalogs") or {}, now)
            if changed:
                await data["store"].async_save(data["seen"])
    connection.send_result(msg["id"], core.build_page(view, view_error, status, status_error, data["seen"],
                                                      now=now, tz=hass.config.time_zone))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "gideon_models/change",
                                  vol.Required("op"): str, vol.Required("data"): dict})
@websocket_api.async_response
async def ws_change(hass, connection, msg):
    data = hass.data[DOMAIN]
    async with data["write_lock"]:        # one at a time: no other page between "read current and compare" and "send change"
        result = await core.change(data["conf"], _requester(hass), msg["op"], msg["data"], connection.user.id)
    connection.send_result(msg["id"], result)


async def async_setup(hass, config):
    if DOMAIN not in config:
        return True
    hass.data[DOMAIN] = {"conf": config[DOMAIN], "store": Store(hass, 1, f"{DOMAIN}_seen"), "seen": None,
                         "lock": asyncio.Lock(), "write_lock": asyncio.Lock()}
    websocket_api.async_register_command(hass, ws_view)
    websocket_api.async_register_command(hass, ws_change)
    js = Path(__file__).with_name("panel.js")
    await hass.http.async_register_static_paths([StaticPathConfig(JS_URL, str(js), False)])
    await panel_custom.async_register_panel(
        hass, frontend_url_path=PANEL_PATH, webcomponent_name="gideon-models-panel",
        module_url=f"{JS_URL}?v={int(js.stat().st_mtime)}", sidebar_title="Gideon 模型", sidebar_icon="mdi:brain",   # Chinese by design: HA UI
        require_admin=True)
    return True
