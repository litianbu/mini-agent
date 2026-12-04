"""后台生成：把"生成"从"HTTP 请求"里拆出来。

**为什么需要这个**

    原来生成跑在请求里。用户切到别的会话 → 组件卸载 → 连接断开 →
    `streaming.bridge` 把生成任务 cancel 掉 → 已经生成的内容**全丢**，
    库里只剩用户那一句提问。

    但"用户切走了"不等于"用户不要这个答案了"：
    他只是去别的会话看了一眼，切回来发现答案没了。

**这里的做法**

    生成变成一个独立的后台任务，和请求解耦：

        请求 ──订阅──► 后台任务 ──写库──► messages 表
                 └── 断开只是取消订阅，任务照跑

    于是"切走"只影响"看不看得见"，不影响"有没有生成"。

**换来的取舍（写清楚，免得以后当成 bug）**

    · 切回来**看不到流式过程**，只能看到最终结果
      （想要"接着看"是另一件事：断点续传，要事件序号 + 重放）
    · 断开之后 token 照烧 —— 所以要有总超时兜底（agent 那边已有的 300 秒）
    · 内容仍然只在**这一轮结束时**落库：中间断开的人，回来会看到"生成中"

**为什么用发布/订阅，而不是"记住上次发到哪"**

    因为订阅者可能不止一个（两个标签页开同一个会话），
    而且订阅的时机也可能晚于生成开始（生成比订阅跑得快）。
    用订阅者各自的队列，这两个问题一起解决了。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

from ..core.limiter import session_limiter
from . import session_service

__all__ = ["Generation", "GenerationBusy", "GenerationManager", "generation"]


# 队列里的结束标记。用独有对象而不是 None —— None 可能和正常数据混淆。
_END = object()


class GenerationBusy(Exception):
    """同一个会话已经有一次生成在跑了。"""


class Generation:
    """一次生成 = 一个后台任务 + 任意个订阅者。"""

    def __init__(self, session_id: int) -> None:
        self.session_id = session_id
        self.chunks: list[str] = []
        self.subscribers: set[asyncio.Queue[Any]] = set()
        self.ended = False
        self.error: BaseException | None = None
        self.task: asyncio.Task[None] | None = None

    # ── 产出一侧（后台任务调用）──────────────────────────

    def publish(self, chunk: str) -> None:
        """产出一帧，同时分发给所有活着的订阅者。

        队列特意不设上限：一次回答的帧数是有限的（几千帧、几百 KB），
        而订阅者最多几个。加背压只会让"读得慢"变成"内容缺失"，
        在这个场景里不划算。
        """
        self.chunks.append(chunk)
        for queue in tuple(self.subscribers):
            queue.put_nowait(chunk)

    def finish(self, error: BaseException | None = None) -> None:
        """收尾：给每个订阅者发结束标记（或把异常交给它们抛）。"""
        self.ended = True
        self.error = error
        ending: Any = _END if error is None else error
        for queue in tuple(self.subscribers):
            queue.put_nowait(ending)

    # ── 消费一侧（HTTP 请求调用）──────────────────────────

    async def subscribe(self) -> AsyncIterator[str]:
        """订阅这次生成：先补发已有的，再跟着往下收。

        为什么先补发：生成可能比订阅跑得快（比如 mock 模型一瞬间就出完了）。
        不补的话，晚一步订阅的客户端会**整个回答都收不到**。
        """
        queue: asyncio.Queue[Any] = asyncio.Queue()
        for chunk in self.chunks:
            queue.put_nowait(chunk)
        if self.ended:
            queue.put_nowait(_END if self.error is None else self.error)

        self.subscribers.add(queue)
        try:
            while True:
                item = await queue.get()
                if item is _END:
                    return
                if isinstance(item, BaseException):
                    # 生成过程中出的错，原样抛给订阅者 ——
                    # 让它像"自己出错"一样冒泡，而不是静默地少一段内容。
                    raise item
                yield item
        finally:
            # 客户端断开时这里会被执行（bridge 取消读取任务 → 生成器关闭）。
            # 只摘掉自己，**不动后台任务** —— 这正是本模块存在的意义。
            self.subscribers.discard(queue)


class GenerationManager:
    """管住所有正在跑的生成。

    @param session_factory  只给测试用：注入一个假的 DB 会话工厂。
                            不传就用全局的 SessionLocal。
    """

    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        self._running: dict[int, Generation] = {}
        self._session_factory = session_factory

    # ── 查询 ──────────────────────────────────────────

    def is_running(self, session_id: int) -> bool:
        return session_id in self._running

    def get(self, session_id: int) -> Generation | None:
        return self._running.get(session_id)

    # ── 启动 ──────────────────────────────────────────

    def start(
        self,
        session_id: int,
        source: Callable[[Any], AsyncIterator[str]],
    ) -> Generation:
        """起一个后台生成任务。

        @param source  产流器工厂：接收一个 DB 会话，产出 SSE 字符串。
                       用"工厂"而不是现成的生成器，是因为后台任务
                       必须用自己的 DB 会话 —— 请求那个在响应结束时就关了。

        @raises GenerationBusy  这个会话已经在生成
        """
        if session_id in self._running:
            raise GenerationBusy(f"会话 {session_id} 正在生成中")

        gen = Generation(session_id)
        self._running[session_id] = gen
        gen.task = asyncio.create_task(self._run(gen, source))
        return gen

    async def _run(
        self,
        gen: Generation,
        source: Callable[[Any], AsyncIterator[str]],
    ) -> None:
        """后台任务本体：开自己的 DB 会话，跑完落库，最后更新状态。"""
        error: BaseException | None = None
        try:
            async with self._open() as db:
                await session_service.set_status(db, gen.session_id, "generating")
                async for chunk in source(db):
                    gen.publish(chunk)
                # 走到这里说明这一轮完整跑完了（含所有工具调用轮次）
                await session_service.set_status(db, gen.session_id, "idle")
        except asyncio.CancelledError:
            # 只有"显式取消"和"进程退出"会到这里。
            # 注意：客户端断开**不会**走到这里 —— 断开只影响订阅。
            await self._mark_interrupted(gen.session_id)
            # 订阅者应该看到"正常结束"，而不是异常。
            # 取消是用户自己点的，把它当错误抛给前端只会弹一条
            # 没意义的红条 —— 用户明明知道自己按了停止。
            error = None
            raise
        except BaseException as exc:  # noqa: BLE001
            error = exc
            await self._mark_interrupted(gen.session_id)
            raise
        finally:
            # 锁的释放点必须是这里，不能放在请求的 finally 里 ——
            # 请求会因为"用户切走"提前结束，但生成还在跑，
            # 那时候放锁会让同会话的下一次提问插进来，两条流同时写库。
            session_limiter.release(gen.session_id)
            self._running.pop(gen.session_id, None)
            gen.finish(error)

    # ── 收尾 ──────────────────────────────────────────

    async def _mark_interrupted(self, session_id: int) -> None:
        """尽力把状态标成 interrupted。

        "尽力"是因为它多半发生在取消路径上：这时候再做 IO 可能又被取消。
        失败就算了 —— 状态没更新，也好过把真正的异常盖住。
        """
        try:
            async with self._open() as db:
                await session_service.set_status(db, session_id, "interrupted")
        except BaseException:  # noqa: BLE001
            pass

    def _open(self) -> Any:
        """拿到一个 DB 会话。测试可以注入假的。"""
        if self._session_factory is not None:
            return self._session_factory()

        from ..core.database import SessionLocal

        if SessionLocal is None:
            raise RuntimeError("数据库不可用，后续生成没法落库")
        return SessionLocal()

    async def cancel(self, session_id: int) -> bool:
        """显式取消（给"停止"按钮用）。返回是否真的有东西被取消。"""
        gen = self._running.get(session_id)
        if gen is None or gen.task is None:
            return False
        gen.task.cancel()
        return True

    async def aclose(self) -> None:
        """退出/测试收尾：把还在跑的任务都停掉。

        不等它们的话，事件循环关闭时会报
        "Task was destroyed but it is pending"。
        """
        tasks = [g.task for g in self._running.values() if g.task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        self._running.clear()


# 全局单例。和 session_limiter 一样，进程内存里只记一份。
generation = GenerationManager()