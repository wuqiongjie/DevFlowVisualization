"""DeepSeek OpenAI 兼容接口客户端：单次请求，无历史、无工具。"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .config import Settings


class DeepSeekError(Exception):
    """DeepSeek 接口或网络层错误，携带可供前端展示的中文说明。"""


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

    def payload(self, prompt: str, stream: bool) -> dict[str, Any]:
        """构造实际发往 DeepSeek Chat Completions 的请求体，供追踪展示复用。"""
        body: dict[str, Any] = {
            "model": self.s.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": stream,
        }
        # DeepSeek V4 默认开启思考模式；简易单次聊天默认关闭以降低时延与开销。
        body["thinking"] = {"type": "enabled" if self.s.thinking else "disabled"}
        if self.s.thinking:
            body["reasoning_effort"] = self.s.reasoning_effort
        if stream:
            body["stream_options"] = {"include_usage": True}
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

    async def chat(self, prompt: str) -> dict[str, Any]:
        """非流式单次聊天，返回 answer / reasoning / usage / model。"""
        async with httpx.AsyncClient(timeout=self.s.timeout, follow_redirects=True) as client:
            try:
                response = await client.post(
                    self.s.endpoint,
                    headers=self._headers(),
                    json=self.payload(prompt, stream=False),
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
                    "model": data.get("model", self.s.model),
                }
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise DeepSeekError(f"DeepSeek 响应格式异常：{exc}") from exc

    async def stream_chat(self, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """流式单次聊天，逐块 yield delta / reasoning，最后 yield usage。"""
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        async with httpx.AsyncClient(timeout=self.s.timeout, follow_redirects=True) as client:
            try:
                async with client.stream(
                    "POST", self.s.endpoint, headers=headers, json=self.payload(prompt, stream=True)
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
                        usage = chunk.get("usage")
                        if usage:
                            yield {"type": "usage", "usage": usage, "model": chunk.get("model", self.s.model)}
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
            except DeepSeekError:
                raise
            except httpx.HTTPError as exc:
                raise DeepSeekError(f"连接 DeepSeek API 失败：{exc}") from exc
