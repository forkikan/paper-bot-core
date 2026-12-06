"""运维与门禁工具。

每个脚本都能**单独运行**（`python3 -m ops.xxx`），也都能被 CI / cron 直接调用。
共同的约定：

* 退出码有意义：0 = 通过，非 0 = 需要人处理（不是「程序出错」那么简单）；
* 默认只读、默认离线，要联网或要写文件必须显式传参；
* 输出既能给人看，也能给机器看（`--json`）。

| 脚本 | 作用 | 何时跑 |
| --- | --- | --- |
| `health_check.py` | 存储 / 账本 / 对账 / 日历 / 进程巡检 | 每日开盘前 |
| `reconcile.py` | 流水回放 vs 汇总，双账对账 | 收盘后、任何手工改库后 |
| `guard.py` | 常驻进程守护 + 告警限流 | cron 每 5 分钟 |
| `watchdog.py` | 进度看门狗（防静默卡死）+ 外部死人开关心跳 | cron 定期巡检 |
| `backup_db.py` | SQLite WAL 在线热备 + `PRAGMA quick_check` 校验 | 每日收盘后 |
| `rotate_logs.py` | copytruncate 日志轮转压缩 + 过期清理 | 每日定时 |
| `check_doc_sync.py` | README 模块清单 ↔ 磁盘文件 | 提交前、CI |
| `privacy_scan.py` | 本机路径 / 内网标识 / 疑似凭据扫描 | 提交前、CI |
"""
