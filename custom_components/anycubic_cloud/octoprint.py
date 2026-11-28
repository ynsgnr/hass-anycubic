"""An OctoPrint-compatible API, so slicers and monitors can drive the printer through Home Assistant.

In OrcaSlicer, PrusaSlicer, PrintGuard and similar tools, add an OctoPrint printer with the host
``http://<home-assistant>:8123/api/anycubic_cloud/octoprint`` and, as the API key, a Home Assistant
long-lived access token. With more than one printer, add the printer's id or name:
``.../octoprint/<printer id or name>``.

It works over the local (LAN) connection and over the cloud, as the actions do:

* ``GET  /api/version``, ``/api/server``, ``/api/connection``, ``/api/settings``,
  ``/api/printerprofiles``: the slicer's "Test" button, and the camera address
* ``GET  /api/printer`` and ``/api/job``: state, temperatures, progress
* ``POST /api/files/local``: multipart ``file`` and ``print=true``; sends the file and starts it
* ``POST /api/job``: ``cancel`` and ``pause`` (pause, resume, toggle)
* ``POST /api/printer/tool`` and ``/api/printer/bed``: set a target temperature

Only an administrator's token may change anything. The library has no way to store a file on the
printer without printing it, so an upload without ``print`` is refused, and a print is not
restarted from here: start the last file again with the ``print_local_file`` action.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from aiohttp import BodyPartReader, ClientPayloadError, web
from aiohttp.http_exceptions import BadHttpMessage
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView

try:  # moved in newer Home Assistant releases
    from homeassistant.components.http.auth_util import async_user_not_allowed_do_auth
except ImportError:  # pragma: no cover
    from homeassistant.components.http.auth import async_user_not_allowed_do_auth

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

URL_BASE = f"/api/{DOMAIN}/octoprint"
API_VERSION = "0.1"
SERVER_VERSION = "1.10.0"

# Home Assistant's own cap on an uploaded file.
MAX_FILE_BYTES = 100 * 1024 * 1024
_CHUNK = 1024 * 1024
_FIELD_CHUNK = 4096
_MAX_FIELD_BYTES = 4096
_MAX_PARTS = 16
_ALLOWED_FIELDS = frozenset({"path", "print", "select"})
_TRUE_VALUES = frozenset({"true", "1", "yes", "y", "on"})
# Most a target may be set to when the printer does not say its own limit.
_DEFAULT_MAX_NOZZLE = 350
_DEFAULT_MAX_BED = 120


class _TooLarge(Exception):
    pass


def _text(status: int, message: str) -> web.Response:
    """A plain-text answer: slicers show the body as it is in their error dialog."""
    return web.Response(status=status, text=message)


def _authorize(hass: HomeAssistant, request: web.Request, *, admin: bool = False):
    """Accept a Home Assistant access token as the OctoPrint API key."""
    token = request.headers.get("X-Api-Key", "").strip()
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    refresh_token = hass.auth.async_validate_access_token(token) if token else None
    if refresh_token is None or not refresh_token.user.is_active:
        # Raised, so that Home Assistant's ban middleware counts the failed login.
        raise web.HTTPUnauthorized(
            text="The API key must be a Home Assistant long-lived access token.")
    user = refresh_token.user
    if async_user_not_allowed_do_auth(hass, user, request) is not None:
        raise web.HTTPUnauthorized(text="Access denied from this network location.")
    if admin and not user.is_admin:
        raise web.HTTPForbidden(text="Only an administrator may control the printer.")
    return user


def _slug(value) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _printer(hass: HomeAssistant, selector: str | None):
    """The printer asked for, by id or name, or the only one loaded: (coordinator, printer)."""
    found = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None:
            continue
        found.extend((coordinator, printer) for printer in coordinator.printers.values())
    if selector:
        wanted = _slug(selector)
        found = [item for item in found if wanted in {_slug(item[1].id), _slug(item[1].name)}]
        if not found:
            raise web.HTTPNotFound(text=f"No printer called '{selector}'.")
    elif len(found) > 1:
        raise web.HTTPConflict(
            text="More than one printer is set up: add its id or name to the host, "
                 f"as {URL_BASE}/<id>.")
    if not found:
        raise web.HTTPServiceUnavailable(text="No Anycubic printer is set up.")
    return found[0]


def _failure(err: Exception) -> web.Response:
    # The library's own text can quote addresses and tokens: it goes to the log, not the caller.
    _LOGGER.debug("an OctoPrint request failed: %s", type(err).__name__)
    return _text(502, "The printer did not accept the request.")


# --- state -------------------------------------------------------------------------------


def state_flags(printer) -> tuple[str, dict]:
    """OctoPrint's state text and flags, from what the printer reports."""
    online = bool(printer.printer_online)
    paused = online and bool(printer.latest_project_print_is_paused)
    printing = online and bool(printer.latest_project_print_in_progress) and not paused
    if not online:
        text = "Offline"
    elif paused:
        text = "Paused"
    elif printing:
        text = "Printing"
    else:
        text = "Operational"
    flags = {
        "operational": online,
        "paused": paused,
        "printing": printing,
        "cancelling": False,
        "pausing": False,
        "sdReady": False,
        "error": False,
        "ready": online and not printing and not paused,
        "closedOrError": not online,
    }
    return text, flags


def _temperature(actual, target) -> dict:
    return {"actual": actual, "target": target, "offset": 0}


def printer_document(printer) -> dict:
    text, flags = state_flags(printer)
    temperature = {
        "tool0": _temperature(printer.curr_nozzle_temp, printer.latest_project_target_nozzle_temp),
        "bed": _temperature(printer.curr_hotbed_temp, printer.latest_project_target_hotbed_temp),
    }
    if printer.chamber_temperature is not None:
        temperature["chamber"] = _temperature(
            printer.chamber_temperature, printer.target_chamber_temperature)
    return {"temperature": temperature, "sd": {"ready": False},
            "state": {"text": text, "flags": flags}}


def _seconds(minutes) -> int | None:
    return None if minutes is None else int(minutes) * 60


def job_document(printer) -> dict:
    text, flags = state_flags(printer)
    active = flags["printing"] or flags["paused"]
    name = printer.latest_project_name if active else None
    elapsed = _seconds(printer.latest_project_print_time_elapsed_minutes) if active else None
    left = _seconds(printer.latest_project_print_time_remaining_minutes) if active else None
    progress = printer.latest_project_progress_percentage
    return {
        "job": {
            "file": {"name": name, "origin": "local", "display": name, "size": None,
                     "date": None},
            "estimatedPrintTime": elapsed + left if elapsed is not None and left is not None
            else None,
            "averagePrintTime": None, "lastPrintTime": None, "filament": None,
        },
        "progress": {
            "completion": float(progress) if active and progress is not None else None,
            "filepos": None, "printTime": elapsed, "printTimeLeft": left,
        },
        "state": text,
    }


def webcam_url(coordinator, printer) -> str | None:
    """The printer's own camera address, straight to the printer, or None.

    Only known over the local connection (see the coordinator): the stream runs only then.
    """
    try:
        return coordinator.camera_stream_url(printer.id)
    except (KeyError, AttributeError, TypeError):
        return None


# --- views -------------------------------------------------------------------------------


class _OctoView(HomeAssistantView):
    """Base of the views. Each answers at the plain URL, with a doubled slash (as some
    slicers join the host and the path) and with a printer named before ``/api``."""

    requires_auth = False
    path = ""

    def __init__(self) -> None:
        self.url = f"{URL_BASE}{self.path}"
        self.extra_urls = [f"{URL_BASE}/{{printer}}{self.path}", f"{URL_BASE}/{self.path}"]
        self.name = f"api:{DOMAIN}:octoprint:" + (_slug(self.path) or "root")


class VersionView(_OctoView):
    path = "/api/version"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        _authorize(request.app[KEY_HASS], request)
        return self.json({"api": API_VERSION, "server": SERVER_VERSION,
                          "text": f"OctoPrint (Anycubic Home Assistant {SERVER_VERSION})"})


class ServerView(_OctoView):
    path = "/api/server"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        _authorize(request.app[KEY_HASS], request)
        return self.json({"version": SERVER_VERSION, "safemode": None})


class ConnectionView(_OctoView):
    path = "/api/connection"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request)
        _, found = _printer(hass, printer)
        text, _flags = state_flags(found)
        name = found.name or "Anycubic printer"
        return self.json({
            "current": {"state": text, "port": "anycubic", "baudrate": None,
                        "printerProfile": "_default"},
            "options": {"ports": ["anycubic"], "baudrates": [],
                        "printerProfiles": [{"id": "_default", "name": name}],
                        "portPreference": "anycubic", "baudratePreference": None,
                        "printerProfilePreference": "_default", "autoconnect": True}})


class SettingsView(_OctoView):
    path = "/api/settings"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request)
        coordinator, found = _printer(hass, printer)
        url = webcam_url(coordinator, found)
        webcam = {"webcamEnabled": False}
        if url:
            webcam = {"webcamEnabled": True, "streamUrl": url, "snapshotUrl": "",
                      "streamRatio": "16:9", "flipH": False, "flipV": False,
                      "rotate90": False}
        return self.json({"api": {"allowCrossOrigin": False},
                          "appearance": {"name": found.name or "Anycubic printer"},
                          "feature": {"sdSupport": False}, "webcam": webcam})


class ProfilesView(_OctoView):
    path = "/api/printerprofiles"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request)
        _, found = _printer(hass, printer)
        name = found.name or "Anycubic printer"
        return self.json({"profiles": {"_default": {
            "id": "_default", "name": name, "model": found.model or name, "color": "default",
            "current": True, "default": True, "resource": None}}})


class PrinterView(_OctoView):
    path = "/api/printer"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request)
        _, found = _printer(hass, printer)
        if not found.printer_online:
            # OctoPrint's own answer for a printer that is not connected.
            return _text(409, "Printer is not operational")
        return self.json(printer_document(found))


class JobView(_OctoView):
    path = "/api/job"

    async def get(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request)
        return self.json(job_document(_printer(hass, printer)[1]))

    async def post(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request, admin=True)
        coordinator, found = _printer(hass, printer)
        try:
            body = await request.json()
        except ValueError:
            return _text(400, "Expected a JSON body.")
        command = body.get("command") if isinstance(body, dict) else None
        action = body.get("action") if isinstance(body, dict) else None
        _, flags = state_flags(found)
        try:
            if command == "start":
                return _text(409, "Start a stored file with the print_local_file action.")
            if command == "cancel":
                if not (flags["printing"] or flags["paused"]):
                    return _text(409, "Printer is not printing.")
                await found.cancel_print()
            elif command == "pause":
                if action not in (None, "pause", "resume", "toggle"):
                    return _text(400, f"Unknown action '{action}'.")
                resume = action == "resume" or (action in (None, "toggle") and flags["paused"])
                if resume and not flags["paused"]:
                    return _text(409, "Printer is not paused.")
                if not resume and not flags["printing"]:
                    return _text(409, "Printer is not printing.")
                await (found.resume_print() if resume else found.pause_print())
            else:
                return _text(400, f"Unknown command '{command}'.")
        except Exception as err:  # noqa: BLE001 - the library raises its own kinds
            return _failure(err)
        await coordinator.force_state_update()
        return web.Response(status=204)


def _target(value, maximum: float) -> int | None:
    """A target temperature: a finite number from 0 to the most the printer allows."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(value) if 0 <= value <= maximum else None


class HeaterView(_OctoView):
    """POST /api/printer/tool and /api/printer/bed: set a target."""

    def __init__(self, heater: str) -> None:
        self.heater = heater
        self.path = f"/api/printer/{heater}"
        super().__init__()
        self.name += ":heater"

    async def post(self, request: web.Request, printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request, admin=True)
        coordinator, found = _printer(hass, printer)
        try:
            body = await request.json()
        except ValueError:
            return _text(400, "Expected a JSON body.")
        if not isinstance(body, dict) or body.get("command") != "target":
            return _text(400, "Only the 'target' command is supported.")
        if not found.printer_online:
            return _text(409, "Printer is not operational")
        if self.heater == "tool":
            targets = body.get("targets")
            value = targets.get("tool0") if isinstance(targets, dict) else None
            ceiling = found.latest_project_temp_max_nozzle or _DEFAULT_MAX_NOZZLE
        else:
            value, ceiling = body.get("target"), (
                found.latest_project_temp_max_hotbed or _DEFAULT_MAX_BED)
        target = _target(value, ceiling)
        if target is None:
            return _text(400, f"The target must be a number from 0 to {ceiling}.")
        try:
            await found.set_target_temperature(
                **{"target_nozzle_temp" if self.heater == "tool" else "target_hotbed_temp": target})
        except Exception as err:  # noqa: BLE001 - the library raises its own kinds
            return _failure(err)
        await coordinator.force_state_update()
        return web.Response(status=204)


class UploadView(_OctoView):
    """POST /api/files/{location}: receive a sliced file and print it."""

    path = "/api/files/{location}"

    async def post(self, request: web.Request, location: str,
                   printer: str | None = None) -> web.Response:
        hass = request.app[KEY_HASS]
        _authorize(hass, request, admin=True)
        if location not in ("local", "sdcard"):
            return _text(404, f"Unknown location '{location}'.")
        coordinator, found = _printer(hass, printer)
        if not request.content_type.startswith("multipart/"):
            return _text(415, "Expected multipart/form-data upload.")
        if (request.content_length is not None
                and request.content_length > MAX_FILE_BYTES + 1024 * 1024):
            return _text(413, "The file is too large.")

        directory = Path(await hass.async_add_executor_job(tempfile.mkdtemp, "anycubic-octo-"))
        try:
            try:
                fields, path = await _receive(hass, request, directory)
            except _TooLarge:
                return _text(413, "The file is too large.")
            except ValueError as err:
                return _text(400, str(err))
            except (BadHttpMessage, ClientPayloadError) as err:
                return _text(400, f"Malformed upload request: {err}")
            if path is None:
                return _text(400, "No file in the upload.")
            if fields.get("print", "").strip().lower() not in _TRUE_VALUES:
                return _text(400, "Storing a file without printing it is not supported: "
                                  "use 'Upload and Print'.")
            if path.suffix.lower() != ".gcode":
                return _text(400, "Only .gcode files can be printed.")
            if not found.printer_online:
                return _text(409, "Printer is not operational")
            if found.is_busy or found.latest_project_print_in_progress:
                return _text(409, "The printer is busy. Try again when the current job ends.")
            contents = await hass.async_add_executor_job(path.read_bytes)
            try:
                await found.print_and_upload_no_cloud_save(
                    file_name=path.name, file_bytes=contents)
            except Exception as err:  # noqa: BLE001 - the library raises its own kinds
                return _failure(err)
            await coordinator.force_state_update()
        finally:
            await asyncio.shield(hass.async_add_executor_job(_remove, directory))

        resource = f"{str(request.url).rstrip('/')}/{quote(path.name, safe='')}"
        return self.json(
            {"done": True, "effectivePrint": True, "files": {location: {
                "name": path.name, "path": path.name, "display": path.name,
                "origin": location, "refs": {"resource": resource}}}},
            status_code=201, headers={"Location": resource})


def async_setup_octoprint(hass: HomeAssistant) -> None:
    """Register the OctoPrint-compatible views, once for all printers."""
    for view in (VersionView, ServerView, ConnectionView, SettingsView, ProfilesView,
                 PrinterView, JobView, UploadView):
        hass.http.register_view(view())
    for heater in ("tool", "bed"):
        hass.http.register_view(HeaterView(heater))


# --- upload ------------------------------------------------------------------------------


def _remove(directory: Path) -> None:
    with contextlib.suppress(OSError):
        shutil.rmtree(directory)


def _safe_name(raw: str) -> str:
    """The file's own name: no directories, no control characters, never hidden or empty."""
    name = Path(raw.replace("\\", "/")).name.strip()
    name = "".join(ch for ch in name if ch.isprintable())
    if not name or name.startswith("."):
        raise ValueError("The file's name is not usable.")
    return name


async def _receive(hass: HomeAssistant, request: web.Request,
                   directory: Path) -> tuple[dict[str, str], Path | None]:
    """Stream the multipart body: small fields into a dict, the file to disk."""
    reader = await request.multipart()
    fields: dict[str, str] = {}
    saved: Path | None = None
    parts = 0
    while (part := await reader.next()) is not None:
        parts += 1
        if parts > _MAX_PARTS:
            raise ValueError("Too many fields in the upload.")
        if not isinstance(part, BodyPartReader):
            continue
        if part.name == "file":
            if saved is not None:
                raise ValueError("More than one file in one upload is not supported.")
            saved = directory / _safe_name(part.filename or "upload.gcode")
            handle = await hass.async_add_executor_job(saved.open, "wb")
            size = 0
            try:
                while chunk := await part.read_chunk(_CHUNK):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise _TooLarge
                    await hass.async_add_executor_job(handle.write, chunk)
            finally:
                await asyncio.shield(hass.async_add_executor_job(handle.close))
        elif part.name in _ALLOWED_FIELDS:
            buffer = bytearray()
            while chunk := await part.read_chunk(_FIELD_CHUNK):
                buffer.extend(chunk)
                if len(buffer) > _MAX_FIELD_BYTES:
                    raise ValueError(f"The field '{part.name}' is too large.")
            fields[part.name] = buffer.decode("utf-8", "replace")
        else:
            await part.release()
    return fields, saved
