"""Real client and coordinator against a simulated battery, in virtual time (warp.py)."""
import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.sanitize import PayloadSanitizer, SystemCounters
from warp import boot, coords, drive, passive


def scenario(tmp_path, monkeypatch, run, **options):
    """Run ``run(loop, hass, entry, batteries)`` on a freshly set up entry."""
    async def go(loop):
        hass, entry, batteries = await boot(loop, tmp_path, monkeypatch, **options)
        await run(loop, hass, entry, batteries)
        await hass.async_stop(force=True)
    drive(go)


def _requests(battery, since):
    """Number of requests (not frames) of each method received since a frame index."""
    ids = {(method, i) for _, method, i in battery.frames[since:]}
    return {m: sum(x[0] == m for x in ids) for m in {x[0] for x in ids}}


@pytest.mark.parametrize("scan", [60, 120])
@pytest.mark.parametrize("phase", [5, 40, 55])
def test_repeated_order_does_not_hide_a_contradiction(tmp_path, monkeypatch, phase, scan):
    """The same order every minute, just before each poll: discharge still seen."""
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        await asyncio.sleep(60 + phase)
        await c.async_set_mode(passive(-2500))
        await asyncio.sleep(60)
        battery.follow = False  # discharges 2 490 W
        before = len(battery.frames)
        for _ in range(30):
            await c.async_set_mode(passive(-2500))
            await asyncio.sleep(60 - (loop.time() - 1000 - phase) % 60)
        assert _requests(battery, before)["ES.GetMode"] >= 30 * 60 / scan - 2
    scenario(tmp_path, monkeypatch, run, scan=scan)


@pytest.mark.parametrize("how", ["errors", "mute"])
def test_failing_mode_read_does_not_starve_the_others(tmp_path, monkeypatch, how):
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        await asyncio.sleep(130)
        await c.async_set_mode(passive(-2500, 86400))
        await asyncio.sleep(30)
        battery.follow = False
        getattr(battery, how).add("ES.GetMode")
        await asyncio.sleep(3 * 3600)
        assert c.is_category_fresh("battery") and c.is_category_fresh("em")
    scenario(tmp_path, monkeypatch, run)


def test_order_never_applied_after_the_caller_gave_up(tmp_path, monkeypatch):
    """Order during a read of a frozen battery: answer or failure within 30 s."""
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        for wait in (False, True):  # during the read, or the pause before it
            for silence in range(20, 48, 3):
                await asyncio.sleep(400)
                battery.frozen_until = loop.time() + silence
                if wait:
                    c.api._last_command_at = loop.time()
                read = asyncio.ensure_future(c._fetch("em"))
                await asyncio.sleep(0.5)
                start = loop.time()
                try:
                    await c.async_set_mode(passive(-2500))
                except HomeAssistantError:
                    pass
                assert loop.time() - start < 29
                await read
    scenario(tmp_path, monkeypatch, run)


def test_order_accepted_when_a_battery_wakes_up(tmp_path, monkeypatch):
    """Frames kept by a frozen battery are all answered at once: one read-back."""
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        await asyncio.sleep(400)
        battery.queue, battery.frozen_until = True, loop.time() + 1200
        while loop.time() < battery.frozen_until - 30:
            with pytest.raises(HomeAssistantError):
                await c.async_set_mode(passive(-2500))
            await asyncio.sleep(40)
        await asyncio.sleep(battery.frozen_until + 2 - loop.time())
        before, start = len(battery.frames), loop.time()
        await c.async_set_mode(passive(0))
        assert loop.time() - start < 15
        await asyncio.sleep(60)
        assert _requests(battery, before).get("ES.GetMode", 0) <= 3
        assert battery.power == 0 and c.data["mode"]["mode"] == "Passive"
    scenario(tmp_path, monkeypatch, run)


def test_answer_during_the_last_pause_is_not_lost(tmp_path, monkeypatch):
    """Order given up at 27 s, answered between its first window and that time."""
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        battery.queue = True
        for tenth in range(240, 280, 2):
            await asyncio.sleep(400)
            t0 = loop.time()
            battery.frozen_until = t0 + tenth / 10
            c.api._last_command_at = t0
            read = asyncio.ensure_future(c._fetch("em"))
            await asyncio.sleep(0.5)
            late = []
            c.api.on_late_set_mode = lambda *args: late.append(args)
            try:
                await c.async_set_mode(passive(-2500))
            except HomeAssistantError:
                await asyncio.sleep(10)
                assert late, tenth  # at least known as a late answer
            await read
    scenario(tmp_path, monkeypatch, run)


def test_failed_orders_do_not_block_the_recovery_probe(tmp_path, monkeypatch):
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        await asyncio.sleep(300)
        battery.mute.add("ES.SetMode")
        battery.frozen_until = loop.time() + 400
        for _ in range(20):
            with pytest.raises(HomeAssistantError):
                await c.async_set_mode(passive(0))
            await asyncio.sleep(40)
        assert c.is_reachable and c.is_category_fresh("es")
    scenario(tmp_path, monkeypatch, run)


@pytest.mark.parametrize(("scan", "limit"), [(60, 150), (120, 250)])
def test_mode_known_soon_after_an_outage(tmp_path, monkeypatch, scan, limit):
    async def run(loop, hass, entry, batteries):
        battery, c = batteries[0], coords(entry)[0]
        for k in range(6):
            await asyncio.sleep(3000 + 7 * k)
            battery.frozen_until = loop.time() + 1500
            await asyncio.sleep(1500 + limit)
            assert c.is_reachable and c.is_category_fresh("mode")
    scenario(tmp_path, monkeypatch, run, scan=scan)


def test_silent_battery_left_out_of_the_system_state_of_charge(tmp_path, monkeypatch):
    async def run(loop, hass, entry, batteries):
        batteries[0].soc, batteries[1].soc = 80, 20
        await asyncio.sleep(1300)
        system = entry.runtime_data.coordinator
        assert system.data["aggregates"]["average_soc"] == 50
        batteries[0].frozen_until = 1e12
        await asyncio.sleep(500)
        aggregates = system.data["aggregates"]
        assert aggregates["average_soc"] == 20 and aggregates["total_remaining_capacity"] == 1024
    scenario(tmp_path, monkeypatch, run, n=2)


def test_unreadable_counters_file_is_not_erased(tmp_path, monkeypatch):
    async def run(loop, hass, entry, batteries):
        await asyncio.sleep(300)
        await hass.config_entries.async_unload(entry.entry_id)
        store = co.counters_store(hass, entry.entry_id)
        saved = await store.async_load()

        async def unreadable(self):
            raise HomeAssistantError("I/O error")

        with monkeypatch.context() as patch:
            patch.setattr(co.Store, "async_load", unreadable)
            await hass.config_entries.async_setup(entry.entry_id)
        assert saved["system"]["totals"]
        assert await co.counters_store(hass, entry.entry_id).async_load() == saved
    scenario(tmp_path, monkeypatch, run)


def test_silent_battery_unreachable_after_a_clock_set_back(tmp_path, monkeypatch):
    async def run(loop, hass, entry, batteries):
        c = coords(entry)[0]
        await asyncio.sleep(130)
        loop.wall = -3600
        batteries[0].frozen_until = 1e12
        await asyncio.sleep(600)
        assert not c.is_reachable and not c.is_category_fresh("es")
    scenario(tmp_path, monkeypatch, run)


def test_order_refused_before_any_data(tmp_path, monkeypatch):
    async def run(loop, hass, entry, batteries):
        await asyncio.sleep(100)
        batteries[0].errors |= {"Marstek.GetDevice", "ES.SetMode"}
        await hass.config_entries.async_reload(entry.entry_id)
        with pytest.raises(HomeAssistantError, match="refused"):
            await coords(entry)[0].async_set_mode(passive(0))
    scenario(tmp_path, monkeypatch, run)


@pytest.mark.parametrize(("value", "total"), [(999_999, 1_000_000), (999_300, 1_000_000), (500, 1_000_500)])
def test_counter_going_back(value, total):
    """A small step back adds nothing to the system total, a reset its new value."""
    sanitizer, system, now = PayloadSanitizer("b"), SystemCounters(["a"]), 1e9
    for reading in [1_000_000] * 2 + [value] * 3:
        now += 120
        es = sanitizer.sanitize("es", {"total_grid_output_energy": reading}, now)
        system.update("total_grid_output_energy", "a", es["total_grid_output_energy"])
    assert system.total("total_grid_output_energy") == total
