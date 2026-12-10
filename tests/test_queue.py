"""The browser queue: a full line turns requests away, the agent is exempt, identical
searches share one run and are cached, and a run nobody waits for is dropped."""
import asyncio

import pytest

from app import browser as B
from app import config


def make(monkeypatch, max_queue=2):
    monkeypatch.setattr(config, "MAX_QUEUE", max_queue)
    monkeypatch.setattr(config, "SEARCH_CACHE_SECONDS", 300)
    b = B.EnvatoBrowser()
    b.runs = 0
    b.gate = asyncio.Event()

    async def fake_search(query, category="all", page_no=1, limit=True, max_seconds=None):
        async with b._slot(limit):
            b.runs += 1
            await b.gate.wait()
            return [{"id": query}]

    b.search = fake_search
    return b


def test_full_queue_turns_new_requests_away_but_not_the_agent(monkeypatch):
    async def run():
        b = make(monkeypatch, max_queue=2)
        tasks = [asyncio.create_task(b.search(f"q{i}")) for i in range(3)]  # 1 running + 2 waiting
        await asyncio.sleep(0.05)
        assert b.waiting == 2
        with pytest.raises(B.Busy) as e:
            await b.search("one too many")
        assert e.value.retry_after >= 5
        agent_task = asyncio.create_task(b.search("agent", limit=False))  # exempt
        await asyncio.sleep(0.05)
        assert b.waiting == 3
        b.gate.set()
        results = await asyncio.gather(*tasks, agent_task)
        assert [r[0]["id"] for r in results] == ["q0", "q1", "q2", "agent"]
        assert b.waiting == 0 and not b.lock.locked()
    asyncio.run(run())


def test_identical_searches_share_one_run_and_are_cached(monkeypatch):
    async def run():
        b = make(monkeypatch)
        tasks = [asyncio.create_task(b.search_cached("City  Night", "video")) for _ in range(20)]
        tasks.append(asyncio.create_task(b.search_cached("city night", "video")))
        await asyncio.sleep(0.05)
        b.gate.set()
        results = await asyncio.gather(*tasks)
        assert b.runs == 1 and all(r == results[0] for r in results)
        assert await b.search_cached("city night", "video") == results[0]  # from the cache
        assert b.runs == 1
        await b.search_cached("city night", "photos")  # a different search runs again
        assert b.runs == 2
    asyncio.run(run())


def test_search_nobody_waits_for_is_dropped_and_leaves_the_line(monkeypatch):
    async def run():
        b = make(monkeypatch)
        first = asyncio.create_task(b.search("busy"))  # holds the browser
        await asyncio.sleep(0.05)
        a = asyncio.create_task(b.search_cached("x"))
        c = asyncio.create_task(b.search_cached("x"))
        await asyncio.sleep(0.05)
        assert b.waiting == 1  # the two callers share one queued run
        a.cancel()
        await asyncio.sleep(0.05)
        assert b.waiting == 1  # still wanted by c
        c.cancel()
        await asyncio.sleep(0.05)
        assert b.waiting == 0 and not b._inflight  # nobody left: dropped from the line
        b.gate.set()
        await first
        assert b.runs == 1 and not b.lock.locked()
    asyncio.run(run())
