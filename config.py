"""Runtime configuration for paper-bot-core.

纯 Python 3.10+ 标准库。所有敏感项（KOOK token 等）一律从环境变量或仓库根的
``.env`` 读取，本文件不落任何真实凭据；数据库 / 行情缓存 / 日志等运行时文件统一
放在 ``PBC_DATA_DIR``（默认仓库根的 ``runtime/``，已被 .gitignore 排除——注意
不要指到 ``data/``，那是 Python 包）。

三层定制，优先级从低到高：
  1. 本文件的默认值（保持可直接运行、不含任何隐私）；
  2. 环境变量 / ``.env``——路径、超时、开关这类标量；
  3. ``config.local.py``（gitignored）——用 Python 赋值覆盖任意键，适合元组 /
     字典这类环境变量表达不了的项。模板见 ``config.example.py``。

下游模块只在**调用时**读取 ``config.<NAME>``（不在 import 时缓存成模块常量），
这样单测与回测可以用 ``mock.patch.object(config, ...)`` 重定向，互不串扰。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


_load_dotenv(PROJECT_ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


# ------------------------------------------------------------------ 存储路径
DATA_DIR: Path = Path(_env("PBC_DATA_DIR", str(PROJECT_ROOT / "runtime"))).expanduser()
TDX_HOME: Path = Path(_env("PBC_TDX_DIR", str(DATA_DIR / "tdx"))).expanduser()
VIPDOC_DIR: Path = TDX_HOME / "vipdoc"
META_DIR: Path = TDX_HOME / "meta"
SYMBOLS_FILE: Path = META_DIR / "symbols.csv"
SYNC_STATE_FILE: Path = META_DIR / "sync_state.json"

DB_PATH: Path = DATA_DIR / "paper.db"
LOGS_DIR: Path = DATA_DIR / "logs"
# 盘中报价流水（core/ticklog.py）：一条一行 JSONL，只在交易时段写。
TICKS_DIR: Path = DATA_DIR / "ticks"
TICK_LOG: bool = _env("PBC_TICK_LOG", "1") != "0"
TICK_LOG_KEEP_DAYS: int = _env_int("PBC_TICK_KEEP_DAYS", 120)

# ------------------------------------------------------------------ TDX 行情
TDX_SERVERS: list[str] = [
    s.strip() for s in _env("PBC_TDX_SERVERS", "").split(",") if s.strip()
]
TDX_TIMEOUT: float = float(_env("PBC_TDX_TIMEOUT", "4.0"))
TDX_WORKERS: int = _env_int("PBC_TDX_WORKERS", 3)
TDX_PAGE_SIZE: int = 800

# ------------------------------------------------------------------ 通知凭据
# 留空时 notify.kook / notify.webhook 一律走 dry-run / 返回明确错误，绝不崩溃。
KOOK_BOT_TOKEN: str = _env("KOOK_BOT_TOKEN", "")
KOOK_CHANNEL_ID: str = _env("KOOK_CHANNEL_ID", "")
WEBHOOK_URL: str = _env("PBC_WEBHOOK_URL", "")
WEBHOOK_FORMAT: str = _env("PBC_WEBHOOK_FORMAT", "generic")
PAPER_DRY_RUN: bool = _env_bool("PBC_DRY_RUN", True)

# ------------------------------------------------------------------ 账户与风控
INITIAL_CASH: float = 200_000.0
MAX_POSITIONS: int = 5
MAX_SINGLE_WEIGHT: float = 0.30
CASH_FLOOR_RATIO: float = 0.05

# 市场体制 → 总仓位上限（可由上层引擎按自身判定写入 regime_history 覆盖）。
REGIME_CAP: dict[str, float] = {
    "OFFENSE": 0.90,
    "NEUTRAL": 0.60,
    "BOUNCE": 0.40,
    "DEFENSE": 0.25,
}

# ------------------------------------------------------------------ 交易成本
STOCK_FEE_RATE: float = 0.00025
STOCK_FEE_MIN: float = 5.0
STOCK_STAMP_TAX: float = 0.0005  # 仅卖出收取

ETF_FEE_RATE: float = 0.0001
ETF_FEE_MIN: float = 0.0

# ------------------------------------------------------------------ 资产分类
LOF_PREFIXES: tuple[str, ...] = ("16", "501", "502", "505", "506")
ETF_PREFIXES: tuple[str, ...] = ("51", "52", "56", "58", "59", "159", "18")

# 确认 T+0 的 ETF/LOF（黄金 / 原油·大宗 QDII / 跨境 / 债券，公开市场事实）。
T0_CODES: frozenset[str] = frozenset({
    "518880", "159934", "518800", "159937", "518660",  # 黄金
    "501018", "160723", "162411", "162719", "161129",  # 原油 / 大宗
    "513100", "513180", "513050", "513330", "159941",  # 跨境
    "511090", "511260", "511010", "511360", "511380",  # 债券
})
T0_PREFIXES: tuple[str, ...] = ("511", "513", "518")

# 20cm 涨跌幅的 ETF（创业板/科创板基准）。
TWENTY_CM_ETF_CODES: frozenset[str] = frozenset({
    "159915", "159949", "159781", "159782", "159783",
})

LOF_MAX_BUY_PREMIUM: float = 0.03  # LOF 溢价硬闸

# ------------------------------------------------------------------ 运维
# ops/health_check.py 的后台进程存活检查：(pgrep -f 模式, 展示名)；空列表 = 该项不检查。
PROCESS_PATTERNS: list[tuple[str, str]] = []
# 磁盘水位检查路径；默认只查数据目录所在盘。
DISK_PATHS: list[str] = [str(DATA_DIR)]

# ------------------------------------------------------------------ 变更冻结窗口
# 交易日这段时间内不改任何影响撮合 / 账本 / 回放的代码与配置（见 AGENTS.md）。
# core.trading_calendar.in_change_freeze() 读取，CLI：python3 -m core.trading_calendar --freeze
FREEZE_WINDOW: tuple[str, str] = ("0915", "1505")


def ensure_dirs() -> None:
    for path in (DATA_DIR, TDX_HOME, VIPDOC_DIR, META_DIR, LOGS_DIR, TICKS_DIR):
        path.mkdir(parents=True, exist_ok=True)
    for market in ("sh", "sz", "bj"):
        (VIPDOC_DIR / market / "lday").mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------ 本地覆盖
# 放在文件末尾：此时所有默认值与函数都已定义，覆盖只影响取值，不影响定义。
# 覆盖文件本身被 .gitignore 排除，所以这里不做任何异常兜底以外的防护——
# 但**语法错误一律抛出**：静默跳过会让人以为改生效了，实际没有。


def _apply_local_override() -> None:
    """加载同目录的 ``config.local.py``（若存在），用其中的大写键覆盖本模块全局。

    `exec` 进一个独立命名空间再挑选变量，而不是直接 ``exec(..., globals())``：
    后者会让覆盖文件里的任何临时变量（循环变量、import 的模块）都变成配置项。
    """
    path = PROJECT_ROOT / "config.local.py"
    if not path.is_file():
        return
    ns: dict = {"__file__": str(path), "__name__": "config.local"}
    code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
    exec(code, ns)  # noqa: S102 - 本地开发者自己的覆盖文件，与 import 等价
    for key, value in ns.items():
        if not key.isupper():
            continue          # 只接受全大写常量，函数/类/临时变量不参与覆盖
        globals()[key] = value


_apply_local_override()
