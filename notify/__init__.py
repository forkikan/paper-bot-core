"""通知出口。

约定：通知是**旁路**，不是主链路。任何发送失败都不应让引擎或对账退出非 0——
最坏情况是「事情做完了但没人被告知」，而不是「因为推不出去所以没做」。

当前只实现 KOOK，其它渠道（Webhook / 邮件 / 企业 IM）按 `kook.py` 的形状
补一个同签名的模块即可：`send_text(text, dry_run=None) -> dict`。

注意：这里**不**提前 `import kook`。子模块按需导入即可（`from notify import kook`
依然有效），提前导入会让 `python3 -m notify.kook` 触发 runpy 的重复导入告警。
"""

__all__ = ["kook"]
