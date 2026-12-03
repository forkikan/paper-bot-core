"""通用进程守护：**只补「告诉你」这一步**。

最朴素的 cron 守护是 `pgrep -f X || start X`。它能保证进程活着，但有两个洞：

1. 进程崩了又默默起来，**没有人知道**——那段时间窗口里所有请求都没被处理；
2. 拉起后命令行变了（`python3 x.py` 变成 `/usr/bin/python3 /abs/x.py`），
   `pgrep` 的模式再也匹配不上，于是每次 cron 都再拉一个，形成进程堆积。

所以本脚本做三件事：**匹配要松、拉起要追、告警要限流**。

    pattern  用最宽松但仍可辨识的片段（如 `x.py`），别用完整命令行；
    spawn    拉起后用 `wait_alive()` 复查一次，确认真的起来了；
    cap      当日告警上限（默认 5 条），超了就只写日志，避免崩溃循环刷屏。

用法（crontab，每 5 分钟）：

    */5 * * * * cd /opt/paper-bot-core && python3 -m ops.guard \
        --pattern run_bot.py --cmd "python3 run_bot.py" \
        --log runtime/logs/bot.log --state runtime/state/guard.json >> runtime/logs/guard.log 2>&1

    python3 -m ops.guard --pattern run_bot.py --dry-run     # 只看会不会拉起，不动手

退出码：0 = 存活或已成功拉起（含「超限只记日志」）；1 = 拉起失败。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

__all__ = ["alive", "bump_counter", "guard_once"]

DAILY_CAP = 5


def alive(pattern: str) -> bool:
    """`pgrep -f pattern` 是否命中。pgrep 不存在（如极简容器）时退化为 False。"""
    try:
        return subprocess.run(
            ["pgrep", "-f", pattern],
            capture_output=True,
        ).returncode == 0
    except FileNotFoundError:
        print("警告：系统没有 pgrep，无法检查进程存活", file=sys.stderr, flush=True)
        return False


def bump_counter(state_path: Path, today: str) -> int:
    """当日计数 +1 并返回新值。读写失败不影响主流程（宁可不限流，也不要因此不拉起）。"""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if data.get("date") != today:
        data = {"date": today, "n": 0}
    data["n"] = int(data.get("n") or 0) + 1
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(state_path)          # 原子替换，避免半截 JSON
    except Exception:
        pass
    return data["n"]


def spawn(cmd: str, cwd: Path | None, log_path: Path | None, pattern: str, wait: float = 2.5) -> bool:
    """脱离当前会话拉起子进程，然后复查是否真的活着。"""
    log_path = log_path or Path("runtime/logs/guard-child.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as out:
            subprocess.Popen(
                cmd,
                shell=True,
                cwd=str(cwd) if cwd else None,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,     # 关键：进程组独立，cron 退出不带走它
            )
        time.sleep(wait)
        return alive(pattern)
    except Exception as exc:  # noqa: BLE001
        print(f"拉起异常：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return False


def guard_once(
    *,
    pattern: str,
    cmd: str,
    state_path: Path,
    log_path: Path | None = None,
    cwd: Path | None = None,
    daily_cap: int = DAILY_CAP,
    dry_run: bool = False,
    notify=None,
) -> dict:
    """执行一轮守卫，返回结果字典（便于单测直接断言，不依赖 stdout）。

    `notify` 是可选的 `callable(text) -> dict`；不传就只打印，适合 cron 里接
    `notify.kook.send_text`。
    """
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    if alive(pattern) and not dry_run:
        return {"status": "alive", "ts": ts, "spawned": False, "alerted": False}

    today = time.strftime("%Y%m%d")
    n = 1 if dry_run else bump_counter(state_path, today)
    print(f"{ts} 目标不在，第 {n} 次尝试拉起", flush=True)

    ok = True if dry_run else spawn(cmd, cwd, log_path, pattern)
    print(f"{ts} 拉起{'成功' if ok else '失败'}", flush=True)

    alerted = False
    if n <= daily_cap:
        text = (
            f"**{'⚠️ 进程已自动拉起' if ok else '🚨 进程拉起失败'}**\n"
            f"匹配 {pattern}｜{ts}\n"
            f"今日第 {n} 次。掉线窗口内的任务未处理，需要的话重跑一次。"
        )
        if dry_run:
            print("--- 将要推送 ---", flush=True)
            print(text, flush=True)
            print("--- 结束 ---", flush=True)
        elif notify is not None:
            try:
                notify(text)
                alerted = True
            except Exception as exc:  # noqa: BLE001
                print(f"{ts} 告警推送失败：{type(exc).__name__}: {exc}", flush=True)
    else:
        print(f"{ts} 今日已拉起 {n} 次，超过上限 {daily_cap}，只留日志不再推送", flush=True)

    return {"status": "spawned" if ok else "failed", "ts": ts, "count": n,
            "spawned": ok and not dry_run, "alerted": alerted}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="通用进程守护（存活静默 / 掉线拉起 / 告警限流）")
    ap.add_argument("--pattern", required=True, help="pgrep -f 的匹配片段，越松越好")
    ap.add_argument("--cmd", default=None, help="拉起命令；与 --pattern 同给时必填")
    ap.add_argument("--log", default=None, help="子进程 stdout/stderr 追加到这里")
    ap.add_argument("--state", default="runtime/state/guard.json", help="当日计数状态文件")
    ap.add_argument("--cwd", default=None, help="子进程工作目录")
    ap.add_argument("--cap", type=int, default=DAILY_CAP, help=f"当日告警上限（默认 {DAILY_CAP}）")
    ap.add_argument("--dry-run", action="store_true", help="只检查并打印将要推送的文案")
    ap.add_argument("--notify", action="store_true", help="通过 notify.kook 推送告警")
    args = ap.parse_args(argv)

    if not args.dry_run and not args.cmd:
        ap.error("实际拉起必须给 --cmd（--dry-run 可省略）")

    notify = None
    if args.notify and not args.dry_run:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from notify import kook

        notify = lambda text: kook.send_text(text, dry_run=False)  # noqa: E731

    res = guard_once(
        pattern=args.pattern,
        cmd=args.cmd or "",
        state_path=Path(args.state),
        log_path=Path(args.log) if args.log else None,
        cwd=Path(args.cwd) if args.cwd else None,
        daily_cap=args.cap,
        dry_run=args.dry_run,
        notify=notify,
    )
    return 0 if res["status"] in ("alive", "spawned") else 1


if __name__ == "__main__":
    sys.exit(main())
