"""通达信数据层。

对外主要入口::

    from tdx import TdxClient, sync, store

- ``TdxClient``  : 与行情服务器通信（协议见 ``protocol.py``）
- ``sync``       : 历史日线同步（替代手工「盘后数据下载」）
- ``store``      : 本地 vipdoc 读写（.day 文件）
"""

from .client import TdxClient, TdxConnectionError
from .protocol import Bar, Security, XdxrEvent
from . import store, sync

__all__ = [
    "TdxClient",
    "TdxConnectionError",
    "Bar",
    "Security",
    "XdxrEvent",
    "store",
    "sync",
]
