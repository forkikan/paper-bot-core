"""notify.webhook 单元测试：载荷格式、干跑隔离、重试语义与 ReliableSender 集成。

关键安全护栏：整个测试模块禁止任何真实网络请求（显式 patch urllib.request.urlopen
并隔离 config.WEBHOOK_URL / PAPER_DRY_RUN），确保单测绝不误推真实群消息。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest import mock

import config
from notify import webhook
from notify.delivery import ReliableSender


class _FakeResponse:
    def __init__(self, body: str = '{"code": 0}', status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


class TestWebhookPayloads(unittest.TestCase):
    def test_generic_payload(self) -> None:
        self.assertEqual(webhook.build_payload("hello"), {"text": "hello"})
        self.assertEqual(
            webhook.build_payload("hello", title="告警"),
            {"text": "hello", "title": "告警"},
        )

    def test_feishu_text_and_post(self) -> None:
        self.assertEqual(
            webhook.build_payload("ping", fmt="feishu"),
            {"msg_type": "text", "content": {"text": "ping"}},
        )
        post = webhook.build_payload("body", fmt="feishu", title="标题")
        self.assertEqual(post["msg_type"], "post")
        self.assertEqual(post["content"]["post"]["zh_cn"]["title"], "标题")

    def test_dingtalk_and_slack(self) -> None:
        dt = webhook.build_payload("内容", fmt="dingtalk", title="标题")
        self.assertEqual(dt, {"msgtype": "text", "text": {"content": "标题\n内容"}})
        sl = webhook.build_payload("内容", fmt="slack", title="标题")
        self.assertEqual(sl, {"text": "*标题*\n内容"})

    def test_unsupported_format_raises(self) -> None:
        with self.assertRaises(ValueError):
            webhook.build_payload("x", fmt="unknown")
        res = webhook.send_text("x", fmt="unknown")
        self.assertFalse(res["ok"])


class TestWebhookDeliveryAndIsolation(unittest.TestCase):
    def test_dry_run_never_touches_network(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call network")):
            with mock.patch.object(config, "PAPER_DRY_RUN", True):
                res = webhook.send_text("测试消息", url="https://example.invalid/hook", fmt="feishu")
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["format"], "feishu")

    def test_missing_url_returns_structured_error(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call network")):
            with mock.patch.object(config, "WEBHOOK_URL", ""):
                res = webhook.send_text("测试", dry_run=False)
        self.assertFalse(res["ok"])
        self.assertIn("PBC_WEBHOOK_URL", res["error"])

    def test_http_200_success_and_business_code_error(self) -> None:
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse('{"code": 0}')):
            ok = webhook.send_text("ok", dry_run=False, url="https://example.invalid/hook")
        self.assertTrue(ok["ok"])

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse('{"code": 19024, "msg": "sign fail"}')):
            bad = webhook.send_text(
                "bad", dry_run=False, url="https://example.invalid/hook", retry_delay=0.0
            )
        self.assertFalse(bad["ok"])
        self.assertIn("19024", bad["error"])

    def test_4xx_does_not_retry_while_5xx_retries_once(self) -> None:
        err400 = urllib.error.HTTPError(
            "https://example.invalid/hook", 400, "Bad Request", {}, io.BytesIO(b"bad")
        )
        with mock.patch("urllib.request.urlopen", side_effect=err400) as m400:
            res = webhook.send_text("x", dry_run=False, url="https://example.invalid/hook", retry_delay=0.0)
        self.assertFalse(res["ok"])
        self.assertEqual(m400.call_count, 1)

        err502 = urllib.error.HTTPError(
            "https://example.invalid/hook", 502, "Bad Gateway", {}, io.BytesIO(b"gw")
        )
        with mock.patch("urllib.request.urlopen", side_effect=[err502, _FakeResponse('{"ok": true}')]) as m502:
            res2 = webhook.send_text("x", dry_run=False, url="https://example.invalid/hook", retry_delay=0.0)
        self.assertTrue(res2["ok"])
        self.assertEqual(m502.call_count, 2)

    def test_make_sender_integrates_with_reliable_sender(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_path = Path(tmp.name) / "pending.json"
        sender = ReliableSender(
            webhook.make_sender(url="https://example.invalid/hook", fmt="feishu", dry_run=False),
            state_path,
            backoffs=(0.0,),
            sleep_fn=lambda _: None,
            date_fn=lambda: "20261210",
        )
        with mock.patch("urllib.request.urlopen", side_effect=OSError("timeout")):
            r1 = sender.send("第一条")
        self.assertFalse(r1["ok"])
        self.assertTrue(r1["queued"])

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse('{"code": 0}')):
            r2 = sender.send("第二条")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["flushed"], 1)

    def test_cli_preview_outputs_valid_json(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = webhook.main(["--preview", "--format", "dingtalk", "--title", "巡检", "全部正常"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["format"], "dingtalk")


if __name__ == "__main__":
    unittest.main()
