"""Event marstek_local_api_mode_changed: commanded, not commanded, passive end."""
import logging

import pytest

from custom_components.marstek_local_api.const import EVENT_MODE_CHANGED
from fakes import FakeApi, make, run


@pytest.fixture
async def setup(hass):
    events = []
    hass.bus.async_listen(EVENT_MODE_CHANGED, events.append)
    api = FakeApi(mode={"mode": "Auto"})
    c = make(hass, api)
    await run(c)
    await hass.async_block_till_done()
    return api, c, events


async def _read_mode(hass, c):
    await c.async_poll_mode()
    await hass.async_block_till_done()


async def test_no_event_at_first_read_nor_without_change(hass, setup):
    api, c, events = setup
    await _read_mode(hass, c)
    assert events == []


async def test_commanded_change(hass, setup, caplog):
    api, c, events = setup
    api.values["mode"] = {"mode": "Passive"}
    with caplog.at_level(logging.INFO):
        await c.async_set_mode({"mode": "Passive", "passive_cfg": {"power": -800, "cd_time": 900}})
        await hass.async_block_till_done()  # read-back
    assert len(events) == 1
    data = events[0].data
    assert data["from_mode"] == "Auto" and data["to_mode"] == "Passive"
    assert data["commanded"] is True and data["passive_expired"] is False
    assert data["last_command_mode"] == "Passive"
    assert data["device_mac"] == "aa" and data["host"] == FakeApi.host
    assert data["soc"] == 26 and data["ongrid_power"] == 312
    assert data["seconds_since_command"] < 120
    assert "not commanded" not in caplog.text


async def test_not_commanded_change_is_logged(hass, setup, caplog):
    api, c, events = setup
    api.values["mode"] = {"mode": "Auto"}
    await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}}, read_back=False)
    api.values["mode"] = {"mode": "AI"}  # changed from the app
    with caplog.at_level(logging.INFO):
        await _read_mode(hass, c)
    assert len(events) == 1
    data = events[0].data
    assert data["commanded"] is False and data["passive_expired"] is False
    assert data["last_command_mode"] == "Auto"
    assert "Mode change not commanded by Home Assistant: aa Auto -> AI" in caplog.text


async def test_old_command_is_not_commanded(hass, setup):
    api, c, events = setup
    await c.async_set_mode({"mode": "Manual", "manual_cfg": {}}, read_back=False)
    api.values["mode"] = {"mode": "Auto"}  # the battery did not apply it
    await _read_mode(hass, c)  # first read since the command: still Auto
    c._last_command["monotonic"] -= 300
    api.values["mode"] = {"mode": "Manual"}  # changed later, elsewhere
    await _read_mode(hass, c)
    assert events[0].data["commanded"] is False


async def test_passive_expired(hass, setup, caplog):
    api, c, events = setup
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode({"mode": "Passive", "passive_cfg": {"power": 500, "cd_time": 60}})
    await hass.async_block_till_done()
    events.clear()
    c._last_command["monotonic"] -= 61
    api.values["mode"] = {"mode": "Auto"}  # passive period over
    with caplog.at_level(logging.INFO):
        await _read_mode(hass, c)
    assert len(events) == 1
    data = events[0].data
    assert data["from_mode"] == "Passive" and data["to_mode"] == "Auto"
    assert data["commanded"] is False and data["passive_expired"] is True
    assert "not commanded" not in caplog.text


async def test_spontaneous_switch_seen_despite_frequent_commands(hass, setup, caplog):
    """Passive commanded every minute, battery back to Auto by itself."""
    api, c, events = setup
    passive = {"mode": "Passive", "passive_cfg": {"power": -1000, "cd_time": 300}}
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(passive)
    await hass.async_block_till_done()
    events.clear()
    for _ in range(9):  # one command a minute, the battery switches meanwhile
        for stamps in (c.category_last_read, c.category_last_updated):
            for category in stamps:
                stamps[category] -= 60
        await c.async_set_mode(passive)
    api.values["mode"] = {"mode": "Auto"}
    with caplog.at_level(logging.INFO):
        api.calls.clear()
        await run(c)  # periodic poll: mode due 540 s after the last read
        await hass.async_block_till_done()
    assert api.calls == ["es", "bat", "em", "mode"]
    assert [(e.data["from_mode"], e.data["to_mode"]) for e in events] == [("Passive", "Auto")]
    assert events[0].data["commanded"] is False
    assert events[0].data["passive_expired"] is False
    assert "Mode change not commanded by Home Assistant: aa Passive -> Auto" in caplog.text


async def test_late_answer_to_set_mode_is_a_commanded_change(hass, setup):
    """The battery applied a mode change reported "did not answer": the
    change read next is attributed to that command, not to the app."""
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    api, c, events = setup
    api.set_result = None  # no answer in time
    passive = {"mode": "Passive", "passive_cfg": {"power": -800, "cd_time": 600}}
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await c.async_set_mode(passive)
    api.values["mode"] = {"mode": "Passive"}  # it was applied
    api.on_late_set_mode(passive, True)  # the late answer arrives
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [(e.data["to_mode"], e.data["commanded"], e.data["last_command_mode"])
            for e in events] == [("Passive", True, "Passive")]


async def test_unconfirmed_command_too_old_is_not_commanded(hass, setup):
    """Auto commanded, ES.GetMode silent for 2 h, then Auto read: not this command."""
    api, c, events = setup
    api.values["mode"] = {"mode": "Passive"}
    await _read_mode(hass, c)
    events.clear()
    await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}}, read_back=False)
    api.values["mode"] = None  # ES.GetMode silent
    await _read_mode(hass, c)
    c._last_command["monotonic"] -= 7200
    api.values["mode"] = {"mode": "Auto"}
    await _read_mode(hass, c)
    assert [(e.data["to_mode"], e.data["commanded"]) for e in events] == [("Auto", False)]



async def test_late_refusal_is_not_a_command(hass, setup):
    """The battery refused, late: reachable again, but no command remembered."""
    api, c, events = setup
    c.last_message_timestamp -= 3600
    api.calls.clear()
    c._on_late_set_mode({"mode": "Passive", "passive_cfg": {}}, False)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert c._last_command is None and not c._mode_unconfirmed
    assert c.is_reachable
    assert api.calls == []  # no read-back


async def test_error_answer_to_a_mode_change_is_a_refusal(hass, setup):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.marstek_local_api.api import MarstekResponseError

    api, c, events = setup
    c.last_message_timestamp -= 3600
    api.set_result = MarstekResponseError("API error -32603: busy")
    with pytest.raises(HomeAssistantError, match="refused") as err:
        await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}})
    assert "did not answer" not in str(err.value)
    assert c.is_reachable  # an error answer is an answer
