"""多轮对话会话存储：内存会话 + SQLite 持久化镜像 + 按轮裁剪 + 事务与并发控制。

会话状态仅由本模块持有；run_agent 只接收只读 history 快照，不感知 SessionStore。
SQLite 作为持久化镜像由 agent/store.py 提供，内存仍是运行时真源。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator

from .config import Settings
from .store import SQLiteStore

logger = logging.getLogger(__name__)


@dataclass
class TurnRecord:
    """一轮对话的汇总与消息区间 [start, end)，用于按整轮裁剪。"""

    turn: int
    user: str
    answer: str
    usage: dict[str, Any] = field(default_factory=dict)
    cost_cny: float = 0.0
    loops: int = 1
    tools: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    start: int = 0
    end: int = 0


@dataclass
class Session:
    id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    turns: list[TurnRecord] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    version: int = 0


@dataclass
class TrimResult:
    """_trim_history() 的结果：裁剪后历史与保留轮在原数组中的定位信息。"""

    history: list[dict[str, Any]] = field(default_factory=list)
    evicted_turns: int = 0
    truncated_tools: int = 0
    start: int = 0
    kept_turns: list[TurnRecord] = field(default_factory=list)


@dataclass
class Prepared:
    """prepare() 的返回值：本轮可用的只读历史快照与裁剪预览元信息。"""

    session: Session
    history: list[dict[str, Any]]
    turn: int
    evicted_turns: int = 0
    truncated_tools: int = 0
    trim_enabled: bool = False
    history_chars: int = 0
    preview_evicted_turns: int = 0
    preview_truncated_tools: int = 0
    preview_chars: int = 0
    trim_start: int = 0
    kept_turns: list[TurnRecord] = field(default_factory=list)


def _msg_chars(msg: dict[str, Any]) -> int:
    """统计单条消息参与预算计算的字符数（content 与工具调用参数）。"""
    total = 0
    content = msg.get("content")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                total += len(part["text"])
    for call in msg.get("tool_calls") or []:
        if isinstance(call, dict):
            fn = call.get("function") or {}
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                total += len(fn["arguments"])
    return total


def _clip_text(text: str, limit: int) -> str:
    """按 limit 截断并保留标注，输出总长度不超过 limit。"""
    limit = max(20, limit)
    if len(text) <= limit:
        return text
    suffix = f"\n… [已截断，原始共 {len(text)} 字符]"
    keep = limit - len(suffix)
    if keep < 20:
        suffix = "…[截断]"
        keep = limit - len(suffix)
    return text[: max(1, keep)] + suffix


def _longest_string_path(obj: Any, path: tuple[Any, ...] = ()) -> tuple[int, tuple[Any, ...]] | None:
    """定位 JSON 结构中最长的字符串字段路径，保留结构而非破坏 JSON。"""
    best: tuple[int, tuple[Any, ...]] | None = None
    if isinstance(obj, str):
        return len(obj), path
    if isinstance(obj, dict):
        for key, value in obj.items():
            found = _longest_string_path(value, path + (key,))
            if found and (best is None or found[0] > best[0]):
                best = found
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            found = _longest_string_path(value, path + (idx,))
            if found and (best is None or found[0] > best[0]):
                best = found
    return best


def _get_by_path(obj: Any, path: tuple[Any, ...]) -> Any:
    for key in path:
        obj = obj[key]
    return obj


def _set_by_path(obj: Any, path: tuple[Any, ...], value: str) -> None:
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value


def _shrink_tool_message(msg: dict[str, Any], limit: int) -> bool:
    """单轮自身超限时压缩 tool 消息内容，尽量保持 JSON 结构与 tool_call_id 完整。"""
    content = msg.get("content")
    if not isinstance(content, str) or len(content) <= limit:
        return False
    try:
        obj = json.loads(content)
    except ValueError:
        msg["content"] = _clip_text(content, limit)
        return True

    changed = False
    for _ in range(32):
        serialized = json.dumps(obj, ensure_ascii=False)
        if len(serialized) <= limit:
            break
        found = _longest_string_path(obj)
        if not found or found[0] < 40:
            break
        length, path = found
        overflow = len(serialized) - limit
        keep = max(40, min(length - 1, length - overflow))
        _set_by_path(obj, path, _clip_text(_get_by_path(obj, path), keep))
        changed = True

    serialized = json.dumps(obj, ensure_ascii=False)
    if len(serialized) > limit:
        serialized = _clip_text(serialized, limit)
    if serialized != content:
        msg["content"] = serialized
        return True
    return changed


def _shrink_long_texts(history: list[dict[str, Any]], max_chars: int) -> int:
    """字段级截断后仍超预算时，按 tool → assistant → user 顺序压缩长文本。"""
    truncated_tools = 0
    for role in ("tool", "assistant", "user"):
        for msg in history:
            total = sum(_msg_chars(m) for m in history)
            if total <= max_chars:
                return truncated_tools
            if msg.get("role") != role:
                continue
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 200:
                keep = max(100, len(content) - (total - max_chars))
                clipped = _clip_text(content, keep)
                if clipped != content:
                    msg["content"] = clipped
                    if role == "tool":
                        truncated_tools += 1
    return truncated_tools


def _trim_history(
    messages: list[dict[str, Any]],
    turns: list[TurnRecord],
    settings: Settings,
) -> TrimResult:
    """按整轮从旧到新裁剪历史，并保留裁剪起点与保留轮记录供 commit 重算区间。"""
    if not turns or not messages:
        return TrimResult()

    kept = list(turns)
    evicted = 0
    while len(kept) > max(1, settings.max_history_turns):
        kept.pop(0)
        evicted += 1

    max_chars = max(200, settings.max_history_chars)
    # 至少保留最新一轮；单轮自身超限时由下面的 tool 内容截断处理，不丢弃整轮
    while len(kept) > 1:
        total = sum(_msg_chars(m) for m in messages[kept[0].start : kept[-1].end])
        if total <= max_chars:
            break
        kept.pop(0)
        evicted += 1

    history = copy.deepcopy(messages[kept[0].start : kept[-1].end])
    tool_msgs = [m for m in history if m.get("role") == "tool"]
    truncated = 0
    if tool_msgs and sum(_msg_chars(m) for m in history) > max_chars:
        other_chars = sum(_msg_chars(m) for m in history if m.get("role") != "tool")
        budget = max(200, (max_chars - other_chars) // len(tool_msgs))
        for msg in tool_msgs:
            if _shrink_tool_message(msg, budget):
                truncated += 1
    if sum(_msg_chars(m) for m in history) > max_chars:
        truncated += _shrink_long_texts(history, max_chars)
    return TrimResult(
        history=history,
        evicted_turns=evicted,
        truncated_tools=truncated,
        start=kept[0].start,
        kept_turns=kept,
    )


def title_of(session: Session, limit: int = 32) -> str:
    """由首轮用户提问派生会话标题，不额外调用模型、不新增存储字段。"""
    for turn in session.turns:
        text = " ".join(str(turn.user or "").split())
        if text:
            return text if len(text) <= limit else text[:limit] + "…"
    return "空会话"


class SessionStore:
    """会话状态所有者：ID 分配、事务、按轮裁剪、并发锁与空闲回收。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        store: SQLiteStore | None = None,
        persist_sessions: bool = True,
    ) -> None:
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 共享连接由 server lifespan 统一 open/close；persist_sessions=False 时仅 L2 用库，L1 仍纯内存
        use_shared = store is not None and persist_sessions
        self._store: SQLiteStore | None = (
            store if use_shared else (SQLiteStore(db_path) if db_path is not None else None)
        )
        self._owns_store = not use_shared

    @property
    def persistent(self) -> bool:
        return self._store is not None

    def _serialize(self, session: Session) -> dict[str, Any]:
        return {
            "id": session.id,
            "messages": session.messages,
            "turns": [asdict(t) for t in session.turns],
            "created_at": session.created_at,
            "updated_at": session.updated_at,
            "version": session.version,
        }

    def open(self, settings: Settings) -> None:
        """打开数据库并加载未过期会话；内存模式为无操作。"""
        if self._store is None:
            return
        self._store.open()
        for record in self._store.load_all():
            try:
                turns = [TurnRecord(**t) for t in record["turns"]]
                session = Session(
                    id=record["id"],
                    messages=record["messages"],
                    turns=turns,
                    created_at=record["created_at"],
                    updated_at=record["updated_at"],
                    version=record["version"],
                )
            except (TypeError, ValueError, KeyError) as exc:
                logger.warning("跳过损坏的会话记录 %s: %s", record["id"], exc)
                continue
            self._sessions[session.id] = session
        self.sweep(settings)

    def close(self) -> None:
        """释放内存缓存与锁；仅关闭自建连接，共享连接由外部统一关闭，保留库文件。"""
        self._sessions.clear()
        self._locks.clear()
        if self._store is not None and self._owns_store:
            self._store.close()

    def _new_id(self) -> str:
        while True:
            sid = secrets.token_urlsafe(9)
            if sid not in self._sessions:
                return sid

    def _lock_for(self, sid: str) -> asyncio.Lock:
        return self._locks.setdefault(sid, asyncio.Lock())

    def _is_locked(self, sid: str) -> bool:
        lock = self._locks.get(sid)
        return bool(lock and lock.locked())

    def _release(self, sid: str) -> None:
        lock = self._locks.get(sid)
        if lock and lock.locked():
            lock.release()

    def get(self, sid: str) -> Session | None:
        """返回会话对象引用（只读查询用，勿在外部直接修改）。"""
        return self._sessions.get(sid)

    @property
    def active_count(self) -> int:
        return len(self._sessions)

    def stats(self, settings: Settings | None = None) -> dict[str, Any]:
        return {
            "active": len(self._sessions),
            "max": settings.max_sessions if settings else 0,
            "ttl_minutes": settings.session_ttl_minutes if settings else 0,
            "persistence": "sqlite" if self.persistent else "memory",
            "db_path": self._store.path.name if self._store is not None else None,
        }

    def _summary(self, session: Session) -> dict[str, Any]:
        """构造会话列表条目：仅含展示摘要，不返回完整 messages 与工具载荷。"""
        return {
            "id": session.id,
            "title": title_of(session),
            "turns": len(session.turns),
            "cost_cny": round(sum(float(t.cost_cny or 0) for t in session.turns), 6),
            "tokens_in": sum(int((t.usage or {}).get("prompt_tokens") or 0) for t in session.turns),
            "tokens_out": sum(int((t.usage or {}).get("completion_tokens") or 0) for t in session.turns),
            "created_at": float(session.created_at),
            "updated_at": float(session.updated_at),
            "busy": self._is_locked(session.id),
        }

    def list_summaries(self, settings: Settings | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """按最近更新倒序返回会话摘要；传入 settings 时先执行惰性回收。"""
        if settings is not None:
            self.sweep(settings)
        ordered = sorted(
            self._sessions.values(),
            key=lambda s: (s.updated_at, s.created_at),
            reverse=True,
        )
        if limit > 0:
            ordered = ordered[:limit]
        return [self._summary(s) for s in ordered]

    def get_detail(self, sid: str) -> dict[str, Any] | None:
        """返回单会话摘要与逐轮展示记录；不存在时返回 None。"""
        session = self._sessions.get(sid)
        if session is None:
            return None
        return {
            **self._summary(session),
            "turns": [
                {
                    "turn": t.turn,
                    "user": t.user,
                    "answer": t.answer,
                    "usage": dict(t.usage or {}),
                    "cost_cny": float(t.cost_cny or 0),
                    "loops": int(t.loops or 1),
                    "tools": list(t.tools or []),
                    "created_at": float(t.created_at),
                }
                for t in session.turns
            ],
        }

    def sweep(self, settings: Settings) -> int:
        """惰性清理：空闲超时与 LRU 上限；跳过正在事务中的会话并同步删库。"""
        now = time.time()
        ttl = max(1, settings.session_ttl_minutes) * 60
        removed_ids: list[str] = []
        for sid, sess in list(self._sessions.items()):
            if self._is_locked(sid):
                continue
            if now - sess.updated_at > ttl:
                self._sessions.pop(sid, None)
                removed_ids.append(sid)

        max_sessions = max(1, settings.max_sessions)
        while len(self._sessions) > max_sessions:
            idle = [(s.updated_at, sid) for sid, s in self._sessions.items() if not self._is_locked(sid)]
            if not idle:
                break
            _, sid = min(idle)
            self._sessions.pop(sid, None)
            removed_ids.append(sid)

        # 清理无会话且未被持有的孤儿锁，避免 reset/淘汰后锁对象残留
        for sid in list(self._locks):
            if sid not in self._sessions and not self._is_locked(sid):
                self._locks.pop(sid, None)
        if self._store is not None:
            self._store.delete_many(removed_ids)
        return len(removed_ids)

    def clear(self) -> None:
        """仅清理内存缓存与锁，不删除持久化数据（供测试与内存模式使用）。"""
        self._sessions.clear()
        self._locks.clear()

    async def prepare(
        self,
        session_id: str | None,
        message: str,
        settings: Settings,
    ) -> Prepared:
        """获取会话锁并返回只读历史快照；本轮 user 不写入会话，待 commit 提交。"""
        self.sweep(settings)
        sid = session_id if session_id and session_id in self._sessions else self._new_id()
        await self._lock_for(sid).acquire()
        # 取锁后再读取会话对象，确保并发等待者拿到 commit 替换后的最新实例
        session = self._sessions.get(sid)
        if session is None:
            now = time.time()
            session = Session(id=sid, created_at=now, updated_at=now)
            self._sessions[sid] = session
        # 始终计算裁剪预览：裁剪关闭时保留全量历史，并报告「若启用裁剪」的变化
        trimmed = _trim_history(session.messages, session.turns, settings)
        if settings.session_trim_enabled:
            history = trimmed.history
            evicted, truncated = trimmed.evicted_turns, trimmed.truncated_tools
            trim_start, kept_turns = trimmed.start, trimmed.kept_turns
            preview_chars = sum(_msg_chars(m) for m in history)
        else:
            history = copy.deepcopy(session.messages)
            evicted, truncated = 0, 0
            trim_start, kept_turns = 0, list(session.turns)
            preview_chars = sum(_msg_chars(m) for m in trimmed.history)
        turn_no = session.turns[-1].turn + 1 if session.turns else 1
        return Prepared(
            session=session,
            history=history,
            turn=turn_no,
            evicted_turns=evicted,
            truncated_tools=truncated,
            trim_enabled=settings.session_trim_enabled,
            history_chars=sum(_msg_chars(m) for m in history),
            preview_evicted_turns=trimmed.evicted_turns,
            preview_truncated_tools=trimmed.truncated_tools,
            preview_chars=preview_chars,
            trim_start=trim_start,
            kept_turns=kept_turns,
        )

    async def commit(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        *,
        user: str,
        answer: str,
        usage: dict[str, Any] | None = None,
        cost_cny: float = 0.0,
        loops: int = 1,
        tools: list[str] | None = None,
        trim_start: int | None = None,
        kept_turns: list[TurnRecord] | None = None,
    ) -> None:
        """原子覆盖本轮消息序列并登记轮次汇总，随后释放会话锁。

        传入 prepare() 得到的 trim_start / kept_turns 时，先丢弃已淘汰轮并按裁剪起点
        平移保留轮区间，确保 TurnRecord 的 [start, end) 与覆盖后的 messages 下标一致。
        """
        try:
            session = self._sessions.get(session_id)
            if session is None:
                return
            if kept_turns is not None:
                offset = max(0, trim_start or 0)
                turns = [
                    replace(t, start=max(0, t.start - offset), end=max(0, t.end - offset))
                    for t in kept_turns
                ]
            else:
                turns = list(session.turns)
            start = turns[-1].end if turns else 0
            turn_no = turns[-1].turn + 1 if turns else 1
            copied = copy.deepcopy(list(messages))
            now = time.time()
            updated = Session(
                id=session.id,
                messages=copied,
                turns=[
                    *turns,
                    TurnRecord(
                        turn=turn_no,
                        user=user,
                        answer=answer,
                        usage=dict(usage or {}),
                        cost_cny=float(cost_cny or 0),
                        loops=int(loops or 1),
                        tools=list(tools or []),
                        created_at=now,
                        start=start,
                        end=len(copied),
                    ),
                ],
                created_at=session.created_at,
                updated_at=now,
                version=session.version + 1,
            )
            # 先落库成功再替换内存，避免内存与磁盘出现单边提交
            if self._store is not None:
                self._store.upsert(self._serialize(updated))
            self._sessions[session_id] = updated
        finally:
            self._release(session_id)

    def rollback(self, session_id: str) -> None:
        """丢弃本轮变更并释放会话锁；此前历史保持不变。"""
        self._release(session_id)

    async def reset(self, session_id: str | None) -> None:
        """删除会话；若会话正在执行则等待其释放锁后再删除，保持幂等。"""
        if not session_id:
            return
        lock = self._lock_for(session_id)
        async with lock:
            if self._store is not None:
                self._store.delete(session_id)
            self._sessions.pop(session_id, None)

    @asynccontextmanager
    async def transaction(
        self,
        session_id: str | None,
        message: str,
        settings: Settings,
    ) -> AsyncIterator[Prepared]:
        """事务上下文：正常退出时若未调用 commit 则自动回滚，异常时必定回滚。"""
        prepared = await self.prepare(session_id, message, settings)
        try:
            yield prepared
        except BaseException:
            self.rollback(prepared.session.id)
            raise
        if self._is_locked(prepared.session.id):
            self.rollback(prepared.session.id)
