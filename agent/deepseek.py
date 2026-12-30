"""DeepSeek OpenAI 兼容接口客户端：支持单次聊天与函数调用（工具调用）。"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .config import Settings


class DeepSeekError(Exception):
    """DeepSeek 接口或网络层错误，携带可供前端展示的中文说明。"""


def _parse_tool_calls(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将 OpenAI 格式的 tool_calls 归一为 {id, name, arguments(dict)}。"""
    calls: list[dict[str, Any]] = []
    for item in raw:
        fn = item.get("function") or {}
        args = fn.get("arguments") or "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {"_raw": args}
        calls.append(
            {
                "id": item.get("id") or "",
                "name": fn.get("name") or "",
                "arguments": args if isinstance(args, dict) else {"_raw": str(args)},
            }
        )
    return calls


class DeepSeekClient:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def _headers(self) -> dict[str, str]:
        if not self.s.api_key:
            raise DeepSeekError(
                "未配置 DEEPSEEK_API_KEY。请在项目根目录创建 .env 并写入 DEEPSEEK_API_KEY=sk-... 后重新发起请求。"
            )
        return {
            "Authorization": f"Bearer {self.s.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def payload(
        self,
        messages: str | list[dict[str, Any]],
        stream: bool,
        tools: list[dict[str, Any]] | None = None,
        thinking: bool | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        """构造实际发往 DeepSeek Chat Completions 的请求体，供追踪展示复用。"""
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        body: dict[str, Any] = {
            "model": self.s.model,
            "messages": messages,
            "stream": stream,
        }
        # DeepSeek V4 默认开启思考模式；简易单次对话默认关闭以降低时延与开销。
        use_thinking = self.s.thinking if thinking is None else thinking
        body["thinking"] = {"type": "enabled" if use_thinking else "disabled"}
        if use_thinking:
            body["reasoning_effort"] = self.s.reasoning_effort
        if stream:
            body["stream_options"] = {"include_usage": True}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    @staticmethod
    def _check(response: httpx.Response) -> None:
        if response.is_success:
            return
        detail = ""
        try:
            payload = response.json()
            err = payload.get("error")
            detail = err.get("message", "") if isinstance(err, dict) else str(err or "")
        except (ValueError, AttributeError):
            detail = response.text[:300]
        hint = ""
        if response.status_code in (401, 403):
            hint = "请检查 DEEPSEEK_API_KEY 是否有效及账户余额。"
        elif response.status_code == 404:
            hint = "请检查 DEEPSEEK_BASE_URL 与 DEEPSEEK_MODEL 是否正确。"
        raise DeepSeekError(
            f"DeepSeek API 返回 {response.status_code}" + (f"：{detail}" if detail else "") + (f"（{hint}）" if hint else "")
        )

    async def chat(
        self,
        messages: str | list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        thinking: bool | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        """非流式聊天，返回 answer / reasoning / usage / tool_calls / model。"""
        async with httpx.AsyncClient(timeout=self.s.timeout, follow_redirects=True) as client:
            try:
                response = await client.post(
                    self.s.endpoint,
                    headers=self._headers(),
                    json=self.payload(
                        messages, stream=False, tools=tools,
                        thinking=thinking, json_mode=json_mode,
                    ),
                )
            except httpx.HTTPError as exc:
                raise DeepSeekError(f"连接 DeepSeek API 失败：{exc}") from exc
            self._check(response)
            try:
                data = response.json()
                choice = data["choices"][0]["message"]
                return {
                    "answer": choice.get("content") or "",
                    "reasoning": choice.get("reasoning_content") or "",
                    "usage": data.get("usage") or {},
                    "tool_calls": _parse_tool_calls(choice.get("tool_calls") or []),
                    "model": data.get("model", self.s.model),
                }
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise DeepSeekError(f"DeepSeek 响应格式异常：{exc}") from exc

    async def stream_chat(
        self,
        messages: str | list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式聊天：逐块 yield delta / reasoning，结束时 yield tool_calls 或 usage。"""
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        model = self.s.model
        announced_tool_plan = False
        async with httpx.AsyncClient(timeout=self.s.timeout, follow_redirects=True) as client:
            try:
                async with client.stream(
                    "POST", self.s.endpoint, headers=headers,
                    json=self.payload(messages, stream=True, tools=tools),
                ) as response:
                    self._check(response)
                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(payload)
                        except ValueError:
                            continue
                        if chunk.get("error"):
                            err = chunk["error"]
                            raise DeepSeekError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                            model = chunk.get("model", model)
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield {"type": "delta", "content": content}
                        reasoning = delta.get("reasoning_content")
                        if reasoning:
                            yield {"type": "reasoning", "content": reasoning}
                        tcs = delta.get("tool_calls") or []
                        if tcs and not announced_tool_plan:
                            announced_tool_plan = True
                            yield {"type": "tool_planning"}
                        for tc in tcs:
                            idx = int(tc.get("index") or 0)
                            slot = calls.setdefault(
                                idx,
                                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += fn["arguments"]
            except DeepSeekError:
                raise
            except httpx.HTTPError as exc:
                raise DeepSeekError(f"连接 DeepSeek API 失败：{exc}") from exc

        if calls:
            yield {
                "type": "tool_calls",
                "calls": _parse_tool_calls([calls[k] for k in sorted(calls)]),
                "usage": usage,
                "model": model,
            }
        else:
            yield {"type": "usage", "usage": usage, "model": model}
