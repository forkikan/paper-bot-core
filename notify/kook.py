"""KOOK（开黑啦）REST API 客户端：频道只读探测 + 出站 KMarkdown / 卡片 / 图片。

设计要点：

* **dry-run 是一等公民**。`config.PAPER_DRY_RUN` 默认 True，此时所有发送函数
  直接返回 `{"ok": True, "dry_run": True, "preview": ...}`，不发一个字节。
  想在生产环境验证「真的能发出去」，必须显式传 `dry_run=False`。
* **凭据只从环境变量来**（`KOOK_BOT_TOKEN` / `KOOK_CHANNEL_ID`），仓库里不落
  任何真实值。缺 token 时返回结构化错误而不是抛异常——调用方多半是 cron 里的
  旁路脚本，抛异常只会让日志里多一段 traceback。
* **发送带一次重试**。KOOK 偶发 5xx / 连接重置，重试一次的成本远低于丢一条告警。
* 卡片（`send_card`）用于「一眼看懂」的结构化消息：标题 + 主题色 + 若干字段。

对外函数：

    verify_channel(...)  -> dict   # 只读：token 有效？频道可见？
    get_bot_info(...)    -> dict   # 只读：机器人自己的 id / 名字
    send_text(text, ...) -> dict   # type=9 KMarkdown
    send_card(card, ...) -> dict   # type=10 卡片消息
    upload_asset(path, ...) -> dict
    send_image(path, ...) -> dict

CLI：

    python3 -m notify.kook --check     # 校验凭据与频道可见性（只读）
    python3 -m notify.kook --preview   # 打印一条示例卡片，不发送
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import config

__all__ = [
    "BASE_URL",
    "build_card",
    "get_bot_info",
    "send_card",
    "send_image",
    "send_markdown",
    "send_text",
    "upload_asset",
    "verify_channel",
]

BASE_URL = "https://www.kookapp.cn/api/v3"

# 卡片主题色：KOOK 接受 #RRGGBB。语义色由调用方决定，这里只给默认值。
DEFAULT_THEME = "#2E7D32"


# ---------------------------------------------------------------- 内部：HTTP


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": "paper-bot-core/1.0",
    }


def _request(
    endpoint: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str = "",
    timeout: float = 8.0,
) -> dict:
    """发一次请求并解析 JSON；网络/解析错误转成 `{"code": -1, "message": ...}`。"""
    url = f"{BASE_URL}/{endpoint}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=_headers(token), method=method)
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        return {"code": -1, "message": f"HTTP {exc.code}: {body}"}
    except Exception as exc:  # noqa: BLE001 - 旁路模块，任何网络异常都不该冒泡
        return {"code": -1, "message": f"{type(exc).__name__}: {exc}"}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"code": -1, "message": f"非 JSON 响应：{raw[:120]}"}


def _send_with_retry(endpoint: str, body: dict, token: str) -> dict:
    """POST 一次，失败后等 1s 再试一次。返回 KOOK 的原始响应。"""
    last: dict = {"code": -1, "message": "未发出"}
    for attempt in range(2):
        last = _request(endpoint, method="POST", payload=body, token=token)
        if last.get("code") == 0:
            return last
        # token 错 / 参数错这类 4xx 重试没有意义，只重试传输层问题
        msg = str(last.get("message", ""))
        if msg.startswith("HTTP 4"):
            return last
        if attempt == 0:
            time.sleep(1.0)
    return last


# ---------------------------------------------------------------- 只读探测


def verify_channel(token: str | None = None, channel_id: str | None = None) -> dict:
    """只读校验：token 是否有效、目标频道是否可见。不发送任何消息。"""
    tok = token if token is not None else config.KOOK_BOT_TOKEN
    cid = channel_id if channel_id is not None else config.KOOK_CHANNEL_ID
    if not tok or not cid:
        return {"ok": False, "error": "KOOK_BOT_TOKEN 或 KOOK_CHANNEL_ID 未配置"}

    res = _request(f"channel/view?target_id={urllib.parse.quote(str(cid))}", token=tok)
    data = res.get("data") or {}
    return {
        "ok": res.get("code") == 0,
        "code": res.get("code"),
        "message": res.get("message", ""),
        "channel_id": data.get("id", cid),
        "channel_name": data.get("name", ""),
        "guild_id": data.get("guild_id", ""),
    }


def get_bot_info(token: str | None = None) -> dict:
    """只读：返回机器人自身 id / 用户名，用来确认 token 属于哪个应用。"""
    tok = token if token is not None else config.KOOK_BOT_TOKEN
    if not tok:
        return {"ok": False, "id": "", "username": "", "error": "KOOK_BOT_TOKEN 未配置"}
    res = _request("user/me", token=tok)
    data = res.get("data") or {}
    return {
        "ok": res.get("code") == 0,
        "id": str(data.get("id", "")),
        "username": str(data.get("username", "")),
        "error": "" if res.get("code") == 0 else str(res.get("message", "")),
    }


# ---------------------------------------------------------------- 出站


def send_text(
    text: str,
    dry_run: bool | None = None,
    token: str | None = None,
    channel_id: str | None = None,
) -> dict:
    """发一条 KMarkdown（type=9）。dry-run 时只回显前 160 字。"""
    is_dry = config.PAPER_DRY_RUN if dry_run is None else dry_run
    if is_dry:
        return {"ok": True, "dry_run": True, "preview": text[:160]}

    tok = token if token is not None else config.KOOK_BOT_TOKEN
    cid = channel_id if channel_id is not None else config.KOOK_CHANNEL_ID
    if not tok or not cid:
        return {"ok": False, "error": "KOOK_BOT_TOKEN 或 KOOK_CHANNEL_ID 未配置"}

    res = _send_with_retry("message/create", {"type": 9, "target_id": cid, "content": text}, tok)
    if res.get("code") == 0:
        return {"ok": True, "data": res.get("data")}
    return {"ok": False, "error": f"code={res.get('code')} msg={res.get('message', '')}"}


def build_card(
    *,
    title: str,
    text: str = "",
    theme: str = DEFAULT_THEME,
    fields: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """拼一个 KOOK 卡片（type=10 的 cards 数组）。

    `fields` 是 [(模块名, 内容), ...]，每项渲染成一个 text 模块。返回的列表本身
    可 JSON 序列化，也方便单测比对结构。
    """
    modules: list[dict] = [{"type": "section", "text": {"type": "kmarkdown", "content": f"**{title}**"}}]
    if text:
        modules.append({"type": "section", "text": {"type": "kmarkdown", "content": text}})
    for label, value in fields or []:
        modules.append({
            "type": "section",
            "text": {"type": "kmarkdown", "content": f"**{label}**\n{value}"},
        })
    return [{"type": "card", "theme": theme, "size": "lg", "modules": modules}]


def send_card(
    card: list[dict],
    dry_run: bool | None = None,
    token: str | None = None,
    channel_id: str | None = None,
) -> dict:
    """发卡片消息（type=10）。`card` 由 `build_card()` 产出或自行拼装。"""
    is_dry = config.PAPER_DRY_RUN if dry_run is None else dry_run
    if is_dry:
        raw = json.dumps(card, ensure_ascii=False)
        return {"ok": True, "dry_run": True, "preview": raw[:160]}

    tok = token if token is not None else config.KOOK_BOT_TOKEN
    cid = channel_id if channel_id is not None else config.KOOK_CHANNEL_ID
    if not tok or not cid:
        return {"ok": False, "error": "KOOK_BOT_TOKEN 或 KOOK_CHANNEL_ID 未配置"}

    res = _send_with_retry(
        "message/create",
        {"type": 10, "target_id": cid, "content": json.dumps(card, ensure_ascii=False)},
        tok,
    )
    if res.get("code") == 0:
        return {"ok": True, "data": res.get("data")}
    return {"ok": False, "error": f"code={res.get('code')} msg={res.get('message', '')}"}


def upload_asset(file_path, token: str | None = None) -> dict:
    """上传文件到 KOOK 素材库（multipart），返回可引用的 url。"""
    tok = token if token is not None else config.KOOK_BOT_TOKEN
    if not tok:
        return {"ok": False, "error": "KOOK_BOT_TOKEN 未配置"}
    fp = Path(file_path)
    if not fp.is_file():
        return {"ok": False, "error": f"文件不存在：{fp}"}

    boundary = uuid.uuid4().hex
    body = bytearray()
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="file"; filename="{fp.name}"\r\n'.encode()
    body += b"Content-Type: application/octet-stream\r\n\r\n"
    body += fp.read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()

    req = urllib.request.Request(
        f"{BASE_URL}/asset/create",
        data=bytes(body),
        headers={
            "Authorization": f"Bot {tok}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "paper-bot-core/1.0",
        },
        method="POST",
    )
    try:
        raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        res = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    if res.get("code") == 0:
        return {"ok": True, "url": (res.get("data") or {}).get("url", "")}
    return {"ok": False, "error": f"code={res.get('code')} {res.get('message', '')}"}


def send_image(
    image_path,
    dry_run: bool | None = None,
    token: str | None = None,
    channel_id: str | None = None,
) -> dict:
    """先 upload_asset，再以图片消息（type=2）发出。默认尊重 config.PAPER_DRY_RUN。"""
    is_dry = config.PAPER_DRY_RUN if dry_run is None else dry_run
    if is_dry:
        return {"ok": True, "dry_run": True, "preview": str(image_path)}
    tok = token if token is not None else config.KOOK_BOT_TOKEN
    cid = channel_id if channel_id is not None else config.KOOK_CHANNEL_ID
    up = upload_asset(image_path, token=tok)
    if not up.get("ok"):
        return up
    res = _send_with_retry("message/create", {"type": 2, "target_id": cid, "content": up["url"]}, tok)
    ok = res.get("code") == 0
    return {"ok": ok, "url": up["url"], "error": "" if ok else f"code={res.get('code')} {res.get('message', '')}"}


# ---------------------------------------------------------------- CLI


def send_markdown(text: str, dry_run: bool | None = None, **kwargs) -> dict:
    """`send_text` 的别名：沿用 KOOK 官方对 type=9 的叫法。"""
    return send_text(text, dry_run=dry_run, **kwargs)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--check" in args:
        ch = verify_channel()
        bot = get_bot_info()
        print(f"dry_run={config.PAPER_DRY_RUN}  channel_ok={ch.get('ok')}  频道={ch.get('channel_name', '-')}")
        print(f"bot_ok={bot.get('ok')}  bot={bot.get('username', '-')}")
        if not ch.get("ok"):
            print(f"  原因：{ch.get('error') or ch.get('message')}")
        return 0 if ch.get("ok") else 1
    if "--preview" in args:
        card = build_card(
            title="示例告警卡片",
            text="这条消息只用于预览结构，不会真的发出去。",
            fields=[("账户", "main"), ("触发时间", "09:30:05")],
        )
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
