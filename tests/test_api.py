"""UDP client: sender check and reconnection after a lost socket (no real socket)."""
import asyncio
import json

import pytest

from custom_components.marstek_local_api.api import MarstekAPIError, MarstekUDPClient

HOST = "192.0.2.10"  # TEST-NET-1, never reached


@pytest.fixture(autouse=True)
def _simulated_time(vtime):
    """No real waits: windows, resends and pacing run on simulated time."""
    return vtime


class FakeTransport:
    """Answers every command from ``answer_from`` on the next loop turn."""

    def __init__(self, protocol, answer_from):
        self.protocol = protocol
        self.answer_from = answer_from
        self.sent = []
        self.closed = False

    def sendto(self, data, addr):
        self.sent.append((json.loads(data), addr))
        msg_id = json.loads(data)["id"]
        reply = json.dumps({"id": msg_id, "result": {"mode": "Auto"}}).encode()
        asyncio.get_running_loop().call_soon(
            self.protocol.datagram_received, reply, (self.answer_from, 30000)
        )

    def get_extra_info(self, _name):
        return None

    def close(self):
        self.closed = True


class Endpoints(list):
    """Transports created by the patched loop; answers come from answer_from."""

    answer_from = HOST


@pytest.fixture
async def endpoints(monkeypatch):
    """Replace socket creation on the running loop."""
    created = Endpoints()

    async def create_datagram_endpoint(factory, **_kwargs):
        await asyncio.sleep(0)  # the real call yields to the loop too
        protocol = factory()
        transport = FakeTransport(protocol, created.answer_from)
        created.append(transport)
        return transport, protocol

    monkeypatch.setattr(
        asyncio.get_running_loop(), "create_datagram_endpoint", create_datagram_endpoint
    )
    return created


class Recorder(list):
    def __call__(self, message, addr):
        self.append((message, addr))


async def test_datagram_from_other_address_ignored():
    client = MarstekUDPClient(None, host=HOST)
    handler = Recorder()
    client.register_handler(handler)
    await client._handle_message(b'{"id": 1}', ("192.0.2.11", 30000))
    assert handler == []
    await client._handle_message(b'{"id": 1}', (HOST, 30000))
    assert len(handler) == 1


async def test_discovery_client_not_filtered():
    client = MarstekUDPClient(None, host=None)
    handler = Recorder()
    client.register_handler(handler)
    await client._handle_message(b'{"id": 0}', ("192.0.2.11", 30000))
    assert len(handler) == 1


async def test_answer_from_other_battery_is_not_accepted(endpoints):
    endpoints.answer_from = "192.0.2.99"
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    result = await client.send_command("ES.GetMode", timeout=0.05, max_attempts=1)
    assert result is None


async def test_connection_lost_then_command_reconnects(endpoints, caplog):
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    assert await client.send_command("ES.GetMode") == {"mode": "Auto"}
    assert len(endpoints) == 1
    old_protocol = client.protocol
    old_protocol.connection_lost(OSError("network down"))
    assert client.transport is None and client.protocol is None and not client._connected
    assert "network down" in caplog.text
    assert await client.send_command("ES.GetMode") == {"mode": "Auto"}
    assert len(endpoints) == 2
    # A late notification from the old socket does not drop the new one.
    old_protocol.connection_lost(None)
    assert client._connected and client.transport is endpoints[1]


@pytest.mark.parametrize("host", [" 192.0.2.10 ", "::ffff:192.0.2.10"])
async def test_configured_ip_is_normalised(host):
    client = MarstekUDPClient(None, host=host)
    handler = Recorder()
    client.register_handler(handler)
    await client._handle_message(b'{"id": 1}', (HOST, 30000))
    assert len(handler) == 1
    await client._handle_message(b'{"id": 1}', ("192.0.2.11", 30000))
    assert len(handler) == 1


async def test_host_name_is_not_filtered():
    """A battery configured by name answers from its IP: never drop it."""
    client = MarstekUDPClient(None, host="venus-salon.local")
    handler = Recorder()
    client.register_handler(handler)
    await client._handle_message(b'{"id": 1}', (HOST, 30000))
    assert len(handler) == 1


async def test_concurrent_commands_after_lost_socket_open_one(endpoints):
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    await client.send_command("ES.GetMode")
    client.protocol.connection_lost(None)
    results = await asyncio.gather(
        client.send_command("ES.GetMode"), client.send_command("ES.GetStatus"),
    )
    assert results == [{"mode": "Auto"}, {"mode": "Auto"}]
    assert len(endpoints) == 2  # one new socket, not one per command


async def test_closed_client_never_reopens(endpoints):
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    await client.send_command("ES.GetMode")
    await client.disconnect()
    with pytest.raises(MarstekAPIError, match="closed"):
        await client.send_command("ES.GetMode")
    with pytest.raises(MarstekAPIError, match="closed"):
        await client.connect()
    assert len(endpoints) == 1 and client.transport is None


async def test_command_pending_at_unload_does_not_reopen(endpoints):
    """A read-back queued behind the lock when the entry is unloaded."""
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    await client.send_command("ES.GetMode")
    client.protocol.connection_lost(None)  # socket gone, next command would reconnect
    async with client._command_lock:
        pending = asyncio.create_task(client.send_command("ES.GetMode"))
        await asyncio.sleep(0)
        await client.disconnect()
    with pytest.raises(MarstekAPIError, match="closed"):
        await pending
    assert len(endpoints) == 1


async def test_disconnect_while_opening_closes_new_socket(endpoints):
    client = MarstekUDPClient(None, host=HOST, request_delay=0)
    opening = asyncio.create_task(client.connect())
    await asyncio.sleep(0)  # inside create_datagram_endpoint
    await client.disconnect()
    with pytest.raises(MarstekAPIError, match="closed"):
        await opening
    assert endpoints[0].closed and client.transport is None and not client._connected
