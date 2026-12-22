"""Lot 2, function B: fast resends of the same frame inside one wait window."""
import asyncio
import json

import pytest

from custom_components.marstek_local_api.api import MarstekAPIError, MarstekUDPClient
from custom_components.marstek_local_api.const import FIRST_POLL_TIMEOUT
from custom_components.marstek_local_api.coordinator import _command_diagnostics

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
        return [t for t, m in self.sent if method is None or m["method"] == method]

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
    assert vtime.now == 6  # one window of 6 s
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
    assert vtime.now == 2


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
    assert transports[0].times() == [0, 2, 4] and vtime.now == 5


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
