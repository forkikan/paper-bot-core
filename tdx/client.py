"""通达信行情服务器连接。

只做三件事：建立连接并完成 2026-09 新协议握手、按帧收发请求、失败重连。
业务语义（同步/行情）在 ``sync.py`` / ``quote.py`` 中。
"""

from __future__ import annotations

import logging
import random
import socket
import time
from typing import Iterable

from . import protocol as p

log = logging.getLogger(__name__)

#: 公开可达的通达信行情节点（社区维护，可能随时下线）。
#: 可用 ``PBC_TDX_SERVERS=host:port,...`` 覆盖。
DEFAULT_SERVERS: tuple[str, ...] = (
    "101.33.225.16",
    "101.35.121.35",
    "101.42.164.241",
    "101.42.240.54",
    "101.43.159.194",
    "110.41.147.114",
    "110.41.2.72",
    "111.229.247.189",
    "111.230.186.52",
    "111.231.113.208",
    "116.205.163.254",
    "116.205.171.132",
    "116.205.183.150",
    "118.25.98.114",
    "119.97.185.59",
    "120.53.8.251",
    "121.36.225.169",
    "122.51.120.217",
    "122.51.232.182",
    "123.60.164.122",
    "123.60.70.228",
    "123.60.73.44",
    "123.60.84.66",
    "124.223.163.242",
    "124.70.133.119",
    "124.70.199.56",
    "124.71.187.122",
    "124.71.187.72",
    "124.71.9.153",
    "129.204.230.128",
    "150.158.160.2",
    "152.136.191.169",
    "159.75.29.111",
    "175.178.112.197",
    "175.178.128.227",
    "43.139.18.171",
    "43.139.95.83",
    "49.232.15.141",
    "62.234.50.143",
    "81.70.151.186",
    "81.71.32.47",
    "82.156.174.84",
    "82.156.214.79",
)

PORT = 7709


class TdxConnectionError(RuntimeError):
    """无法建立可用连接。"""


def parse_server(text: str) -> tuple[str, int]:
    host, _, port = text.partition(":")
    return host.strip(), int(port or PORT)


def candidate_servers(extra: Iterable[str] | None = None) -> list[tuple[str, int]]:
    """返回去重后的候选服务器；每次打乱顺序，避免集中打同一节点。"""
    seen: set[tuple[str, int]] = set()
    result: list[tuple[str, int]] = []
    for item in list(extra or []) + [f"{host}:{PORT}" for host in DEFAULT_SERVERS]:
        try:
            server = parse_server(item)
        except ValueError:
            continue
        if server not in seen:
            seen.add(server)
            result.append(server)
    random.shuffle(result)
    return result


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise ConnectionError("连接被对端关闭")
        chunks.extend(chunk)
    return bytes(chunks)


class TdxClient:
    """单连接客户端，线程不安全；一个线程一个实例。"""

    def __init__(
        self,
        server: tuple[str, int] | None = None,
        timeout: float = 4.0,
        candidates: Iterable[str] | None = None,
        max_servers: int = 8,
    ) -> None:
        self.timeout = timeout
        self._preferred = server
        self._candidates = candidate_servers(candidates)
        self.max_servers = max_servers
        self.server: tuple[str, int] | None = None
        self.sock: socket.socket | None = None
        self._requests = 0

    # ------------------------------------------------------------ 连接

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def connect(self) -> None:
        if self.sock is not None:
            return
        errors: list[str] = []

        servers: list[tuple[str, int]] = []
        if self._preferred:
            servers.append(self._preferred)
        servers.extend(self._candidates)
        servers = servers[: max(self.max_servers, 1)]

        for host, port in servers:
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((host, port), timeout=self.timeout)
                sock.settimeout(self.timeout)
                self._handshake(sock)
                self.sock = sock
                self.server = (host, port)
                log.debug("connected to %s:%s", host, port)
                return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{host}:{port} -> {exc}")
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

        raise TdxConnectionError(
            "无法连接任何通达信行情服务器，最后错误：\n  " + "\n  ".join(errors[-5:])
        )

    def _handshake(self, sock: socket.socket) -> None:
        for payload in (p.SETUP_PROBE, p.SETUP_AUTH):
            sock.sendall(payload)
            try:
                self._read_frame(sock)
            except socket.timeout:
                # 部分节点对握手包不回包；继续，由首个业务请求判断
                continue

    # ------------------------------------------------------------ 收发

    def _read_frame(self, sock: socket.socket) -> bytes:
        head = _recv_exact(sock, p.HEADER_SIZE)
        zip_size, unzip_size = p.parse_header(head)
        body = _recv_exact(sock, zip_size) if zip_size else b""
        return p.decompress_body(body, zip_size, unzip_size)

    def request(self, payload: bytes) -> bytes:
        self.connect()
        assert self.sock is not None
        for attempt in (0, 1):
            try:
                self.sock.sendall(payload)
                body = self._read_frame(self.sock)
                self._requests += 1
                return body
            except (OSError, ConnectionError, socket.timeout) as exc:
                self.close()
                if attempt == 0:
                    self.connect()
                    continue
                raise TdxConnectionError(f"请求失败: {exc}") from exc
        raise TdxConnectionError("unreachable")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def __enter__(self) -> "TdxClient":
        self.connect()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------ 业务命令

    def count(self, market: int) -> int:
        return p.parse_count(self.request(p.build_count_request(market)))

    def security_list(self, market: int, page_size: int = 1000) -> list[p.Security]:
        """拉取某市场全部证券列表。"""
        out: list[p.Security] = []
        start = 0
        while True:
            rows = p.parse_list(self.request(p.build_list_request(market, start)), market)
            out.extend(rows)
            if len(rows) < page_size:
                break
            start += page_size
            if start > 100_000:  # 防御：服务端异常时不要无限循环
                break
        return out

    def bars(
        self,
        code: str,
        market: int,
        category: int = 9,
        start: int = 0,
        count: int = p.MAX_PAGE,
        is_index: bool = False,
    ) -> list[p.Bar]:
        body = self.request(p.build_bars_request(category, market, code, start, count))
        return p.parse_bars(body, category, is_index=is_index)

    def xdxr(self, code: str, market: int) -> list[p.XdxrEvent]:
        return p.parse_xdxr(self.request(p.build_xdxr_request(market, code)))

    def quotes(self, items: list[tuple[int, str]]) -> list[dict]:
        return p.parse_quotes(self.request(p.build_quotes_request(items)))

    # ------------------------------------------------------------ 探测

    def ping(self) -> float:
        """完成一次真实请求并返回耗时（秒）。"""
        started = time.perf_counter()
        count = self.count(p.MARKET_SH)
        if count <= 0:
            raise TdxConnectionError("行情节点返回空证券数量")
        return time.perf_counter() - started
