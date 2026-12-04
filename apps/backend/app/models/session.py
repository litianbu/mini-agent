"""会话表：一次对话一条记录。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


class ChatSession(Base):
    """一个会话 = 侧栏里的一行。"""

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # 标题先用第一条提问的开头，用户可以改
    title: Mapped[str] = mapped_column(String(200), default="新会话")

    # 这一轮回答的状态。三个值：
    #   idle        没在生成
    #   generating  正在生成（前端切回来时据此决定"要不要等"）
    #   interrupted 被中断（用户点了停止，或者服务重启把任务丢了）
    #
    # 为什么状态放在"会话"而不是"消息"上：生成是一次会话级的行为，
    # 它不属于任何一条消息 —— 消息是生成的**结果**，状态描述的是**过程**。
    status: Mapped[str] = mapped_column(
        String(20), default="idle", server_default="idle", nullable=False
    )

    # server_default 让数据库自己填时间，应用代码不用管
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    # 删会话时连带删消息。字符串写类名，避免和 message.py 循环导入
    messages: Mapped[list["Message"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="Message.id",
    )
