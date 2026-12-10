"""通用 JSON Webhook 通知出口（支持 generic / 飞书 / 钉钉 / Slack）。

设计要点：

* **零第三方依赖**：仅用标准库 `urllib.request` + `json`，与 `notify.kook` 保持一致。
* **dry-run 是一等公民**：默认尊重 `config.PAPER_DRY_RUN`（默认 True），干跑时返回
  `{"ok": True, "dry_run": True, "format": ..., "payload": ...}`，不发一个字节。
* **凭据只从环境变量来**：`PBC_WEBHOOK_URL` / `PBC_WEBHOOK_FORMAT`，未配置时返回
  结构化错误字典而不抛异常，避免旁路通知拖垮主流程。
* **传输层一次重试**：4xx 客户端错误不重试；5xx / 网络超时等 1 秒重试一次。
* **无缝接入 `ReliableSender`**：`make_sender(...)` 直接返回可传给
  `notify.delivery.ReliableSender` 的 `send_fn(text) -> dict`。

CLI：

    python3 -m notify.webhook --preview --format feishu "示例告警"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

import config

__all__ = [
    "SUPPORTED_FORMATS",
    "build_payload",
    "make_sender",
    "send_text",
]

SUPPORTED_FORMATS: tuple[str, ...] = ("generic", "feishu", "dingtalk", "slack")


def build_payload(
    text: str,
    *,
    fmt: str = "generic",
    title: str = "",
) -> dict:
    """按目标平台构造标准 JSON 载荷。不支持的格式抛 ValueError。"""
    kind = str(fmt).strip().lower()
    if kind not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的 webhook 格式：{fmt!r}（支持：{', '.join(SUPPORTED_FORMATS)}）")

    if kind == "feishu":
        if title:
            return {
                "msg_type": "post",
                "content": {
                    "post": {
                        "zh_cn": {
                            "title": title,
                            "content": [[{"tag": "text", "text": text}]],
                        }
                    }
                },
            }
        return {"msg_type": "text", "content": {"text": text}}

    if kind == "dingtalk":
        content = f"{title}\n{text}" if title else text
        return {"msgtype": "text", "text": {"content": content}}

    if kind == "slack":
        content = f"*{title}*\n{text}" if title else text
        return {"text": content}

    # generic
    payload: dict[str, str] = {"text": text}
    if title:
        payload["title"] = title
    return payload


def _post_json(
    url: str,
    payload: dict,
    *,
    timeout: float = 8.0,
    headers: dict[str, str] | None = None,
) -> dict:
    """POST JSON 并返回结构化结果；任何网络/HTTP 异常转成错误字典。"""
    req_headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "paper-bot-core/1.0",
    }
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "status": exc.code, "error": f"HTTP {exc.code}: {body}"}
    except Exception as exc:  # noqa: BLE001 —— 旁路通知异常不得冒泡
        return {"ok": False, "status": 0, "error": f"{type(exc).__name__}: {exc}"}

    if 200 <= status < 300:
        # 飞书 / 钉钉在 HTTP 200 时可能通过 JSON 业务码报错（code/errcode != 0）
        try:
            parsed = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            code = parsed.get("code", parsed.get("errcode", 0))
            if isinstance(code, int) and code != 0:
                msg = parsed.get("msg") or parsed.get("errmsg") or body[:160]
                return {"ok": False, "status": status, "error": f"code={code} msg={msg}"}
        return {"ok": True, "status": status, "body": body[:200]}
    return {"ok": False, "status": status, "error": f"HTTP {status}: {body[:200]}"}


def send_text(
    text: str,
    *,
    title: str = "",
    dry_run: bool | None = None,
    url: str | None = None,
    fmt: str | None = None,
    timeout: float = 8.0,
    retry_delay: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """发送一条文本/标题通知到通用 JSON Webhook。"""
    target_fmt = (config.WEBHOOK_FORMAT if fmt is None else fmt) or "generic"
    try:
        payload = build_payload(text, fmt=target_fmt, title=title)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    is_dry = config.PAPER_DRY_RUN if dry_run is None else dry_run
    if is_dry:
        return {
            "ok": True,
            "dry_run": True,
            "format": str(target_fmt).strip().lower(),
            "payload": payload,
            "preview": text[:160],
        }

    target_url = config.WEBHOOK_URL if url is None else url
    if not str(target_url).strip():
        return {"ok": False, "error": "PBC_WEBHOOK_URL 未配置"}

    last: dict = {"ok": False, "error": "未发出"}
    for attempt in range(2):
        last = _post_json(str(target_url).strip(), payload, timeout=timeout)
        if last.get("ok"):
            return last
        status = int(last.get("status") or 0)
        if 400 <= status < 500:
            return last  # 4xx 客户端/签名错误不重试
        if attempt == 0 and retry_delay > 0:
            sleep_fn(retry_delay)
    return last


def make_sender(
    *,
    url: str | None = None,
    fmt: str | None = None,
    title: str = "",
    dry_run: bool | None = None,
    timeout: float = 8.0,
) -> Callable[[str], dict]:
    """构造可接入 `notify.delivery.ReliableSender` 的发送回调。"""
    def _send(text: str) -> dict:
        return send_text(
            text,
            title=title,
            dry_run=dry_run,
            url=url,
            fmt=fmt,
            timeout=timeout,
            retry_delay=0.0,  # 退避重试交由 ReliableSender 统一管理
        )
    return _send


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="通用 JSON Webhook 通知预览")
    ap.add_argument("text", nargs="?", default="paper-bot-core webhook 示例消息", help="消息正文")
    ap.add_argument("--title", default="", help="可选标题")
    ap.add_argument("--format", dest="fmt", default=None, choices=SUPPORTED_FORMATS, help="载荷格式")
    ap.add_argument("--preview", action="store_true", help="仅打印 JSON 载荷，不发送")
    args = ap.parse_args(argv)

    res = send_text(args.text, title=args.title, dry_run=True if args.preview else None, fmt=args.fmt)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
