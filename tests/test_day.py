"""One day (DAYS): 3 real clients, losses, silences, outages, S.I.M.B.A, reloads."""
import asyncio
import collections
import os
import random

import pytest
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
from warp import boot, coords, drive

DAYS = float(os.environ.get("DAYS", "1"))


@pytest.mark.parametrize("scan", [30, 60, 120])
def test_days(tmp_path, monkeypatch, scan):
    async def go(loop):
        hass, e, bats = await boot(loop, tmp_path, monkeypatch, n=3, scan=scan, loss=0.05, slow=0.03)
        r = random.Random(scan); T0 = loop.time(); END = T0 + DAYS * 86400
        st = collections.Counter(); lat = []; worst = {}; back = []; last = {}; tasks_max = 0
        devs = {i[1]: d.id for d in (x if not isinstance(x, str) else dr.async_get(hass).async_get(x) for x in dr.async_get(hass).devices) for i in d.identifiers}

        @callback
        def rec(ev):
            n = ev.data["new_state"]
            if not n or n.attributes.get("state_class") != "total_increasing": return
            try: v = float(n.state)
            except ValueError: return
            k = n.entity_id
            if v < last.get(k, 0) - 1e-9: back.append((round(loop.time() - T0), k, last[k], v))
            last[k] = v
        hass.bus.async_listen("state_changed", rec)

        async def faults(b):
            while loop.time() < END:
                await asyncio.sleep(r.expovariate(150 / 86400)); b.queue = r.random() < .5
                b.frozen_until = loop.time() + (r.uniform(300, 1200) if r.random() < .02 else r.uniform(30, 60))
                await asyncio.sleep(max(0, b.frozen_until - loop.time()))
                if b.mode == "Passive" and r.random() < .15: b.tick(); b.mode = "Auto"; st["sorties"] += 1

        async def call(b, power):
            async def svc():
                if power is None:
                    c = next(c for c in coords(e) if c.device_id == b.mac); from custom_components.marstek_local_api.button import mode_config
                    return await c.async_set_mode(mode_config("Auto"))
                return await hass.services.async_call(DOMAIN, "set_passive_mode", {"device_id": devs[b.mac], "power": power, "duration": 300}, blocking=True)
            t = loop.time(); task = asyncio.ensure_future(svc())
            def done(f):
                d = loop.time() - t; err = f.exception(); lat.append((d, err is None))
                if err is not None:
                    st[type(err).__name__] += 1
                    if not isinstance(err, HomeAssistantError): st[repr(err)] += 1
                elif d > 29: st["accepte_apres_29s"] += 1
            task.add_done_callback(done)
            try: await asyncio.wait_for(asyncio.shield(task), 30); return True
            except TimeoutError: st["simba_timeout"] += 1
            except Exception: pass
            return False

        async def simba(b):
            power = 0
            while loop.time() < END:
                await asyncio.sleep(60 + r.uniform(-1, 1))
                if r.random() < .05: power = r.choice([0, -2500, None])
                if power is None and b.mode == "Auto": continue
                if not await call(b, power) and r.random() < .5: await call(b, power)

        async def reloads():
            while loop.time() < END:
                await asyncio.sleep(r.uniform(3, 9) * 3600); await hass.config_entries.async_reload(e.entry_id); st["reloads"] += 1

        async def watch():
            nonlocal tasks_max
            while loop.time() < END:
                await asyncio.sleep(10); tasks_max = max(tasks_max, len(asyncio.all_tasks()))
                if e.state.name != "LOADED": continue
                for c, b in zip(coords(e), bats):
                    now = co.time.time()
                    for k, v in c.category_last_read.items():
                        if k != "_diagnostic" and loop.time() > getattr(b, "frozen_until", 0) + 700:
                            worst[k] = max(worst.get(k, 0), round(now - v))
                    st["echant"] += 1
                    for k in ("es", "battery", "mode", "em"): st["perime_" + k] += not c.is_category_fresh(k)
                    st["injoignable"] += not c.is_reachable
                    st["mode_faux"] += c.is_category_fresh("mode") and (c.data or {}).get("mode", {}).get("mode") not in (b.mode, None)
        await asyncio.gather(*(faults(b) for b in bats), *(simba(b) for b in bats), reloads(), watch())
        await asyncio.sleep(200); await hass.config_entries.async_unload(e.entry_id)
        gaps = {b.host[-1]: round(min(y[0] - x[0] for x, y in zip(b.frames, b.frames[1:])), 2) for b in bats}
        d = sorted(x for x, ok in lat if ok)
        report = (f"\n{DAYS} j, scan={scan}: {dict(st)}; ordres={len(lat)} acceptes={len(d)} p50={d[len(d) // 2]:.1f}s "
                  f"max={d[-1]:.1f}s; ecarts={gaps}; ages={worst}; reculs={back[:3]}; taches={tasks_max}")
        print(report)
        assert not back, report  # an energy counter never goes back
        assert min(gaps.values()) >= 1.99, report
        assert st["accepte_apres_29s"] == 0, report
        assert all(t.closed for t in loop.transports) and tasks_max < 80, report
        assert worst["es"] <= 5 * max(scan, 60) and max(worst["em"], worst["mode"]) < 1500 and worst["battery"] < 6000, report
        assert st["mode_faux"] < 0.01 * st["echant"], report
        lost = [str(x.get("exception") or x.get("message")) for x in loop.errors]
        assert not [m for m in lost if "did not answer" not in m and "not sent" not in m], lost
        await hass.async_stop(force=True)
    drive(go)
