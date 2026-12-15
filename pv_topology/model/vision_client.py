"""DeepSeek 多模态（视觉语言模型）客户端，用于无人值守光伏拓扑提取中无法由规则判定的截图识读。

只依赖标准库，通过 OpenAI 兼容的 ``POST {base_url}/chat/completions`` 接口发送
系统提示、用户提示与 PNG 截图（data URL），并返回解析后的 JSON 对象。

配置优先级：显式构造参数 > 环境变量 > 默认值。

环境变量：
- ``PV_VLM_API_KEY``，未设置时回退 ``DEEPSEEK_API_KEY``（必需）
- ``PV_VLM_BASE_URL``，默认 ``https://api.deepseek.com``
- ``PV_VLM_MODEL``，默认 ``deepseek-flash``（官方最新多模态模型名，见 2026-12-14 文档）

默认使用官方 JSON 输出模式（``response_format={'type': 'json_object'}``）和 8192 个输出 token 上限，
两者均可通过构造参数或 ``ask_json`` 参数覆盖。

用法示例::

    from pv_topology.model.vision_client import DeepSeekVisionClient

    client = DeepSeekVisionClient()  # 从环境变量读取 API key / model
    result = client.ask_json(
        system="你是光伏电气图纸识读助手，只输出 JSON。",
        prompt="识别截图中的组串编号与接入的逆变器，输出 {\"strings\": [...]}。",
        images=[png_bytes],
        max_tokens=1024,
    )

错误语义：
- ``VisionConfigurationError``：缺少或非法的配置（api_key / model / base_url、参数越界）。
- ``VisionNetworkError``：连接失败、超时等网络错误，已按上限重试。
- ``VisionAPIError``：服务端返回非 2xx；保留 status_code 与 response_body。
  429 与 5xx 有限重试，其余 4xx（认证、参数错误等）立即抛出，不重试。
- ``VisionJSONParseError``：响应体或模型输出的 JSON 无法解析，已按上限重试。
- ``VisionResponseError``：响应结构不符合契约或模型输出不是 JSON 对象，不重试。
- ``VisionTruncatedError``：模型输出因 ``max_tokens`` 截断；先自动翻倍上限重试，达到上限或次数后抛出。
- ``VisionClientError``：以上异常的基类。
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol, runtime_checkable

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_MAX_TOKENS_CEILING = 65536
DEFAULT_TRUNCATION_RETRIES = 3
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = 1.0
DEFAULT_BACKOFF_FACTOR = 2.0

_FENCE_RE = re.compile(r"```(?:[A-Za-z0-9_+-]+)?\s*(.*?)```", re.DOTALL)
_PREVIEW_LIMIT = 500


class VisionClientError(Exception):
    """视觉模型客户端异常基类。"""


class VisionConfigurationError(VisionClientError):
    """配置缺失或非法。"""


class VisionNetworkError(VisionClientError):
    """网络连接失败或超时。"""


class VisionAPIError(VisionClientError):
    """API 返回非 2xx 响应。"""

    def __init__(self, *, status_code: int, response_body: str, retryable: bool = False) -> None:
        self.status_code = status_code
        self.response_body = response_body
        self.retryable = retryable
        super().__init__(f"视觉模型 API 返回 HTTP {status_code}: {_preview(response_body)}")


class VisionResponseError(VisionClientError):
    """响应结构不符合契约，或模型输出不是 JSON 对象。"""


class VisionTruncatedError(VisionResponseError):
    """模型输出因 max_tokens 截断。"""


class VisionJSONParseError(VisionResponseError):
    """响应体或模型输出无法解析为 JSON，可有限重试。"""


def _preview(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"...（共 {len(text)} 字符）"


def _require_dict(value: Any, source: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    raise VisionResponseError(
        f"模型返回的 JSON 不是对象（得到 {type(value).__name__}）：{_preview(source)}"
    )


def _scan_for_dict(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index != -1:
        try:
            value, _ = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict):
            return value
        index = text.find("{", index + 1)
    return None


def parse_json_content(content: str) -> dict[str, Any]:
    """从模型输出文本中解析 JSON 对象，兼容代码块围栏与前后说明文字。"""
    if not isinstance(content, str) or not content.strip():
        raise VisionJSONParseError("模型返回内容为空")
    stripped = content.strip()
    try:
        return _require_dict(json.loads(stripped), stripped)
    except json.JSONDecodeError:
        pass
    for match in _FENCE_RE.finditer(stripped):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            return _require_dict(json.loads(block), block)
        except json.JSONDecodeError:
            pass
        found = _scan_for_dict(block)
        if found is not None:
            return found
    found = _scan_for_dict(stripped)
    if found is not None:
        return found
    raise VisionJSONParseError(f"无法从模型返回内容中解析 JSON 对象：{_preview(stripped)}")


def _decode_response_body(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VisionJSONParseError(f"HTTP 响应体不是合法 JSON：{_preview(text)}") from exc
    if not isinstance(payload, dict):
        raise VisionResponseError(f"HTTP 响应体不是 JSON 对象：{_preview(text)}")
    return payload


def _extract_content(payload: dict[str, Any]) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise VisionResponseError(
            f"响应缺少 choices[0].message.content：{_preview(json.dumps(payload, ensure_ascii=False))}"
        ) from exc
    if not isinstance(content, str):
        raise VisionResponseError(
            f"choices[0].message.content 不是字符串：{_preview(json.dumps(payload, ensure_ascii=False))}"
        )
    return content


def _extract_finish_reason(payload: dict[str, Any]) -> str | None:
    try:
        reason = payload["choices"][0].get("finish_reason")
    except (AttributeError, IndexError, KeyError, TypeError):
        return None
    return reason if isinstance(reason, str) else None


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


@runtime_checkable
class VisionClient(Protocol):
    """视觉语言模型客户端协议。"""

    def ask_json(
        self,
        *,
        system: str,
        prompt: str,
        images: list[bytes] | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """发送提示与可选图片，返回解析后的 JSON 对象。"""
        ...


class DeepSeekVisionClient:
    """OpenAI 兼容 chat/completions 接口的多模态 JSON 客户端。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        max_tokens: int | None = DEFAULT_MAX_TOKENS,
        max_tokens_ceiling: int = DEFAULT_MAX_TOKENS_CEILING,
        truncation_retries: int = DEFAULT_TRUNCATION_RETRIES,
        timeout: float = DEFAULT_TIMEOUT,
        json_mode: bool = True,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
        sleep: Callable[[float], None] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        resolved_key = (api_key or _env("PV_VLM_API_KEY") or _env("DEEPSEEK_API_KEY") or "").strip()
        if not resolved_key:
            raise VisionConfigurationError(
                "缺少 API key：请显式传入 api_key，或设置环境变量 PV_VLM_API_KEY / DEEPSEEK_API_KEY"
            )
        resolved_base = (base_url or _env("PV_VLM_BASE_URL") or DEFAULT_BASE_URL).strip()
        if not resolved_base:
            raise VisionConfigurationError("base_url 不能为空")
        resolved_model = (model or _env("PV_VLM_MODEL") or DEFAULT_MODEL).strip()
        if max_tokens is not None and (
                not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0):
            raise ValueError(f"max_tokens 必须是正整数或 None，收到 {max_tokens!r}")
        if (not isinstance(max_tokens_ceiling, int) or isinstance(max_tokens_ceiling, bool)
                or max_tokens_ceiling <= 0):
            raise ValueError(f"max_tokens_ceiling 必须是正整数，收到 {max_tokens_ceiling!r}")
        if (not isinstance(truncation_retries, int) or isinstance(truncation_retries, bool)
                or truncation_retries < 0):
            raise ValueError(f"truncation_retries 必须是非负整数，收到 {truncation_retries!r}")
        if timeout <= 0:
            raise ValueError(f"timeout 必须大于 0，收到 {timeout!r}")
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
            raise ValueError(f"max_retries 必须是非负整数，收到 {max_retries!r}")
        if backoff_seconds < 0:
            raise ValueError(f"backoff_seconds 不能为负，收到 {backoff_seconds!r}")
        if backoff_factor <= 0:
            raise ValueError(f"backoff_factor 必须大于 0，收到 {backoff_factor!r}")
        self.api_key = resolved_key
        self.base_url = resolved_base.rstrip("/")
        self.model = resolved_model
        self.max_tokens = max_tokens
        self.max_tokens_ceiling = max_tokens_ceiling
        self.truncation_retries = truncation_retries
        self.timeout = float(timeout)
        self.json_mode = bool(json_mode)
        self.max_retries = max_retries
        self.backoff_seconds = float(backoff_seconds)
        self.backoff_factor = float(backoff_factor)
        self._sleep = sleep
        self._opener = opener

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _build_payload(
        self,
        *,
        system: str,
        prompt: str,
        images: list[bytes] | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        if not isinstance(system, str) or not system.strip():
            raise ValueError("system 必须是非空字符串")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 必须是非空字符串")
        if max_tokens is not None:
            if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
                raise ValueError(f"max_tokens 必须是正整数或 None，收到 {max_tokens!r}")
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for position, image in enumerate(images or []):
            if not isinstance(image, (bytes, bytearray, memoryview)):
                raise TypeError(f"images[{position}] 必须是 bytes，收到 {type(image).__name__}")
            encoded = base64.b64encode(bytes(image)).decode("ascii")
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{encoded}"},
            })
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "stream": False,
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload

    def _build_request(self, payload: dict[str, Any]) -> urllib.request.Request:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return urllib.request.Request(
            self.endpoint,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            method="POST",
        )

    def _send(self, request: urllib.request.Request) -> bytes:
        open_url = self._opener or urllib.request.urlopen
        try:
            with open_url(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            retryable = exc.code == 429 or 500 <= exc.code < 600
            raise VisionAPIError(status_code=exc.code, response_body=body, retryable=retryable) from exc
        except urllib.error.URLError as exc:
            raise VisionNetworkError(f"请求视觉模型失败：{exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            raise VisionNetworkError(f"请求视觉模型失败：{exc}") from exc

    @staticmethod
    def _is_retryable(error: VisionClientError) -> bool:
        if isinstance(error, VisionNetworkError):
            return True
        if isinstance(error, VisionAPIError):
            return error.retryable
        return isinstance(error, VisionJSONParseError)

    def _wait(self, attempt: int) -> None:
        delay = self.backoff_seconds * (self.backoff_factor ** attempt)
        if self._sleep is not None:
            self._sleep(delay)
        else:
            time.sleep(delay)

    def ask_json(
        self,
        *,
        system: str,
        prompt: str,
        images: list[bytes] | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """发送 system/prompt/images，返回模型输出的 JSON 对象。"""
        effective_max_tokens = self.max_tokens if max_tokens is None else max_tokens
        truncations = 0
        while True:
            payload = self._build_payload(system=system, prompt=prompt, images=images,
                                          max_tokens=effective_max_tokens)
            request = self._build_request(payload)
            last_error: VisionClientError | None = None
            retry_with_more_tokens = False
            for attempt in range(self.max_retries + 1):
                try:
                    raw = self._send(request)
                    envelope = _decode_response_body(raw)
                    content = _extract_content(envelope)
                    if _extract_finish_reason(envelope) == "length":
                        raise VisionTruncatedError(
                            "模型输出因 max_tokens 截断；请增大 max_tokens 或减少输入规模")
                    return parse_json_content(content)
                except VisionTruncatedError as exc:
                    if (effective_max_tokens is not None
                            and effective_max_tokens < self.max_tokens_ceiling
                            and truncations < self.truncation_retries):
                        effective_max_tokens = min(self.max_tokens_ceiling, effective_max_tokens * 2)
                        truncations += 1
                        last_error = exc
                        retry_with_more_tokens = True
                        break
                    raise
                except VisionClientError as exc:
                    if not self._is_retryable(exc):
                        raise
                    last_error = exc
                if attempt < self.max_retries:
                    self._wait(attempt)
            if retry_with_more_tokens:
                continue
            assert last_error is not None
            raise last_error
