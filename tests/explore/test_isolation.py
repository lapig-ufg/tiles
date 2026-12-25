import asyncio
import threading

import ee
import pytest

from app.core.config import settings
from app.explore import owner, runner
from tests.explore.fakes import Response, Visualized, coordinator, credential

PEOPLE = {"token-de-ana": "projeto-de-ana", "token-de-bia": "projeto-de-bia"}


def test_duas_pessoas_ao_mesmo_tempo_nao_se_misturam(monkeypatch):
    controller = coordinator(monkeypatch)
    together = threading.Barrier(len(PEOPLE), timeout=5)
    seen, keys = [], set()

    def post(url, **options):
        together.wait()
        keys.update(controller.redis.keys("*"))
        seen.append((url, options["headers"]))
        return Response(200, {"name": url.split("/v1/")[1] + "/m"})

    def forbidden(*args, **options):
        raise AssertionError("a credencial do serviço não pode ser usada")

    monkeypatch.setattr(owner.requests, "post", post)
    monkeypatch.setattr(ee.serializer, "encode", lambda value, **options: {})
    monkeypatch.setattr(ee, "Initialize", forbidden, raising=False)
    monkeypatch.setattr(ee.data, "getMapId", forbidden)

    async def both():
        return await asyncio.gather(*[
            runner.run(owner.register_map, Visualized(), {}, owner.Credential(**credential(token, project)))
            for token, project in PEOPLE.items()])

    urls = asyncio.run(both())
    assert [url.split("/projects/")[1].split("/")[0] for url in urls] == list(PEOPLE.values())
    assert len(seen) == 2
    for url, headers in seen:
        token = headers["Authorization"].removeprefix("Bearer ")
        assert PEOPLE[token] == headers["X-Goog-User-Project"]
        assert f"/projects/{PEOPLE[token]}/" in url
    assert keys and not [key for key in keys if "shared" in key or "caller" in key]


def test_executor_proprio_com_fila_limitada():
    assert runner.WORKERS == int(settings.get("EXPLORE_WORKERS", 16))
    release = threading.Event()

    async def flood():
        running = [asyncio.create_task(runner.run(release.wait, 5)) for _ in range(runner.WORKERS + 64)]
        await asyncio.sleep(0)
        with pytest.raises(owner.OwnerFailure) as error:
            await runner.run(release.wait, 5)
        assert (error.value.status, error.value.reason, error.value.retry_after) == (503, "service_busy", 2)
        release.set()
        await asyncio.gather(*running)
        assert await runner.run(threading.current_thread) is not threading.current_thread()
        assert (await runner.run(threading.current_thread)).name.startswith("explore")

    asyncio.run(flood())


def test_desistencia_libera_a_vaga_so_quando_o_trabalho_termina(monkeypatch):
    monkeypatch.setattr(runner, "_slots", type(runner._slots)(1))
    started, release = threading.Event(), threading.Event()

    def work():
        started.set()
        release.wait(5)

    async def scenario():
        task = asyncio.create_task(runner.run(work))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(owner.OwnerFailure):
            await runner.run(work)
        release.set()
        for _ in range(100):
            await asyncio.sleep(.01)
            if runner._slots.acquire():
                return True
        return False

    assert asyncio.run(scenario())
