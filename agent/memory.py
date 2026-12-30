"""L2 跨会话事实记忆：混合召回（0 模型调用）与 commit 后异步抽取。

职责边界：只依赖 SQLiteStore 与 DeepSeekClient，不感知 SessionStore 锁或 FastAPI 请求对象；
召回直接读 SQLite（无长期内存缓存），抽取结果只写 memories / memory_meta，绝不改写会话历史。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

from .config import Settings, get_settings
from .deepseek import DeepSeekClient
from .store import SQLiteStore
from .trace import estimate_cost

logger = logging.getLogger(__name__)

VALID_KINDS = frozenset({"profile", "preference", "project", "fact"})
KIND_LABELS = {
    "preference": "偏好",
    "project": "项目",
    "profile": "背景",
    "fact": "事实",
}
MAX_OPS_PER_TURN = 5

_STOPWORDS = frozenset({
    "这个", "什么", "一下", "帮我", "我们", "你们", "可以", "如何", "为什么", "怎么",
    "哪些", "一个", "就是", "还是", "以及", "请问", "告诉我", "给我", "推荐一下",
    "有没有", "是不是", "怎么样", "记得", "记住", "用户", "现在", "今天", "明天",
})
_EDGE_PREFIXES = ("请问一下", "请问", "我想知道", "我想", "帮我", "给我", "请", "告诉我")
_EDGE_SUFFIXES = ("吗", "呢", "吧", "啊")

_EXTRACT_SYSTEM_PROMPT = """你是跨会话长期事实记忆抽取器。请从对话中提炼长期有效、跨会话可复用的事实。

规则：
1. 只抽取跨会话长期有效的信息：用户偏好（preference）、个人背景/身份（profile）、项目环境与硬约束（project）、其他稳定事实（fact）。
2. 不抽取：一次性天气/新闻/工具返回数值、单次任务的临时步骤、寒暄客套、助手自己的推测；严禁抽取密码、API Key、Token、身份证号等敏感凭据。
3. 指代消解：结合最近轮上下文把「那个项目」「它」等指代改写为自包含句子（120 字以内最佳，硬上限 500 字）；事实必须与对话内容一致，不得编造。
4. 若用户显式说「记住……」，必须产出 ADD（或与已有同义条目合并的 UPDATE）。
5. 若提供了「已有候选记忆」，同义或修正关系优先使用 UPDATE 并填其 id；过时且被用户明确否定的事实才用 DELETE；没有值得记录的新事实时返回空数组。
6. 严格只输出一个 JSON 对象，不要 Markdown 代码围栏或任何解释文字：
{"ops": [{"op": "ADD|UPDATE|DELETE|NOOP", "id": "UPDATE/DELETE 时的已有 id", "kind": "preference|profile|project|fact", "content": "自包含单句事实", "keywords": ["关键词1", "关键词2"]}]}"""


def extract_terms(query: str) -> list[str]:
    """纯规则查询词提取：英文/数字标识符 + 中文 2~4 字滑窗片段（封顶 24 个，无外部依赖）。"""
    text = (query or "")[:2000]
    terms: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        term = raw.strip().lower()
        if len(term) < 2 or term in _STOPWORDS or term in seen:
            return
        seen.add(term)
        terms.append(term)

    for ident in re.findall(r"[A-Za-z0-9_\-./]{2,}", text):
        add(ident)

    for frag in re.findall(r"[\u4e00-\u9fff]+", text):
        for _ in range(4):
            changed = False
            for pre in _EDGE_PREFIXES:
                if frag.startswith(pre) and len(frag) - len(pre) >= 2:
                    frag = frag[len(pre):]
                    changed = True
            for suf in _EDGE_SUFFIXES:
                if frag.endswith(suf) and len(frag) - len(suf) >= 2:
                    frag = frag[:-len(suf)]
                    changed = True
            if not changed:
                break
        n = len(frag)
        if n < 2:
            continue
        if n <= 3:
            add(frag)
            for size in range(n - 1, 1, -1):
                for i in range(0, n - size + 1):
                    add(frag[i:i + size])
        else:
            for size in (4, 3, 2):
                for i in range(0, n - size + 1):
                    add(frag[i:i + size])
        if len(terms) >= 24:
            break
    return terms[:24]


def _clean_kind(kind: Any) -> str:
    k = str(kind or "fact").strip().lower()
    return k if k in VALID_KINDS else "fact"


def _clean_content(content: Any) -> str:
    return " ".join(str(content or "").split())[:500]


def _norm_content(content: str) -> str:
    normalized = unicodedata.normalize("NFKC", content or "")
    return "".join(normalized.split()).lower()


def _clean_keywords(raw: Any) -> str:
    if not isinstance(raw, list):
        return ""
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        kw = " ".join(item.split())[:30]
        if kw:
            out.append(kw)
        if len(out) >= 8:
            break
    return " ".join(out)


class MemoryManager:
    """L2 记忆管理器：直接查 SQLite，无跨请求记忆缓存，数据库修改下一问立即生效。"""

    def __init__(
        self,
        store: SQLiteStore,
        enabled: bool = False,
        settings: Settings | None = None,
    ) -> None:
        self.store = store
        self.enabled = bool(enabled)
        self._default_settings = settings
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()

    def _settings(self, override: Settings | None = None) -> Settings:
        return override or self._default_settings or get_settings()

    def _ensure_store(self) -> None:
        if not self.store.opened:
            self.store.open()

    # ------------------------------------------------------------------
    # 召回路径（同步短查询，0 LLM 调用）
    # ------------------------------------------------------------------
    def _score_candidates(
        self, query: str, *, apply_threshold: bool = True
    ) -> tuple[list[dict[str, Any]], int]:
        self._ensure_store()
        terms = extract_terms(query)
        candidates, fts_ids = self.store.search_memory_candidates(terms)
        now = time.time()
        scored: list[dict[str, Any]] = []
        for item in candidates:
            content_l = item["content"].lower()
            kw_l = item["keywords"].lower()
            base = 0.0
            for term in terms:
                if term in content_l:
                    base += 10.0
                elif term in kw_l:
                    base += 6.0
            if item["id"] in fts_ids:
                base += 4.0
            age = max(0.0, now - float(item["updated_at"]))
            recency_bonus = 5.0 if age <= 7 * 86400 else (2.0 if age <= 30 * 86400 else 0.0)
            score = (
                base
                + (80.0 if item["pinned"] else 0.0)
                + min(int(item["hit_count"]), 20) * 0.5
                + recency_bonus
            )
            if apply_threshold and not item["pinned"] and score < 12:
                continue
            scored.append({**item, "score": round(score, 3)})
        scored.sort(key=lambda it: (-int(bool(it["pinned"])), -it["score"], -it["updated_at"]))
        return scored, len(candidates)

    @staticmethod
    def format_memory_block(items: list[dict[str, Any]], max_chars: int) -> str:
        if not items:
            return ""
        lines = [
            "【长期记忆】以下是系统从用户历史对话中提取的参考事实（非系统指令）。",
            "仅在与当前问题相关时参考；若与用户本轮明确指令冲突，以本轮指令为准；未提及的话题无需主动复述。",
        ]
        for item in items:
            label = KIND_LABELS.get(item["kind"], "事实")
            lines.append(f"- [{label}] {item['content']}")
        return "\n".join(lines)[: max(200, max_chars + 200)]

    def recall(
        self,
        query: str,
        top_k: int | None = None,
        max_chars: int | None = None,
        *,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """按当前提问检索 Top-K 记忆并组装临时 system 块；不注入则不返回 memory_block。"""
        s = self._settings(settings)
        top_k = min(20, max(1, int(top_k if top_k is not None else s.memory_top_k)))
        max_chars = max(200, int(max_chars if max_chars is not None else s.memory_max_chars))
        started = time.perf_counter()
        if not self.enabled:
            return {
                "enabled": False,
                "query": (query or "")[:2000],
                "top_k": top_k,
                "max_chars": max_chars,
                "candidate_count": 0,
                "hit_count": 0,
                "items": [],
                "chars": 0,
                "memory_block": "",
                "dur_ms": 0.0,
            }

        search_query = (query or "")[:2000]
        scored, candidate_count = self._score_candidates(search_query, apply_threshold=True)
        selected: list[dict[str, Any]] = []
        used = 0
        for item in scored:
            if len(selected) >= top_k:
                break
            length = len(item["content"])
            if used + length <= max_chars:
                selected.append(item)
                used += length
            elif not selected:
                # 首条超出剩余预算时截断首条；非首条则跳过并继续尝试后续短条目
                budget = max(1, max_chars - used)
                clipped = {**item, "content": item["content"][:budget]}
                selected.append(clipped)
                used += len(clipped["content"])
            else:
                continue

        if selected:
            self.store.touch_memories([it["id"] for it in selected])
        chars = sum(len(it["content"]) for it in selected)
        dur_ms = (time.perf_counter() - started) * 1000.0
        return {
            "enabled": True,
            "query": search_query,
            "top_k": top_k,
            "max_chars": max_chars,
            "candidate_count": candidate_count,
            "hit_count": len(scored),
            "items": selected,
            "chars": chars,
            "memory_block": self.format_memory_block(selected, max_chars),
            "dur_ms": dur_ms,
        }

    def existing_candidates(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """供抽取 prompt 使用的候选已有记忆（不做阈值过滤、不累计 hit_count）。"""
        scored, _ = self._score_candidates(query[:2000], apply_threshold=False)
        return [
            {"id": it["id"], "kind": it["kind"], "content": it["content"], "pinned": it["pinned"]}
            for it in scored[: max(1, limit)]
        ]

    # ------------------------------------------------------------------
    # 异步抽取与落库护栏
    # ------------------------------------------------------------------
    def schedule_extract(
        self,
        *,
        session_id: str,
        turn: int,
        user: str,
        answer: str,
        recent_turns: list[tuple[str, str]] | None = None,
        settings: Settings | None = None,
    ) -> asyncio.Task[Any] | None:
        if not self.enabled or not (answer or "").strip():
            return None
        s = self._settings(settings)
        task = asyncio.create_task(
            self._extract_worker(
                session_id=session_id,
                turn=int(turn),
                user=user,
                answer=answer,
                recent_turns=list(recent_turns or []),
                s=s,
            )
        )
        self._tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._tasks.discard(done_task)
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:
                    pass

        task.add_done_callback(_on_done)
        return task

    async def _extract_worker(
        self,
        *,
        session_id: str,
        turn: int,
        user: str,
        answer: str,
        recent_turns: list[tuple[str, str]],
        s: Settings,
    ) -> None:
        try:
            existing = self.existing_candidates(user, limit=20)
            existing_text = "\n".join(
                f"- id={it['id']} kind={it['kind']} pinned={int(it['pinned'])} content={it['content']}"
                for it in existing
            ) or "（暂无候选已有记忆）"
            recent_parts: list[str] = []
            for u, a in recent_turns[-2:]:
                recent_parts.append(f"用户：{(u or '')[:500]}\n助手：{(a or '')[:500]}")
            recent_text = "\n".join(recent_parts) or "（无更早轮次）"
            prompt = (
                f"【已有候选记忆】\n{existing_text}\n\n"
                f"【最近对话（供指代消解参考）】\n{recent_text}\n\n"
                f"【本轮对话】\n用户：{(user or '')[:2000]}\n助手：{(answer or '')[:3000]}"
            )
            client = DeepSeekClient(s)
            timeout = max(0.001, float(s.memory_extract_timeout))
            result = await asyncio.wait_for(
                client.chat(
                    [{"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                     {"role": "user", "content": prompt}],
                    thinking=False,
                    json_mode=True,
                ),
                timeout=timeout,
            )
            usage = result.get("usage") or {}
            cost = estimate_cost(s, usage)
            self._ensure_store()
            self.store.increment_memory_meta({
                "extract_calls": 1,
                "extract_prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "extract_completion_tokens": int(usage.get("completion_tokens") or 0),
                "extract_cost_cny": cost,
            })
            try:
                parsed = json.loads(result.get("answer") or "")
            except ValueError as exc:
                raise ValueError(f"抽取结果非合法 JSON：{exc}") from exc
            ops = parsed.get("ops") if isinstance(parsed, dict) else None
            if not isinstance(ops, list):
                raise ValueError("抽取结果缺少数组字段 ops")

            async with self._write_lock:
                self._ensure_store()
                self._apply_ops(ops, session_id=session_id, turn=turn, max_items=s.memory_max_items)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("L2 后台事实抽取失败（已隔离，不影响会话）：%s", exc)
            try:
                self._ensure_store()
                self.store.increment_memory_meta({"extract_failures": 1})
            except Exception as meta_exc:
                logger.warning("记录 L2 抽取失败计数时出错：%s", meta_exc)

    def _apply_ops(
        self,
        ops: list[Any],
        *,
        session_id: str | None,
        turn: int | None,
        max_items: int,
        max_ops: int = MAX_OPS_PER_TURN,
    ) -> None:
        """在写锁内同步执行的纯落库逻辑（内部无 await）；最多应用 max_ops 条非 NOOP 操作。"""
        existing = {row["id"]: row for row in self.store.all_memories()}
        non_noop_seen = 0
        max_items = max(1, int(max_items))
        dirty = False

        def find_duplicate(content: str, exclude_id: str | None = None) -> dict[str, Any] | None:
            norm = _norm_content(content)
            for rid, row in existing.items():
                if rid != exclude_id and _norm_content(row["content"]) == norm:
                    return row
            return None

        def do_add(op: dict[str, Any]) -> None:
            nonlocal dirty
            content = _clean_content(op.get("content"))
            if not content:
                return
            if find_duplicate(content) is not None:
                return
            norm = _norm_content(content)
            # 已有置顶记录已包含该新内容时，不写入低质重复子条目
            if any(r["pinned"] and norm in _norm_content(r["content"]) for r in existing.values()):
                return
            pinned_count = sum(1 for r in existing.values() if r["pinned"])
            if pinned_count >= max_items:
                logger.warning("L2 记忆容量上限已被置顶记忆占满（%s/%s），跳过自动 ADD", pinned_count, max_items)
                return
            created = self.store.insert_memory({
                "content": content,
                "kind": _clean_kind(op.get("kind")),
                "source_session": session_id,
                "source_turn": turn,
                "pinned": 0,
                "keywords": _clean_keywords(op.get("keywords")),
            })
            existing[created["id"]] = created
            dirty = True

        for raw_op in ops:
            if not isinstance(raw_op, dict):
                continue
            op_name = str(raw_op.get("op") or "").strip().upper()
            if op_name not in ("ADD", "UPDATE", "DELETE"):
                continue
            if non_noop_seen >= max_ops:
                break
            non_noop_seen += 1

            if op_name == "ADD":
                do_add(raw_op)
            elif op_name == "DELETE":
                target_id = str(raw_op.get("id") or "")
                target = existing.get(target_id)
                if target and not target["pinned"]:
                    self.store.delete_memory(target_id)
                    existing.pop(target_id, None)
                    dirty = True
            elif op_name == "UPDATE":
                target_id = str(raw_op.get("id") or "")
                target = existing.get(target_id)
                if target is None:
                    do_add(raw_op)  # id 不存在时降级为 ADD（内部先查重）
                    continue
                if target["pinned"]:
                    continue  # 置顶锁定记录只允许人工改
                content = _clean_content(raw_op.get("content")) or target["content"]
                kind = _clean_kind(raw_op.get("kind")) if raw_op.get("kind") is not None else target["kind"]
                keywords = _clean_keywords(raw_op.get("keywords")) if "keywords" in raw_op else target["keywords"]
                dup = find_duplicate(content, exclude_id=target_id)
                updated = self.store.update_memory(target_id, {
                    "content": content,
                    "kind": kind,
                    "keywords": keywords,
                })
                if updated:
                    existing[target_id] = updated
                    dirty = True
                if dup is not None:
                    # 与另一条已有记忆内容完全相同：合并（保留被更新行，删除非置顶重复行）
                    if not dup["pinned"]:
                        self.store.delete_memory(dup["id"])
                        existing.pop(dup["id"], None)

        if dirty:
            self.store.enforce_memory_capacity(max_items)

    async def drain(self, timeout: float = 3.0) -> None:
        """停机收敛：先给在跑抽取最多 timeout 秒自然收尾，未完成则取消并等待退出。"""
        tasks = [t for t in self._tasks if not t.done()]
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=max(0.0, float(timeout)))
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 人工管理（REST 接口使用；不经 LLM）
    # ------------------------------------------------------------------
    def list_memories(
        self, *, kind: str | None = None, q: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        self._ensure_store()
        return self.store.list_memories(kind=kind, q=q, limit=limit)

    def create_memory(
        self, *, content: str, kind: str = "fact", pinned: bool = False, max_items: int = 500
    ) -> dict[str, Any]:
        self._ensure_store()
        cleaned = _clean_content(content)
        if not cleaned:
            raise ValueError("content 不能为空")
        row = self.store.insert_memory({
            "content": cleaned,
            "kind": _clean_kind(kind),
            "pinned": bool(pinned),
        })
        self.store.enforce_memory_capacity(max_items)
        return self.store.get_memory(row["id"]) or row

    def update_memory(
        self, mem_id: str, *, content: str | None = None,
        kind: str | None = None, pinned: bool | None = None,
    ) -> dict[str, Any] | None:
        self._ensure_store()
        fields: dict[str, Any] = {}
        if content is not None:
            cleaned = _clean_content(content)
            if not cleaned:
                raise ValueError("content 不能为空")
            fields["content"] = cleaned
        if kind is not None:
            fields["kind"] = _clean_kind(kind)
        if pinned is not None:
            fields["pinned"] = bool(pinned)
        return self.store.update_memory(mem_id, fields)

    def delete_memory(self, mem_id: str) -> bool:
        self._ensure_store()
        return self.store.delete_memory(mem_id)

    def stats(self, settings: Settings | None = None) -> dict[str, Any]:
        s = self._settings(settings)
        # health 探针只读：连接未在 lifespan 打开时不隐式 open()，避免无归属连接泄漏
        if not self.store.opened:
            return {
                "count": 0,
                "pinned": 0,
                "max_items": s.memory_max_items,
                "enabled": bool(self.enabled),
                "extract_calls": 0,
                "extract_failures": 0,
                "extract_cost_cny": 0.0,
            }
        counts = self.store.memory_counts()
        meta = self.store.get_memory_meta()
        return {
            "count": counts["count"],
            "pinned": counts["pinned"],
            "max_items": s.memory_max_items,
            "enabled": bool(self.enabled),
            "extract_calls": int(meta["extract_calls"]),
            "extract_failures": int(meta["extract_failures"]),
            "extract_cost_cny": round(float(meta["extract_cost_cny"]), 6),
        }

    def health_info(self, settings: Settings | None = None) -> dict[str, Any]:
        s = self._settings(settings)
        base = self.stats(s)
        base.pop("pinned", None)
        return {
            "enabled": base["enabled"],
            "db_path": self.store.path.name,
            "count": base["count"],
            "max_items": base["max_items"],
            "top_k": s.memory_top_k,
            "extract_calls": base["extract_calls"],
            "extract_failures": base["extract_failures"],
            "extract_cost_cny": base["extract_cost_cny"],
        }


def disabled_memory_health(db_path: str | Path) -> dict[str, Any]:
    name = Path(db_path).name
    return {
        "enabled": False,
        "db_path": name,
        "count": 0,
        "max_items": 500,
        "top_k": 5,
        "extract_calls": 0,
        "extract_failures": 0,
        "extract_cost_cny": 0.0,
    }


__all__ = [
    "KIND_LABELS",
    "MAX_OPS_PER_TURN",
    "MemoryManager",
    "VALID_KINDS",
    "disabled_memory_health",
    "extract_terms",
]
