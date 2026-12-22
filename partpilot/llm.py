"""LLM 介面。真實版 AnthropicClient、離線版 FakeLLM，由建構子注入。"""
from __future__ import annotations

from typing import List, Optional
from copy import deepcopy
import json
import logging
import time
import anthropic

LOG = logging.getLogger(__name__)


class LLMError(Exception):
    """外部錯誤（逾時、429、5xx、格式錯）統一轉成這個。"""


class LLMResponse:
    def __init__(self, content: list, usage: dict, model: str, stop_reason: str):
        self.content = content          # [{"type":"text","text":...} | {"type":"tool_use","id","name","input"}]
        self.usage = usage              # {"input_tokens","output_tokens","cache_read_input_tokens","cache_creation_input_tokens"}
        self.model = model
        self.stop_reason = stop_reason  # "end_turn" | "tool_use" | ...


class FakeLLM:
    """依序回傳預先寫好的回應（list of dict：{"content": [...], "usage": {...}, "stop_reason": ...}）。記錄每次呼叫參數到 self.calls。"""

    def __init__(self, script: List[dict], model: str = "fake"):
        self.script = deepcopy(script)
        self.model = model
        self.calls: list[dict] = []

    def create(self, system: str, messages: list, tools: list, max_tokens: int = 2000,
               model: Optional[str] = None, tool_choice=None) -> LLMResponse:
        self.calls.append(deepcopy(dict(system=system, messages=messages, tools=tools,
                                        max_tokens=max_tokens, model=model or self.model,
                                        tool_choice=tool_choice)))
        if not self.script:
            raise LLMError("離線回應腳本已用完")
        response = self.script.pop(0)
        return LLMResponse(response.get("content", []), response.get("usage", {}),
                           response.get("model", model or self.model), response.get("stop_reason", "end_turn"))


class AnthropicClient:
    """用 anthropic SDK；api_key/base_url/model 由建構子傳入（來源是環境變數 LLM_API_KEY/LLM_BASE_URL/LLM_MODEL）。
    不可傳 temperature（此模型不接受）。system 與最後一個 tool 加 cache_control ephemeral 以利 prompt caching。"""

    def __init__(self, api_key: str, model: str, base_url: Optional[str] = None, timeout: float = 120):
        if not api_key.strip() or any(char.isspace() for char in api_key):
            raise LLMError("請設定有效的 LLM_API_KEY")
        if not model.strip():
            raise LLMError("請明確設定 LLM_MODEL")
        self.model = model
        try:
            self.client = anthropic.Anthropic(api_key=api_key, base_url=base_url,
                                              timeout=timeout, max_retries=0)
        except Exception as exc:
            raise LLMError("LLM 初始化錯誤：" + type(exc).__name__) from exc

    def _request(self, **kwargs):
        for attempt in range(2):
            try:
                return self.client.messages.create(**kwargs)
            except (anthropic.APIConnectionError, anthropic.APIStatusError) as exc:
                status = getattr(exc, "status_code", None)
                retryable = isinstance(exc, anthropic.APIConnectionError) or status == 429 or (
                    isinstance(status, int) and 500 <= status < 600)
                LOG.warning(json.dumps({"event": "llm_request_failed", "status": status,
                                        "error_type": type(exc).__name__, "attempt": attempt + 1}))
                if retryable and attempt == 0:
                    delay = 1.0
                    if isinstance(exc, anthropic.APIStatusError):
                        try:
                            delay = max(delay, float(exc.response.headers.get("Retry-After", "1")))
                        except ValueError:
                            pass
                    if delay <= 5:
                        time.sleep(delay)
                        continue
                if status in {401, 403}:
                    raise LLMError("模型服務驗證失敗，請檢查憑證與存取權限") from None
                if retryable:
                    raise LLMError("模型服務暫時無法使用") from None
                raise LLMError("模型服務拒絕請求，請檢查模型設定") from None
        raise AssertionError("unreachable")

    def create(self, system: str, messages: list, tools: list, max_tokens: int = 8000,
               model: Optional[str] = None, tool_choice=None) -> LLMResponse:
        cached_tools = deepcopy(tools)
        if cached_tools:
            cached_tools[-1]["cache_control"] = {"type": "ephemeral"}
        kwargs = {"tools": cached_tools} if cached_tools else {}
        if tool_choice and cached_tools:
            kwargs["tool_choice"] = tool_choice
        try:
            response = self._request(
                model=model or self.model, max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=messages, **kwargs)
            content = []
            for block in response.content:
                if block.type == "text":
                    content.append({"type": "text", "text": block.text})
                elif block.type == "tool_use":
                    content.append({"type": "tool_use", "id": block.id, "name": block.name, "input": block.input})
                else:
                    # thinking / redacted_thinking 等區塊原樣保留，工具回合要原樣送回
                    content.append(block.model_dump(exclude_none=True))
            usage = {key: getattr(response.usage, key, 0) or 0 for key in
                     ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
            return LLMResponse(content, usage, response.model, response.stop_reason)
        except LLMError:
            raise
        except Exception as exc:
            LOG.error(json.dumps({"event": "llm_response_invalid", "error_type": type(exc).__name__}))
            raise LLMError("模型服務回應格式錯誤") from None
