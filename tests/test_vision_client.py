"""vision_client 的单元测试：用 unittest.mock 模拟 HTTP，不真实联网。"""

import base64
import io
import json
import os
import unittest
import urllib.error
from unittest import mock

from pv_topology.model.vision_client import (
    DEFAULT_BASE_URL,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DeepSeekVisionClient,
    VisionAPIError,
    VisionClient,
    VisionConfigurationError,
    VisionJSONParseError,
    VisionNetworkError,
    VisionResponseError,
    VisionTruncatedError,
    parse_json_content,
)


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def chat_response(content: str, finish_reason: str | None = None) -> bytes:
    choice = {"message": {"role": "assistant", "content": content}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    payload = {"choices": [choice]}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def http_error(code: int, body: bytes, reason: str = "error") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.test/chat/completions", code, reason, {}, io.BytesIO(body))


class ClientTestCase(unittest.TestCase):
    def make_client(self, opener, **kwargs):
        params = {
            "api_key": "test-key",
            "base_url": "https://example.test/v1/",
            "model": "test-vlm",
            "sleep": mock.Mock(),
            "opener": opener,
        }
        params.update(kwargs)
        return DeepSeekVisionClient(**params)

    def ask(self, client: DeepSeekVisionClient) -> dict:
        return client.ask_json(system="只输出 JSON。", prompt="列出组串。", max_tokens=256)


class RequestPayloadTests(ClientTestCase):
    def test_request_url_headers_and_multi_image_payload(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response('{"strings": [1, 2]}')))
        client = self.make_client(opener)
        images = [b"\x89PNG\r\n\x1a\nfirst", b"second-image-bytes"]

        result = client.ask_json(
            system="system-prompt",
            prompt="user-prompt",
            images=images,
            max_tokens=512,
        )

        self.assertEqual(result, {"strings": [1, 2]})
        self.assertEqual(opener.call_count, 1)
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        self.assertEqual(opener.call_args.kwargs, {"timeout": 120.0})
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(request.get_header("Content-type"), "application/json")

        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "test-vlm")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["max_tokens"], 512)
        self.assertEqual(payload["messages"][0], {"role": "system", "content": "system-prompt"})
        user = payload["messages"][1]
        self.assertEqual(user["role"], "user")
        self.assertEqual(user["content"][0], {"type": "text", "text": "user-prompt"})
        self.assertEqual(len(user["content"]), 3)
        for item, raw in zip(user["content"][1:], images, strict=True):
            self.assertEqual(item["type"], "image_url")
            url = item["image_url"]["url"]
            prefix = "data:image/png;base64,"
            self.assertTrue(url.startswith(prefix))
            self.assertEqual(base64.b64decode(url[len(prefix):]), raw)

    def test_text_only_and_options_omitted(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response('{"ok": true}')))
        client = self.make_client(opener, json_mode=False, timeout=5.0)

        self.assertEqual(self.ask(client), {"ok": True})

        request = opener.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["max_tokens"], 256)
        self.assertEqual(len(payload["messages"][1]["content"]), 1)
        self.assertEqual(payload["messages"][1]["content"][0]["type"], "text")
        self.assertEqual(opener.call_args.kwargs, {"timeout": 5.0})

    def test_default_model_and_max_tokens(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response('{"ok": true}')))
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "key"}, clear=True):
            client = DeepSeekVisionClient(opener=opener)
        self.assertEqual(client.model, DEFAULT_MODEL)
        self.assertEqual(client.max_tokens, DEFAULT_MAX_TOKENS)
        self.assertEqual(client.ask_json(system="s", prompt="p"), {"ok": True})
        payload = json.loads(opener.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["model"], DEFAULT_MODEL)
        self.assertEqual(payload["max_tokens"], DEFAULT_MAX_TOKENS)

    def test_truncated_response_retries_with_larger_token_budget(self):
        opener = mock.Mock(side_effect=[
            FakeResponse(chat_response('{"a": 1', finish_reason="length")),
            FakeResponse(chat_response('{"a": 2}', finish_reason="stop")),
        ])
        client = self.make_client(opener)
        result = client.ask_json(system="s", prompt="p", max_tokens=256)
        self.assertEqual(result, {"a": 2})
        self.assertEqual(opener.call_count, 2)
        first = json.loads(opener.call_args_list[0].args[0].data.decode("utf-8"))
        second = json.loads(opener.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertEqual((first["max_tokens"], second["max_tokens"]), (256, 512))

    def test_truncation_retry_stops_at_ceiling(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response('{"a": 1', finish_reason="length")))
        client = self.make_client(opener, max_tokens_ceiling=1024, truncation_retries=2)
        with self.assertRaises(VisionTruncatedError):
            client.ask_json(system="s", prompt="p", max_tokens=512)
        self.assertEqual(opener.call_count, 2)

    def test_environment_configuration_and_precedence(self):
        env = {
            "PV_VLM_API_KEY": "env-key",
            "PV_VLM_BASE_URL": "https://env.test/base/",
            "PV_VLM_MODEL": "env-model",
            "DEEPSEEK_API_KEY": "fallback-key",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            client = DeepSeekVisionClient()
            self.assertEqual(client.api_key, "env-key")
            self.assertEqual(client.base_url, "https://env.test/base")
            self.assertEqual(client.endpoint, "https://env.test/base/chat/completions")
            self.assertEqual(client.model, "env-model")

            explicit = DeepSeekVisionClient(
                api_key="arg-key", base_url="https://arg.test", model="arg-model"
            )
            self.assertEqual(explicit.api_key, "arg-key")
            self.assertEqual(explicit.base_url, "https://arg.test")
            self.assertEqual(explicit.model, "arg-model")

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fallback-key", "PV_VLM_MODEL": "m"}, clear=True):
            fallback = DeepSeekVisionClient()
            self.assertEqual(fallback.api_key, "fallback-key")
            self.assertEqual(fallback.base_url, DEFAULT_BASE_URL)

        with mock.patch.dict(os.environ, {"PV_VLM_MODEL": "m"}, clear=True):
            with self.assertRaises(VisionConfigurationError):
                DeepSeekVisionClient()

        with mock.patch.dict(os.environ, {"PV_VLM_API_KEY": "k"}, clear=True):
            default_model = DeepSeekVisionClient()
            self.assertEqual(default_model.model, DEFAULT_MODEL)

    def test_invalid_arguments_rejected(self):
        with self.assertRaises(VisionConfigurationError):
            DeepSeekVisionClient(api_key="  ", base_url="https://x", model="m")
        with self.assertRaises(VisionConfigurationError):
            DeepSeekVisionClient(api_key="k", base_url="  ", model="m")
        with self.assertRaises(ValueError):
            DeepSeekVisionClient(api_key="k", base_url="https://x", model="m", timeout=0)
        with self.assertRaises(ValueError):
            DeepSeekVisionClient(api_key="k", base_url="https://x", model="m", max_retries=-1)
        client = DeepSeekVisionClient(api_key="k", base_url="https://x", model="m", opener=mock.Mock())
        with self.assertRaises(TypeError):
            client.ask_json(system="s", prompt="p", images=["not-bytes"])
        with self.assertRaises(ValueError):
            client.ask_json(system="s", prompt="p", max_tokens=0)

    def test_protocol_membership(self):
        client = self.make_client(mock.Mock())
        self.assertIsInstance(client, VisionClient)


class JsonParsingTests(ClientTestCase):
    def test_code_fence_and_surrounding_prose(self):
        cases = [
            ("{\"a\": 1}", {"a": 1}),
            ("```json\n{\"a\": 2}\n```", {"a": 2}),
            ("```\n{\"a\": 3}\n```", {"a": 3}),
            ("结果如下：\n{\"a\": 4}\n以上。", {"a": 4}),
            ("说明文字\n```json\n{\"a\": 5}\n```\n结束", {"a": 5}),
        ]
        for content, expected in cases:
            with self.subTest(content=content):
                self.assertEqual(parse_json_content(content), expected)

    def test_client_parses_fenced_json(self):
        opener = mock.Mock(
            return_value=FakeResponse(chat_response('以下是结果：\n```json\n{"count": 7}\n```\n完成'))
        )
        client = self.make_client(opener)
        self.assertEqual(self.ask(client), {"count": 7})
        self.assertEqual(opener.call_count, 1)

    def test_non_dict_json_raises_without_retry(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response("[1, 2, 3]")))
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep)
        with self.assertRaises(VisionResponseError) as ctx:
            self.ask(client)
        self.assertNotIsInstance(ctx.exception, VisionJSONParseError)
        self.assertEqual(opener.call_count, 1)
        sleep.assert_not_called()

    def test_non_dict_json_in_code_fence_raises(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response('```json\n"text"\n```')))
        client = self.make_client(opener)
        with self.assertRaises(VisionResponseError):
            self.ask(client)
        self.assertEqual(opener.call_count, 1)

    def test_missing_choices_raises_response_error(self):
        opener = mock.Mock(return_value=FakeResponse(b'{"choices": []}'))
        client = self.make_client(opener)
        with self.assertRaises(VisionResponseError):
            self.ask(client)
        self.assertEqual(opener.call_count, 1)

    def test_parse_failure_retried_then_succeeds(self):
        opener = mock.Mock(
            side_effect=[
                FakeResponse(chat_response("这不是 JSON")),
                FakeResponse(chat_response('{"ok": true}')),
            ]
        )
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=2)
        self.assertEqual(self.ask(client), {"ok": True})
        self.assertEqual(opener.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_parse_failure_exhausts_retries(self):
        opener = mock.Mock(return_value=FakeResponse(chat_response("仍然不是 JSON")))
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=2, backoff_seconds=0.5, backoff_factor=3.0)
        with self.assertRaises(VisionJSONParseError):
            self.ask(client)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.5])


class HttpRetryTests(ClientTestCase):
    def test_retry_after_network_error_and_429_and_500(self):
        opener = mock.Mock(
            side_effect=[
                urllib.error.URLError("temporary dns failure"),
                http_error(429, b'{"error": "rate limited"}', "Too Many Requests"),
                http_error(500, b"internal error", "Internal Server Error"),
                FakeResponse(chat_response('{"ok": true}')),
            ]
        )
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=3)
        self.assertEqual(self.ask(client), {"ok": True})
        self.assertEqual(opener.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0, 4.0])

    def test_timeout_error_retried_then_raises_network_error(self):
        opener = mock.Mock(side_effect=[TimeoutError("timed out"), TimeoutError("timed out")])
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=1)
        with self.assertRaises(VisionNetworkError) as ctx:
            self.ask(client)
        self.assertIn("timed out", str(ctx.exception))
        self.assertEqual(opener.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_http_5xx_exhausted_raises_api_error_with_body(self):
        opener = mock.Mock(
            side_effect=[
                http_error(503, b'{"error": "overloaded"}', "Service Unavailable"),
                http_error(503, b'{"error": "still overloaded"}', "Service Unavailable"),
            ]
        )
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=1)
        with self.assertRaises(VisionAPIError) as ctx:
            self.ask(client)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.response_body, '{"error": "still overloaded"}')
        self.assertIn("still overloaded", str(ctx.exception))
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(opener.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_auth_and_parameter_errors_not_retried(self):
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                body = b'{"error": {"message": "invalid api key or parameter"}}'
                opener = mock.Mock(return_value=None)
                opener.side_effect = http_error(status, body, "Client Error")
                sleep = mock.Mock()
                client = self.make_client(opener, sleep=sleep, max_retries=3)
                with self.assertRaises(VisionAPIError) as ctx:
                    self.ask(client)
                self.assertEqual(ctx.exception.status_code, status)
                self.assertIn("invalid api key or parameter", str(ctx.exception))
                self.assertIn("invalid api key or parameter", ctx.exception.response_body)
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(opener.call_count, 1)
                sleep.assert_not_called()

    def test_malformed_http_body_retried(self):
        opener = mock.Mock(
            side_effect=[FakeResponse(b"not-json"), FakeResponse(chat_response('{"ok": 1}'))]
        )
        sleep = mock.Mock()
        client = self.make_client(opener, sleep=sleep, max_retries=1)
        self.assertEqual(self.ask(client), {"ok": 1})
        self.assertEqual(opener.call_count, 2)
        sleep.assert_called_once_with(1.0)


if __name__ == "__main__":
    unittest.main()
