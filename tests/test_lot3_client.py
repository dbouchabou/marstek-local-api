"""Lot 3, C6: error answers and unusable datagrams (UDP client)."""
import json

import pytest

from custom_components.marstek_local_api.api import MarstekResponseError, MarstekUDPClient


@pytest.fixture
def client(vtime, monkeypatch):
    """Client whose frames get the scripted datagrams (one list per frame)."""
    api = MarstekUDPClient(None, host="192.0.2.10", request_delay=0)
    api.frames = 0
    api.script = []

    async def connect():
        api._connected = True

    async def send(payload):
        msg_id = json.loads(payload)["id"]
        api.frames += 1
        for answer in api.script[api.frames - 1:api.frames]:
            data = answer if isinstance(answer, bytes) else json.dumps({"id": msg_id, **answer}).encode()
            await api._handle_message(data, ("192.0.2.10", 30000))

    monkeypatch.setattr(api, "connect", connect)
    monkeypatch.setattr(api, "_send_to_host", send)
    return api


@pytest.mark.parametrize("error", [{"code": -32603, "message": "busy"}, "busy", 5, ["x"], {}])
async def test_error_answer_closes_the_breaker(client, error):
    client._consecutive_failures = 3
    client._tripped_at = 0
    client.script = [{"error": error}]
    with pytest.raises(MarstekResponseError):
        await client.send_command("ES.GetStatus")
    assert client.frames == 1 and client.breaker_state == "closed"


@pytest.mark.parametrize("bad", [
    b"\xff\xfe\x00", b"[" * 200000, {"result": None}, {"result": [1]}, {"result": "ok"}, {},
])
async def test_unusable_answer_ignored(client, bad):
    client.script = [bad, {"result": {"set_result": True}}]
    assert await client.set_es_mode({"mode": "Auto"}) is True
    assert client.frames == 2  # sent again, then answered


async def test_null_error_is_no_error(client):
    client.script = [{"error": None, "result": {"bat_soc": 5}}]
    assert await client.send_command("ES.GetStatus") == {"bat_soc": 5}


async def test_late_unusable_answer_raises_nothing(client):
    told = []
    client.on_late_set_mode = lambda config, applied: told.append(applied)
    with pytest.raises(Exception, match="No answer"):
        await client.set_es_mode({"mode": "Auto"})
    for answer, expected in (({"result": 3}, []), ({"error": "busy"}, [False])):
        data = json.dumps({"id": client._msg_id_counter, **answer}).encode()
        await client._handle_message(data, ("192.0.2.10", 30000))
        assert told == expected
