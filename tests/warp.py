"""Virtual-time asyncio loop and simulated batteries under the REAL client and coordinator."""
import asyncio
import json
import random
import selectors

from homeassistant import config_entries
from homeassistant.setup import async_setup_component
from custom_components.marstek_local_api import api, coordinator as co, sanitize
from custom_components.marstek_local_api.const import DOMAIN
from conftest import _core


class _Sel(selectors.DefaultSelector):
    loop = None
    def select(self, timeout=None):
        ev = super().select(0)
        if ev or timeout == 0:
            return ev
        if timeout is None:
            return super().select(0.01)
        self.loop.vnow += timeout
        return ev


class Loop(asyncio.SelectorEventLoop):
    EPOCH = 1_800_000_000.0
    def __init__(self):
        sel = _Sel(); self.vnow = 1000.0; self.wall = 0.0
        super().__init__(sel); sel.loop = self
        self.batteries = {}; self.transports = []; self.errors = []
        self.set_exception_handler(lambda l, c: self.errors.append(c))
    def time(self): return self.vnow
    def run_in_executor(self, ex, func, *args):
        f = self.create_future()
        try: f.set_result(func(*args))
        except BaseException as e: f.set_exception(e)
        return f
    async def create_datagram_endpoint(self, factory, **kw):
        p = factory(); t = Transport(self, p); self.transports.append(t); return t, p


class Clock:
    def __init__(self, loop): self.l = loop
    def time(self): return self.l.EPOCH + self.l.vnow + self.l.wall
    def monotonic(self): return self.l.vnow


class Transport:
    def __init__(self, loop, protocol): self.loop, self.p, self.closed = loop, protocol, False
    def get_extra_info(self, n): return None
    def close(self): self.closed = True
    def sendto(self, data, addr):
        assert not self.closed
        self.loop.batteries[addr[0]].receive(self, json.loads(data))


class Battery:
    def __init__(self, loop, host, mac, fw=151, seed=0, loss=0.0, slow=0.0):
        self.loop, self.host, self.mac, self.fw = loop, host, mac, fw
        self.r = random.Random(seed); self.loss = loss; self.slow = slow
        self.mode, self.power, self.end = "Auto", 0.0, 0.0
        self.auto_power = 300.0; self.follow = True; self.soc = 50.0
        self.inp, self.out = 2_000_000.0, 1_000_000.0
        self.t = loop.time(); self.frozen_until = -1; self.queue = False
        self.frames = []; self.sets = []; self.mode_log = []; self.no_set = False; self.mute = set()
        self.errors = set(); self.offset = 0
    def grid(self):
        if self.mode == "Passive":
            return self.power if self.follow else 2490.0
        return self.auto_power
    def tick(self):
        now = self.loop.time()
        if self.mode == "Passive" and now > self.end: self.mode = "Auto"
        g = self.grid(); dt = (now - self.t) / 3600; self.t = now
        if g > 0: self.out += g * dt
        else: self.inp -= g * dt
    def receive(self, tr, m):
        now = self.loop.time(); self.frames.append((now, m["method"], m["id"]))
        if now < self.frozen_until:
            if self.queue: self.loop.call_at(self.frozen_until + .1, self.answer, tr, m)
            return
        if self.r.random() < self.loss: return
        self.answer(tr, m)
    def answer(self, tr, m):
        self.tick(); me = m["method"]; res = None
        if me in self.mute: return
        if me == "ES.SetMode":
            c = m["params"]["config"]; self.mode = c["mode"]
            if self.mode == "Passive":
                self.power = c["passive_cfg"]["power"]; self.end = self.loop.time() + c["passive_cfg"]["cd_time"]
            self.sets.append((self.loop.time(), c)); res = {"id": 0, "set_result": True}
        elif me == "ES.GetStatus":
            res = {"id": 0, "bat_soc": int(self.soc), "bat_cap": 5120, "pv_power": 0, "ongrid_power": self.grid(),
                   "offgrid_power": 0, "total_pv_energy": 0, "total_grid_output_energy": int(self.out),
                   "total_grid_input_energy": int(self.inp), "total_load_energy": 0}
        elif me == "ES.GetMode": res = {"id": 0, "mode": self.mode, "ongrid_power": self.grid()}
        elif me == "Bat.GetStatus": res = {"soc": int(self.soc), "bat_temp": 24, "bat_capacity": 2560, "rated_capacity": 5120, "charg_flag": True, "dischrg_flag": True}
        elif me == "EM.GetStatus": res = {"a_power": 1, "b_power": 1, "c_power": 1, "total_power": 3, "ct_state": 1}
        elif me == "Marstek.GetDevice": res = {"device": "VenusE 3.0", "ver": self.fw, "ble_mac": self.mac, "wifi_mac": self.mac}
        else: res = {"rssi": -50, "state": "connect"}
        msg = {"id": m["id"], "src": "x", "result": res}
        if me in self.errors: msg = {"id": m["id"], "error": {"code": -32603, "message": "busy"}}
        if self.r.random() < self.loss: return
        d = self.r.uniform(1, 4) if self.r.random() < .03 else self.r.uniform(.03, .4)
        def deliver():
            if not tr.closed: tr.p.datagram_received(json.dumps(msg).encode(), (self.host, 30000))
        self.loop.call_later(d, deliver)
        if self.r.random() < self.slow: self.loop.call_later(d + 2, deliver)  # duplicate


async def boot(loop, tmp, monkeypatch, n=1, scan=120, delay=5.0, **kw):
    clock = Clock(loop)
    for m in (co, api, sanitize): monkeypatch.setattr(m, "time", clock)
    hass = await _core(tmp, lambda h: config_entries.ConfigEntries(h, {}))
    assert await async_setup_component(hass, "homeassistant", {})
    bats = []
    for i in range(1, n + 1):
        b = Battery(loop, f"192.0.2.{i}", f"bc2a3300000{i}", seed=i, **kw); loop.batteries[b.host] = b; bats.append(b)
    entry = config_entries.ConfigEntry(version=1, minor_version=1, domain=DOMAIN, title="M", source="user",
        data={"devices": [{"host": b.host, "port": 30000, "ble_mac": b.mac, "device": "VenusE 3.0", "firmware": 151} for b in bats]},
        options={"scan_interval": scan, "request_delay": delay}, unique_id="w", discovery_keys={}, subentries_data=None)
    await hass.config_entries.async_add(entry)
    return hass, entry, bats


def coords(entry): return list(entry.runtime_data.coordinator.device_coordinators.values())


def passive(p, cd=300): return {"mode": "Passive", "passive_cfg": {"power": p, "cd_time": cd}}


def drive(coro_fn):
    loop = Loop(); asyncio.set_event_loop(loop)
    try: return loop.run_until_complete(coro_fn(loop))
    finally:
        for t in asyncio.all_tasks(loop): t.cancel()
        loop.run_until_complete(asyncio.sleep(0)); asyncio.set_event_loop(None); loop.close()
