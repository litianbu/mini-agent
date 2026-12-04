"""后台生成的测试（B-1）。

要钉住四件事，每一条都对应一个真实会翻车的地方：

    1. 断开订阅**不影响**生成        ← 这次改动的全部意义
    2. 晚订阅也能拿到全部内容        ← 否则"生成比订阅快"就丢开头
    3. 状态流转对                    ← 前端靠它决定要不要等
    4. 出错/取消时状态是 interrupted  ← 否则前端永远显示"生成中"

这些测试**不碰数据库**：GenerationManager 支持注入会话工厂，
用一个假的 DB 会话代替真的，跑起来是毫秒级。
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.generation import GenerationBusy, GenerationManager


# ── 假 DB：只记状态变化，不做真查询 ───────────────────


class _FakeChatSession:
    def __init__(self) -> None:
        self.status = "idle"


class _FakeDB:
    """够用的假会话：session_service.set_status 只用到 get / commit。"""

    def __init__(self, log: list[str]) -> None:
        self.session = _FakeChatSession()
        self._log = log

    async def get(self, model, pk):  # noqa: ANN001
        return self.session

    async def commit(self) -> None:
        self._log.append(self.session.status)

    async def __aenter__(self) -> "_FakeDB":
        return self

    async def __aexit__(self, *exc) -> bool:  # noqa: ANN002
        return False


@pytest.fixture
def factory():
    """返回 (会话工厂, 状态日志)。工厂每次调用都新建一个假会话。"""
    log: list[str] = []

    def make() -> _FakeDB:
        return _FakeDB(log)

    return make, log


def _slow_source(count: int, delay: float = 0.01):
    """产 count 帧，每帧之间停一下（好让测试有机会中途退订）。"""

    async def source(db):  # noqa: ANN001
        for i in range(count):
            await asyncio.sleep(delay)
            yield f"data: 第{i}帧\n\n"

    return source


# ── ① 断开订阅不影响生成（核心）─────────────────────


@pytest.mark.asyncio
async def test_断开订阅后生成仍然跑完(factory) -> None:
    """订阅者中途走了，生成必须继续并把内容攒全。

    这就是"切到别的会话，答案仍然生成完"的最小复现。
    """
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    gen = manager.start(1, _slow_source(5))
    subscription = gen.subscribe()

    first = await subscription.__anext__()      # 收到第一帧
    assert "第0帧" in first
    await subscription.aclose()                 # 模拟客户端断开

    await gen.task                              # 等后台任务跑完

    assert len(gen.chunks) == 5, "断开之后应该继续产完 5 帧"
    assert gen.ended is True


# ── ② 晚订阅也能拿到全部 ─────────────────────────────


@pytest.mark.asyncio
async def test_晚订阅能补发已经产出的内容(factory) -> None:
    """生成比订阅快时，后到的订阅者不能少收开头。"""
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    gen = manager.start(1, _slow_source(4, delay=0))
    await gen.task                               # 先让它跑完

    received = [chunk async for chunk in gen.subscribe()]
    assert len(received) == 4
    assert "第0帧" in received[0]


@pytest.mark.asyncio
async def test_两个订阅者收到相同内容(factory) -> None:
    """两个标签页开同一个会话，都能看到完整回答。"""
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    gen = manager.start(1, _slow_source(3))

    async def collect():
        return [chunk async for chunk in gen.subscribe()]

    a, b = await asyncio.gather(collect(), collect())

    assert len(a) == 3
    assert a == b


# ── ③ 状态流转 ────────────────────────────────────


@pytest.mark.asyncio
async def test_状态从generating回到idle(factory) -> None:
    make, log = factory
    manager = GenerationManager(session_factory=make)

    await manager.start(1, _slow_source(2)).task

    assert log == ["generating", "idle"], f"实际是 {log}"


# ── ④ 出错 / 取消 ──────────────────────────────────


@pytest.mark.asyncio
async def test_生成出错时状态是interrupted(factory) -> None:
    make, log = factory
    manager = GenerationManager(session_factory=make)

    async def boom(db):  # noqa: ANN001
        yield "data: 一帧\n\n"
        raise RuntimeError("模型挂了")

    gen = manager.start(1, boom)

    with pytest.raises(RuntimeError):
        await gen.task

    assert "interrupted" in log, f"实际是 {log}"


@pytest.mark.asyncio
async def test_取消后状态是interrupted(factory) -> None:
    make, log = factory
    manager = GenerationManager(session_factory=make)

    gen = manager.start(1, _slow_source(50, delay=0.05))
    await asyncio.sleep(0)                       # 让任务真正跑起来

    assert await manager.cancel(1) is True
    with pytest.raises(asyncio.CancelledError):
        await gen.task

    assert "interrupted" in log
    assert manager.is_running(1) is False, "取消之后要从登记表里摘掉"


# ── 并发保护 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_同一会话不能同时跑两个(factory) -> None:
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    manager.start(1, _slow_source(20, delay=0.05))

    with pytest.raises(GenerationBusy):
        manager.start(1, _slow_source(1))

    await manager.aclose()


@pytest.mark.asyncio
async def test_不同会话互不影响(factory) -> None:
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    manager.start(1, _slow_source(2))
    manager.start(2, _slow_source(2))

    assert manager.is_running(1) and manager.is_running(2)
    await manager.aclose()


@pytest.mark.asyncio
async def test_取消时订阅者看到的是正常结束(factory) -> None:
    """用户点停止，订阅者应该"流正常结束"，而不是收到一个异常。

    把它当异常抛给前端，界面会弹一条红条 ——
    可用户明明是自己按的停止，这不是错误。
    """
    make, _ = factory
    manager = GenerationManager(session_factory=make)

    gen = manager.start(1, _slow_source(50, delay=0.05))
    received: list[str] = []

    async def drain() -> None:
        async for chunk in gen.subscribe():
            received.append(chunk)

    reader = asyncio.create_task(drain())
    await asyncio.sleep(0.12)          # 让它先收到几帧

    await manager.cancel(1)
    await reader                        # 不应该抛异常

    assert received, "取消之前应该已经收到过内容"
    assert gen.ended is True
