"""The OctoPrint-compatible API: authorization, state documents, upload and job control."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from aiohttp import FormData
from anycubic_cloud_api import AnycubicPrinter
from helpers import PRINTER_ID, setup_entry

from custom_components.anycubic_cloud import octoprint as octo

BASE = octo.URL_BASE
GCODE = "; sliced\nG28\nG1 X10\n"


@pytest.fixture
async def api(hass, hass_client_no_auth, hass_admin_user, mock_entry, mock_api):
    await setup_entry(hass, mock_entry)
    _, printer = mock_api
    refresh = await hass.auth.async_create_refresh_token(
        hass_admin_user, client_name="slicer", access_token_expiration=timedelta(days=3650),
        token_type="long_lived_access_token")
    key = {"X-Api-Key": hass.auth.async_create_access_token(refresh)}
    return type("Api", (), {"client": await hass_client_no_auth(), "key": key,
                            "printer": printer, "hass": hass, "entry": mock_entry})


def _state(**props):
    """Patch printer properties on the class (the printer uses __slots__)."""
    values = {"printer_online": True, "latest_project_print_in_progress": False,
              "latest_project_print_is_paused": False, "is_busy": False, **props}
    patches = [patch.object(AnycubicPrinter, name, new_callable=PropertyMock,
                            return_value=value) for name, value in values.items()]
    return patches


@pytest.fixture
def state():
    started = []

    def apply(**props):
        for patcher in _state(**props):
            started.append(patcher)
            patcher.start()

    yield apply
    for patcher in reversed(started):
        patcher.stop()


def _upload(print_=True, name="part.gcode", body=GCODE):
    form = FormData(quote_fields=False)
    form.add_field("file", body.encode(), filename=name, content_type="application/octet-stream")
    form.add_field("print", "true" if print_ else "false")
    return form


async def test_version_needs_a_token(api):
    assert (await api.client.get(f"{BASE}/api/version")).status == 401
    assert (await api.client.get(f"{BASE}/api/version", headers={"X-Api-Key": "no"})).status == 401
    ok = await api.client.get(f"{BASE}/api/version", headers=api.key)
    assert ok.status == 200 and "OctoPrint" in (await ok.json())["text"]
    assert (await api.client.get(f"{BASE}//api/version", headers=api.key)).status == 200
    bearer = {"Authorization": f"Bearer {api.key['X-Api-Key']}"}
    assert (await api.client.get(f"{BASE}/api/server", headers=bearer)).status == 200


async def test_printer_and_job_documents(api, state):
    state(latest_project_print_in_progress=True, latest_project_name="benchy.gcode",
          latest_project_progress_percentage=40, latest_project_print_time_elapsed_minutes=20,
          latest_project_print_time_remaining_minutes=30)
    job = await (await api.client.get(f"{BASE}/api/job", headers=api.key)).json()
    assert job["state"] == "Printing"
    assert job["progress"] == {"completion": 40.0, "filepos": None, "printTime": 1200,
                               "printTimeLeft": 1800}
    assert job["job"]["file"]["name"] == "benchy.gcode"
    printer = await (await api.client.get(f"{BASE}/api/printer", headers=api.key)).json()
    assert printer["state"]["flags"]["printing"] is True
    assert "tool0" in printer["temperature"]


async def test_idle_and_offline(api, state):
    state()
    job = await (await api.client.get(f"{BASE}/api/job", headers=api.key)).json()
    assert job["state"] == "Operational" and job["progress"]["completion"] is None
    state(printer_online=False)
    assert (await api.client.get(f"{BASE}/api/printer", headers=api.key)).status == 409
    job = await (await api.client.get(f"{BASE}/api/job", headers=api.key)).json()
    assert job["state"] == "Offline"


async def test_printer_selected_by_id(api):
    assert (await api.client.get(f"{BASE}/{PRINTER_ID}/api/job", headers=api.key)).status == 200
    assert (await api.client.get(f"{BASE}/nope/api/job", headers=api.key)).status == 404


async def test_settings_advertise_the_printer_camera(api):
    coordinator = api.entry.runtime_data
    with patch.object(type(coordinator), "camera_stream_url", create=True,
                      return_value="http://kobra.internal:18088/flv"):
        settings = await (await api.client.get(f"{BASE}/api/settings", headers=api.key)).json()
    assert settings["webcam"]["webcamEnabled"] is True
    assert settings["webcam"]["streamUrl"] == "http://kobra.internal:18088/flv"
    with patch.object(type(coordinator), "camera_stream_url", create=True, return_value=None):
        settings = await (await api.client.get(f"{BASE}/api/settings", headers=api.key)).json()
    assert settings["webcam"]["webcamEnabled"] is False


async def test_upload_and_print(api, state):
    state()
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", AsyncMock()) as send:
        resp = await api.client.post(f"{BASE}/api/files/local", data=_upload(), headers=api.key)
    assert resp.status == 201, await resp.text()
    body = await resp.json()
    assert body["done"] is True and body["files"]["local"]["name"] == "part.gcode"
    assert send.await_args.kwargs == {"file_name": "part.gcode", "file_bytes": GCODE.encode()}


async def test_upload_without_print_is_refused(api, state):
    state()
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", AsyncMock()) as send:
        resp = await api.client.post(f"{BASE}/api/files/local", data=_upload(False),
                                     headers=api.key)
    assert resp.status == 400
    send.assert_not_awaited()


async def test_upload_refused_when_busy_or_not_gcode(api, state):
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", AsyncMock()) as send:
        state(latest_project_print_in_progress=True)
        busy = await api.client.post(f"{BASE}/api/files/local", data=_upload(), headers=api.key)
        assert busy.status == 409
        state(latest_project_print_in_progress=False)
        bad = await api.client.post(f"{BASE}/api/files/local", headers=api.key,
                                    data=_upload(name="part.stl"))
        assert bad.status == 400
    send.assert_not_awaited()


async def test_upload_failure_does_not_leak_the_error(api, state):
    state()
    boom = AsyncMock(side_effect=Exception("token=SECRET"))
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", boom):
        resp = await api.client.post(f"{BASE}/api/files/local", data=_upload(), headers=api.key)
    assert resp.status == 502 and "SECRET" not in await resp.text()


async def test_control_needs_admin(api, hass, hass_read_only_user, state):
    state()
    refresh = await hass.auth.async_create_refresh_token(
        hass_read_only_user, client_name="ro", access_token_expiration=timedelta(days=1),
        token_type="long_lived_access_token")
    key = {"X-Api-Key": hass.auth.async_create_access_token(refresh)}
    assert (await api.client.get(f"{BASE}/api/job", headers=key)).status == 200
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", AsyncMock()) as send:
        resp = await api.client.post(f"{BASE}/api/files/local", data=_upload(), headers=key)
    assert resp.status == 403
    send.assert_not_awaited()
    assert (await api.client.post(f"{BASE}/api/job", json={"command": "cancel"},
                                  headers=key)).status == 403


async def test_upload_name_cannot_escape(api, state):
    state()
    with patch.object(AnycubicPrinter, "print_and_upload_no_cloud_save", AsyncMock()) as send:
        resp = await api.client.post(f"{BASE}/api/files/local", headers=api.key,
                                     data=_upload(name="../../etc/evil.gcode"))
    assert resp.status == 201, await resp.text()
    assert send.await_args.kwargs["file_name"] == "evil.gcode"


async def test_job_commands(api, state):
    url = f"{BASE}/api/job"
    with patch.object(AnycubicPrinter, "pause_print", AsyncMock()) as pause, \
            patch.object(AnycubicPrinter, "resume_print", AsyncMock()) as resume, \
            patch.object(AnycubicPrinter, "cancel_print", AsyncMock()) as cancel:
        state()
        for command in ({"command": "cancel"}, {"command": "pause"}, {"command": "start"}):
            assert (await api.client.post(url, json=command, headers=api.key)).status == 409
        assert (await api.client.post(url, json={"command": "bogus"}, headers=api.key)
                ).status == 400
        state(latest_project_print_in_progress=True)
        assert (await api.client.post(url, json={"command": "pause", "action": "pause"},
                                      headers=api.key)).status == 204
        pause.assert_awaited_once()
        assert (await api.client.post(url, json={"command": "cancel"}, headers=api.key)
                ).status == 204
        cancel.assert_awaited_once()
        state(latest_project_print_in_progress=True, latest_project_print_is_paused=True)
        assert (await api.client.post(url, json={"command": "pause", "action": "resume"},
                                      headers=api.key)).status == 204
        resume.assert_awaited_once()


async def test_set_targets(api, state):
    state()
    with patch.object(AnycubicPrinter, "set_target_temperature", AsyncMock()) as heat:
        tool = await api.client.post(f"{BASE}/api/printer/tool", headers=api.key,
                                     json={"command": "target", "targets": {"tool0": 200}})
        bed = await api.client.post(f"{BASE}/api/printer/bed", headers=api.key,
                                    json={"command": "target", "target": 60})
        assert tool.status == bed.status == 204
        assert [c.kwargs for c in heat.await_args_list] == [
            {"target_nozzle_temp": 200}, {"target_hotbed_temp": 60}]
        for body in ({"command": "target", "target": -5}, {"command": "target", "target": 9999},
                     {"command": "target", "target": "hot"}, {"command": "offset"}):
            resp = await api.client.post(f"{BASE}/api/printer/bed", json=body, headers=api.key)
            assert resp.status == 400
        assert heat.await_count == 2
