"""Local override template for paper-bot-core.

用法：复制本文件为同目录下的 ``config.local.py``（已被 .gitignore 排除），
取消对应行注释并按需修改。``config.py`` 导入末尾会自动加载 ``config.local.py``，
且只接受全大写常量名覆盖默认值；本文件不含任何加载逻辑，可直接安全复制。

完整默认项与说明见 ``config.py``。
"""

from pathlib import Path

# ------------------------------------------------------------------ 存储路径
# DATA_DIR = Path("/path/to/paper-bot-data")

# ------------------------------------------------------------------ TDX 行情
# TDX_SERVERS = ["host1:7709", "host2:7709"]
# TDX_TIMEOUT = 4.0
# TDX_WORKERS = 3

# ------------------------------------------------------------------ 通知凭据
# 建议优先通过环境变量或 .env 注入，不落盘到代码文件。
# KOOK_BOT_TOKEN = ""
# KOOK_CHANNEL_ID = ""
# WEBHOOK_URL = ""
# WEBHOOK_FORMAT = "generic"  # generic | feishu | dingtalk | slack
# PAPER_DRY_RUN = True

# ------------------------------------------------------------------ 账户与风控
# INITIAL_CASH = 200_000.0
# MAX_POSITIONS = 5
# MAX_SINGLE_WEIGHT = 0.30
# CASH_FLOOR_RATIO = 0.05
# REGIME_CAP = {
#     "OFFENSE": 0.90,
#     "NEUTRAL": 0.60,
#     "BOUNCE": 0.40,
#     "DEFENSE": 0.25,
# }

# ------------------------------------------------------------------ 运维与冻结窗
# ops/health_check.py 的后台进程检查：(pgrep -f 模式, 展示名)
# PROCESS_PATTERNS = [("my_runner.py", "runner")]
# DISK_PATHS = ["/path/to/paper-bot-data"]
# FREEZE_WINDOW = ("0915", "1505")
