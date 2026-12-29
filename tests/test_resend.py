"""Lot 2, function B: fast resends of the same frame inside one wait window."""
import asyncio
import json

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.marstek_local_api import api, services
from custom_components.marstek_local_api.api import MarstekAPIError, MarstekUDPClient
from custom_components.marstek_local_api.const import FIRST_POLL_TIMEOUT
from custom_components.marstek_local_api.coordinator import _command_diagnostics
from fakes import make

HOST = "192.0.2.10"


class ScriptedTransport:
    """Records each frame (simulated time, message); ``script`` gives the replies.

    ``script(frame_number_for_this_id, message, transport)`` returns the list
    of datagrams (dicts) delivered right away.
    """

    def __init__(self, protocol, vtime, script):
        self.protocol = protocol
        self.vtime = vtime
        self.script = script
        self.sent: list[tuple[float, dict]] = []

    def sendto(self, data, addr):
        message = json.loads(data)
        self.sent.append((self.vtime.now, message))
        frame = sum(1 for _t, m in self.sent if m["id"] == message["id"])
        for reply in self.script(frame, message, self):
            asyncio.get_running_loop().call_soon(
                self.protocol.datagram_received, json.dumps(reply).encode(), (HOST, 30000)
            )

    def times(self, method=None):
        return [t - self.vtime.START for t, m in self.sent if method is None or m["method"] == method]

    def get_extra_info(self, _name):
        return None

    def close(self):
        pass


def ok(message, result=None):
    return {"id": message["id"], "src": "VenusE 3.0-bc2a33000001",
            "result": result or {"method": message["method"]}}


@pytest.fixture
def battery(vtime, monkeypatch):
    """Factory: client on a scripted battery, simulated time."""
    transports = []

    def make_client(script, request_delay=0.0):
        async def create_datagram_endpoint(factory, **_kwargs):
            protocol = factory()
            transport = ScriptedTransport(protocol, vtime, script)
            transports.append(transport)
            return transport, protocol

        monkeypatch.setattr(
            asyncio.get_running_loop(), "create_datagram_endpoint", create_datagram_endpoint
        )
        client = MarstekUDPClient(None, host=HOST, request_delay=request_delay)
        monkeypatch.setattr(client, "_compute_backoff_delay", lambda attempt: 1.5)
        return client, transports

    return make_client


def never(frame, message, transport):
    return []


async def test_frames_resent_every_2s_with_same_id(battery, vtime):
    client, transports = battery(never)
    assert await client.send_command("ES.GetStatus") is None
    transport = transports[0]
    assert transport.times() == [0, 2, 4]
    assert len({m["id"] for _t, m in transport.sent}) == 1
    assert vtime.elapsed() == 6  # one window of 6 s
    stats = client.get_command_stats("ES.GetStatus")
    assert stats["total_resends"] == 2 and stats["total_timeouts"] == 1
    assert stats["total_attempts"] == 1


async def test_answer_to_second_frame_accepted_then_no_resend(battery, vtime):
    client, transports = battery(lambda frame, m, t: [ok(m)] if frame == 2 else [])
    assert await client.send_command("ES.GetStatus") == {"method": "ES.GetStatus"}
    assert transports[0].times() == [0, 2]  # nothing after the answer
    stats = client.get_command_stats("ES.GetStatus")
    assert stats["last_latency"] == 2  # measured from the first frame
    assert stats["last_resends"] == 1 and stats["total_success"] == 1
    await asyncio.sleep(0)
    assert vtime.elapsed() == 2


async def test_duplicate_answer_ignored(battery):
    # Both frames answered: the answer to the first arrives late, with the second.
    client, transports = battery(
        lambda frame, m, t: [ok(m, {"n": 1}), ok(m, {"n": 2})] if frame == 2 else []
    )
    assert await client.send_command("ES.GetStatus") == {"n": 1}
    for _ in range(5):
        await asyncio.sleep(0)
    stats = client.get_command_stats("ES.GetStatus")
    assert stats["duplicate_responses"] == 1 and stats["total_success"] == 1


async def test_late_duplicate_during_next_command(battery):
    previous = []

    def script(frame, message, transport):
        if message["method"] == "ES.GetStatus":
            previous.append(message)
            return [ok(message)]
        # The next command's frame crosses a late copy of the previous answer.
        return [ok(previous[0], {"stale": True}), ok(message, {"mode": "Auto"})]

    client, _transports = battery(script)
    await client.send_command("ES.GetStatus")
    assert await client.send_command("ES.GetMode") == {"mode": "Auto"}
    for _ in range(5):
        await asyncio.sleep(0)
    assert client.get_command_stats("ES.GetStatus")["duplicate_responses"] == 1
    assert client.get_command_stats("ES.GetMode")["duplicate_responses"] == 0
    assert client.get_command_stats("ES.GetMode")["total_success"] == 1


async def test_request_delay_between_distinct_commands(battery):
    client, transports = battery(lambda f, m, t: [ok(m)] if f == 3 else [], request_delay=5)
    await client.send_command("ES.GetStatus")  # answered at 4 s (3rd frame)
    await client.send_command("Bat.GetStatus")
    # Resends of one command are 2 s apart; the next command waits
    # request_delay after the end of the previous one.
    assert transports[0].times() == [0, 2, 4, 9, 11, 13]


async def test_never_two_frames_within_2s(battery):
    """A mode change right after a read answered on its last frame."""
    client, transports = battery(
        lambda f, m, t: [ok(m, {"set_result": True})] if f == 3 else [], request_delay=0
    )
    await client.send_command("ES.GetStatus")  # frames at 0, 2, 4; answered at 4
    assert await client.set_es_mode({"mode": "Auto"}) is True
    times = transports[0].times()
    assert times == [0, 2, 4, 6, 8, 10]
    assert all(b - a >= 2 for a, b in zip(times, times[1:]))


async def test_mode_change_two_windows_of_12s(battery):
    client, transports = battery(never)
    with pytest.raises(MarstekAPIError, match="No answer"):
        await client.set_es_mode({"mode": "Auto"})
    times = transports[0].times()
    # 6 frames per 12 s window, 1.5 s backoff between the two windows.
    assert times == [0, 2, 4, 6, 8, 10, 13.5, 15.5, 17.5, 19.5, 21.5, 23.5]
    assert len({m["id"] for _t, m in transports[0].sent}) == 1
    stats = client.get_command_stats("ES.SetMode")
    assert stats["total_attempts"] == 2 and stats["total_resends"] == 10


async def test_first_poll_window_of_5s(battery, vtime):
    client, transports = battery(never)
    assert await client.send_command("ES.GetStatus", timeout=FIRST_POLL_TIMEOUT, max_attempts=1) is None
    assert transports[0].times() == [0, 2, 4] and vtime.elapsed() == 5


async def test_resend_statistics_in_diagnostics(battery):
    client, _transports = battery(lambda f, m, t: [ok(m), ok(m)] if f == 2 else [])
    await client.send_command("ES.GetStatus")
    for _ in range(5):
        await asyncio.sleep(0)
    diagnostics = _command_diagnostics("es", client.get_command_stats("ES.GetStatus"))
    assert diagnostics["es_resend_total"] == 1
    assert diagnostics["es_duplicate_total"] == 1
    assert diagnostics["es_last_latency"] == 2
    assert "bc2a33000001" not in json.dumps(client.get_all_command_stats())


async def test_answer_during_the_pause_between_windows(battery):
    """Late answer to the 1st window, received during the backoff: no 2nd window frame."""
    holder = {}

    def backoff(attempt):
        transport = holder["transports"][0]
        message = transport.sent[-1][1]
        asyncio.get_running_loop().call_soon(
            transport.protocol.datagram_received,
            json.dumps(ok(message, {"set_result": True})).encode(), (HOST, 30000),
        )
        return 1.5

    client, transports = battery(never)
    holder.update(transports=transports)
    client._compute_backoff_delay = backoff
    assert await client.set_es_mode({"mode": "Auto"}) is True
    assert transports[0].times() == [0, 2, 4, 6, 8, 10]  # nothing at 13.5 s
    stats = client.get_command_stats("ES.SetMode")
    assert stats["total_success"] == 1 and stats["total_resends"] == 5


async def test_unload_during_a_window(battery):
    """Entry unloaded while a command waits: no more frame, "closed", no breaker failure."""
    client, transports = battery(never)
    command = asyncio.create_task(client.send_command("ES.GetStatus"))
    for _ in range(3):
        await asyncio.sleep(0)
    assert len(transports[0].sent) == 1
    await client.disconnect()
    with pytest.raises(MarstekAPIError, match="closed"):
        await command
    assert len(transports[0].sent) == 1
    assert client.consecutive_failures == 0 and not client._command_lock.locked()


@pytest.mark.parametrize("datagram", [b"[1, 2]", b'"text"', b'{"id": "7"}', b'{"result": {}}'])
async def test_datagram_without_message_id_ignored(battery, datagram):
    client, _transports = battery(never)
    seen = []
    client.register_handler(lambda message, addr: seen.append(message))
    await client._handle_message(datagram, (HOST, 30000))
    assert seen == []


async def test_request_delay_after_a_command_ending_at_time_zero(battery, vtime):
    vtime.now = 0.0  # loop clock at 0: the end of the command is still a time
    client, transports = battery(lambda f, m, t: [ok(m)], request_delay=5)
    await client.send_command("ES.GetStatus")
    await client.send_command("Bat.GetStatus")
    assert [t for t, _m in transports[0].sent] == [0, 5]


async def test_discovery_uses_the_client_clock(battery, vtime):
    client, _transports = battery(never)
    client.host = None
    client._sender = None
    await client.connect()
    assert await client.discover_devices(timeout=4) == []
    assert vtime.elapsed() == 6  # broadcasts at 0 and 2 s, then 2 s for late answers


def _trip(client, probing=False):
    """Breaker open (or half-open: probe interval elapsed)."""
    client._consecutive_failures = client.failures_before_unavailable
    client._tripped_at = api._now() - (client._probe_interval if probing else 0)


@pytest.mark.parametrize("probing", [False, True])
async def test_mode_change_to_a_silent_battery_one_slow_window(battery, vtime, probing):
    client, transports = battery(never)
    await client.connect()
    _trip(client, probing)
    assert client.is_available is probing
    with pytest.raises(MarstekAPIError, match="No answer"):
        await client.set_es_mode({"mode": "Passive"})
    assert transports[0].times() == [0, 4, 8] and vtime.elapsed() == 12


async def test_answer_in_degraded_window_closes_the_breaker(battery):
    client, transports = battery(lambda f, m, t: [ok(m, {"set_result": True})] if f == 3 else [])
    await client.connect()
    _trip(client)
    assert await client.set_es_mode({"mode": "Auto"}) is True
    assert transports[0].times() == [0, 4, 8]
    assert client.consecutive_failures == 0 and not client.breaker_tripped


async def test_late_answer_to_a_failed_mode_change(battery, caplog):
    """SetMode answered after it failed: counted as late (not duplicate), logged, owner told."""
    client, transports = battery(never)
    told = []
    client.on_late_set_mode = lambda config, applied: told.append((config, applied))
    with pytest.raises(MarstekAPIError, match="No answer"):
        await client.set_es_mode({"mode": "Passive"})
    late = json.dumps(ok(transports[0].sent[-1][1], {"set_result": True})).encode()
    with caplog.at_level("INFO"):
        await client._handle_message(late, (HOST, 30000))
        await client._handle_message(late, (HOST, 30000))  # and its duplicate
    stats = client.get_command_stats("ES.SetMode")
    assert stats["late_responses"] == 1 and stats["duplicate_responses"] == 1
    assert told == [({"mode": "Passive"}, True)]  # that command's configuration, applied
    assert "Late answer to ES.SetMode" in caplog.text
    assert _command_diagnostics("x", stats)["x_late_total"] == 1


async def test_late_answer_to_a_read_only_counted(battery, caplog):
    client, transports = battery(never)
    told = []
    client.on_late_set_mode = lambda config, applied: told.append((config, applied))
    await client.send_command("ES.GetStatus")
    late = json.dumps(ok(transports[0].sent[-1][1])).encode()
    await client._handle_message(late, (HOST, 30000))
    assert client.get_command_stats("ES.GetStatus")["late_responses"] == 1
    assert told == [] and "Late answer" not in caplog.text


async def test_json_rpc_error_not_resent(battery):
    client, transports = battery(
        lambda f, m, t: [{"id": m["id"], "error": {"code": -32602, "message": "bad params"}}]
    )
    with pytest.raises(MarstekAPIError, match="-32602"):
        await client.send_command("ES.GetStatus")
    assert transports[0].times() == [0]
    stats = client.get_command_stats("ES.GetStatus")
    assert stats["total_failures"] == 1 and stats["total_resends"] == 0


async def test_cancelled_during_a_window(battery):
    """Caller cancelled mid-window (entry unload): no more frame, lock free, no failure."""
    client, transports = battery(never)
    command = asyncio.create_task(client.send_command("ES.GetStatus"))
    for _ in range(3):
        await asyncio.sleep(0)
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(transports[0].sent) == 1
    assert not client._command_lock.locked() and client.consecutive_failures == 0


async def test_resends_on_the_real_event_loop(monkeypatch):
    """The real _now/_sleep/_wait, with a short resend interval."""
    monkeypatch.setattr(api, "RESEND_INTERVAL", 0.05)
    loop = asyncio.get_running_loop()
    sent = []

    class Transport:
        def sendto(self, data, addr):
            sent.append(loop.time())

        def get_extra_info(self, _name):
            return None

        def close(self):
            pass

    async def create_datagram_endpoint(factory, **_kwargs):
        return Transport(), factory()

    monkeypatch.setattr(loop, "create_datagram_endpoint", create_datagram_endpoint)
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    assert await client.send_command("ES.GetStatus", timeout=0.15) is None
    assert len(sent) == 3
    assert all(b - a >= 0.045 for a, b in zip(sent, sent[1:]))
    # The next command keeps the minimum gap after the last frame.
    await client.send_command("ES.GetStatus", timeout=0.01)
    assert len(sent) == 4 and sent[3] - sent[2] >= 0.045


async def test_two_seconds_after_the_last_frame_of_the_previous_client(battery, vtime):
    """Reload: the new client of a battery waits 2 s after the old client's last frame."""
    old, old_transports = battery(lambda f, m, t: [ok(m)])
    await old.send_command("ES.GetMode")  # frame at 0, answered
    await old.disconnect()
    vtime.now += 1.0  # the reload takes 1 s
    new, new_transports = battery(lambda f, m, t: [ok(m)])
    await new.send_command("Marstek.GetDevice")
    first = new_transports[-1].sent[0][0] - vtime.START
    assert first == 2  # not 1 s after the previous frame



@pytest.mark.parametrize("answer", [
    {"result": {"set_result": False}},
    {"error": {"code": -32602, "message": "bad params"}},
])
async def test_late_refusal_of_a_mode_change(battery, caplog, answer):
    """A late answer that refuses the mode: counted late, logged, owner told "refused"."""
    client, transports = battery(never)
    told = []
    client.on_late_set_mode = lambda config, applied: told.append((config, applied))
    with pytest.raises(MarstekAPIError, match="No answer"):
        await client.set_es_mode({"mode": "Passive"})
    late = {"id": transports[0].sent[-1][1]["id"], **answer}
    with caplog.at_level("INFO"):
        await client._handle_message(json.dumps(late).encode(), (HOST, 30000))
    assert told == [({"mode": "Passive"}, False)]
    assert client.get_command_stats("ES.SetMode")["late_responses"] == 1
    assert "Late refusal" in caplog.text


async def test_error_answer_raises_a_response_error(battery):
    from custom_components.marstek_local_api.api import MarstekResponseError

    client, _transports = battery(
        lambda f, m, t: [{"id": m["id"], "error": {"code": -32603, "message": "busy"}}]
    )
    with pytest.raises(MarstekResponseError, match="-32603"):
        await client.set_es_mode({"mode": "Auto"})


async def test_silent_battery_stops_the_manual_slots(hass, battery, vtime):
    """clear_manual_schedules: two windows for the first slot, not three minutes for ten."""
    client, _transports = battery(never, request_delay=2.0)
    device = make(hass, client)
    slots = [services._manual_config(slot, "00:00", "00:00", 0, 0, 0) for slot in range(10)]
    with pytest.raises(HomeAssistantError, match=r"slots: \[0, 1, 2, 3, 4, 5, 6, 7, 8, 9\]"):
        await services._async_write_slots(device, slots, "clear schedules for")
    assert vtime.elapsed() < 30
    await device.async_stop()
