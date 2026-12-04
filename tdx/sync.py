"""历史行情同步：把通达信服务器上的日线拉取到本地 vipdoc。

这一步替代了「打开通达信客户端 → 盘后数据下载 → 等待」的手工流程。

典型用法::

    from tdx import sync
    jobs = sync.fetch_universe("a")                      # 全 A 股，增量
    jobs = sync.fetch_universe("index")                  # 主要指数
    summary = sync.sync(jobs, since="2020-01-01")        # 首次全量
    summary = sync.sync(jobs, full=True)                 # 强制重拉（从 1990 年）

同步是幂等的：按日期合并，重复执行只会补齐缺失的最新数据。
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import config
from . import store
from .client import TdxClient, TdxConnectionError
from .protocol import Bar

log = logging.getLogger(__name__)

#: 主要指数（code, market, name）。指数只有 market=1/0 的区分，不参与股票筛选。
INDEX_CODES: tuple[tuple[str, int, str], ...] = (
    ("000001", 1, "上证指数"),
    ("399001", 0, "深证成指"),
    ("399006", 0, "创业板指"),
    ("000300", 1, "沪深300"),
    ("000905", 1, "中证500"),
    ("000852", 1, "中证1000"),
    ("000688", 1, "科创50"),
)

A_SHARE_PREFIXES = (
    "600", "601", "603", "605", "688", "689",   # 沪
    "000", "001", "002", "003", "300", "301", "302",  # 深
    "43", "83", "87", "92",                     # 北交所（协议层暂不支持）
)

ETF_PREFIXES = ("510", "511", "512", "513", "515", "516", "517", "518", "520", "560", "561", "562", "563", "588", "589", "159", "16")


def is_a_share(code: str) -> bool:
    return code.startswith(A_SHARE_PREFIXES) and not code.startswith(("200", "900"))


def is_etf(code: str) -> bool:
    return code.startswith(ETF_PREFIXES)


@dataclass
class SymbolJob:
    code: str
    name: str = ""
    market: int = 0
    decimal_point: int = 2
    is_index: bool = False


@dataclass
class SymbolResult:
    code: str
    ok: bool
    rows: int = 0
    added: int = 0
    first_date: str = ""
    last_date: str = ""
    error: str = ""
    market: int = 0


@dataclass
class SyncSummary:
    started_at: str = ""
    finished_at: str = ""
    total: int = 0
    ok: int = 0
    failed: int = 0
    added_rows: int = 0
    symbols: list[SymbolResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total": self.total,
            "ok": self.ok,
            "failed": self.failed,
            "added_rows": self.added_rows,
            "errors": self.errors[:20],
        }


class SyncError(RuntimeError):
    pass


# ---------------------------------------------------------------- 标的池


def fetch_universe(
    preset: str = "a",
    client: TdxClient | None = None,
    workers: int = 1,
) -> list[SymbolJob]:
    """从行情服务器拉取证券列表并按 preset 过滤。

    preset: a / etf / index / all / stocks（a 的别名）
    """
    preset = preset.lower()
    # 以 (market, code) 为键：000001 在深市是股票、在沪市是指数，不能互相覆盖
    jobs: dict[tuple[int, str], SymbolJob] = {}

    owns_client = client is None
    client = client or TdxClient()
    try:
        if preset in ("a", "all", "stocks"):
            for market in (0, 1):
                for item in client.security_list(market):
                    if not is_a_share(item.code) or store.is_index(item.code, market):
                        continue
                    jobs[(market, item.code)] = SymbolJob(
                        code=item.code,
                        name=item.name,
                        market=market,
                        decimal_point=item.decimal_point,
                        is_index=False,
                    )
        if preset in ("etf", "all"):
            for market in (0, 1):
                for item in client.security_list(market):
                    if not is_etf(item.code) or store.is_index(item.code, market):
                        continue
                    jobs.setdefault(
                        (market, item.code),
                        SymbolJob(item.code, item.name, market, item.decimal_point),
                    )
        if preset in ("index", "all"):
            for code, market, name in INDEX_CODES:
                jobs.setdefault((market, code), SymbolJob(code, name, market, 2, True))
    finally:
        if owns_client:
            client.close()

    if preset not in ("a", "all", "stocks", "etf", "index"):
        raise SyncError(f"未知 preset: {preset}（可选 a / etf / index / all）")
    return [jobs[key] for key in sorted(jobs, key=lambda item: (item[1], item[0]))]


# ---------------------------------------------------------------- 单标的同步


def _fetch_bars(
    client: TdxClient,
    job: SymbolJob,
    last_date: str | None,
    since: str | None,
    full: bool,
) -> list[Bar]:
    """分页拉取，直到覆盖 last_date 或 since。"""
    collected: list[Bar] = []
    start = 0
    for _ in range(60):  # 60 页 × 800 根 ≈ 190 年，足够
        page = client.bars(
            job.code,
            job.market,
            category=9,
            start=start,
            count=config.TDX_PAGE_SIZE,
            is_index=job.is_index,
        )
        if not page:
            break
        collected.extend(page)

        oldest = page[0].date
        if since and oldest <= since:
            break
        if not full and last_date and oldest <= last_date:
            break
        # 服务端已回到上市初期
        if len(page) < config.TDX_PAGE_SIZE:
            break
        start += len(page)

        if full and not since and oldest < "1995-01-01":
            break
    return collected


def sync_symbol(
    client: TdxClient,
    job: SymbolJob,
    since: str | None = None,
    full: bool = False,
    vipdoc_dir: Path | str | None = None,
) -> SymbolResult:
    path = store.day_path(job.code, vipdoc_dir, market=job.market)
    # 只读文件尾部判断是否已最新，避免为了「跳过」把整个 .day 解析一遍
    last_date = store.last_bar_date(path)

    # 当天已经同步过：不再请求，重复执行秒回（盘后修正可用 --full 强制重拉）
    if not full and last_date and last_date >= date.today().isoformat():
        return SymbolResult(
            job.code,
            True,
            rows=0,
            added=0,
            last_date=last_date,
            market=job.market,
        )

    existing = store.read_day_file(path, job.code)
    last_date = existing[-1].date if existing else None

    # 增量模式下若已是最新交易日，避免无谓请求
    fresh = _fetch_bars(client, job, last_date, since, full)
    if not fresh and not existing:
        return SymbolResult(job.code, False, error="服务器未返回任何日线", market=job.market)

    merged = store.merge_bars(existing, fresh)
    # 只有在没有历史数据（或显式全量）时才按 since 截断，避免增量同步误删旧数据
    if since and (full or not existing):
        merged = store.trim_since(merged, since)
    if not merged:
        return SymbolResult(job.code, False, error="合并后为空", market=job.market)

    added = len(merged) - len(existing)
    if full or added > 0 or not path.is_file():
        try:
            store.write_day_file(path, merged, dp=job.decimal_point)
        except (struct.error, ValueError, OverflowError) as exc:
            return SymbolResult(job.code, False, error=f"数据无法写入 .day（{exc}）", market=job.market)

    return SymbolResult(
        job.code,
        True,
        rows=len(merged),
        added=max(added, 0),
        first_date=merged[0].date,
        last_date=merged[-1].date,
        market=job.market,
    )


# ---------------------------------------------------------------- 批量同步


class _Worker:
    """线程私有连接，失败后自动重连，退出时统一回收 socket。"""

    def __init__(self) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self._clients: list[TdxClient] = []

    def client(self) -> TdxClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = TdxClient(timeout=config.TDX_TIMEOUT, candidates=config.TDX_SERVERS)
            client.connect()
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    def reset_current(self) -> None:
        client = getattr(self._local, "client", None)
        if client is not None:
            client.close()
            self._local.client = None

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            client.close()


def sync(
    jobs: list[SymbolJob],
    since: str | None = None,
    full: bool = False,
    workers: int | None = None,
    vipdoc_dir: Path | str | None = None,
    progress=None,
) -> SyncSummary:
    """同步一批标的。返回汇总结果；失败不会抛异常，记录在 summary.errors。"""
    workers = max(1, min(workers or config.TDX_WORKERS, 16))
    summary = SyncSummary(
        started_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        total=len(jobs),
    )
    pool = _Worker()
    lock = threading.Lock()
    done = 0

    def run(job: SymbolJob) -> SymbolResult:
        nonlocal done
        last_error = ""
        result = SymbolResult(job.code, False, error="未执行", market=job.market)
        for attempt in range(2):
            try:
                client = pool.client()
                result = sync_symbol(client, job, since=since, full=full, vipdoc_dir=vipdoc_dir)
                if not result.ok:
                    last_error = result.error
                break
            except (TdxConnectionError, OSError) as exc:
                last_error = str(exc)
                # 关闭旧连接并换一个节点重试
                pool.reset_current()
                time.sleep(0.3 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                break

        if not result.ok:
            result = SymbolResult(
                job.code,
                False,
                error=last_error or result.error or "未知错误",
                market=job.market,
            )

        with lock:
            done += 1
            if progress:
                progress(done, len(jobs), result)
        return result

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(run, job) for job in jobs]
            for future in concurrent.futures.as_completed(futures):
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    summary.failed += 1
                    summary.errors.append(str(exc))
                    continue
                summary.symbols.append(result)
                if result.ok:
                    summary.ok += 1
                    summary.added_rows += result.added
                else:
                    summary.failed += 1
                    if len(summary.errors) < 50:
                        summary.errors.append(f"{result.code}: {result.error}")
    finally:
        pool.close_all()

    summary.finished_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    _save_symbol_meta(jobs, summary)
    _save_state(summary, vipdoc_dir)
    return summary


def _save_symbol_meta(jobs: list[SymbolJob], summary: SyncSummary) -> None:
    """更新 symbols.csv：名称、市场、小数位、首末日期。"""
    rows = store.load_symbols()
    by_key = {(job.market, job.code): job for job in jobs}
    for result in summary.symbols:
        if not result.ok or result.rows <= 0:
            continue
        job = by_key.get((result.market, result.code))
        if job is None:
            continue
        key = store.symbol_key(result.code, job.market)
        rows[key] = {
            "symbol": key,
            "code": result.code,
            "name": job.name,
            "market": job.market,
            "decimal_point": job.decimal_point,
            "volunit": 100,
            "type": store.security_type(result.code, job.market),
            "first_date": result.first_date,
            "last_date": result.last_date,
            "rows": result.rows,
            "updated_at": summary.finished_at,
        }
    if rows:
        store.save_symbols(rows)


# ---------------------------------------------------------------- 状态文件


def _state_path(vipdoc_dir: Path | str | None = None) -> Path:
    if vipdoc_dir is None:
        return config.SYNC_STATE_FILE
    return Path(vipdoc_dir).parent / "sync_state.json"


def _save_state(summary: SyncSummary, vipdoc_dir: Path | str | None = None) -> None:
    path = _state_path(vipdoc_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous: dict = {}
    if path.is_file():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
    symbols = {item["code"]: item for item in previous.get("symbols", [])}
    for result in summary.symbols:
        if result.ok:
            symbols[result.code] = {
                "code": result.code,
                "rows": result.rows,
                "first_date": result.first_date,
                "last_date": result.last_date,
                "updated_at": summary.finished_at,
            }
    payload = {
        "updated_at": summary.finished_at,
        "last_run": summary.to_dict(),
        "symbols": [symbols[key] for key in sorted(symbols)],
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_state(vipdoc_dir: Path | str | None = None) -> dict:
    path = _state_path(vipdoc_dir)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
