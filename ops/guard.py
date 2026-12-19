"""通用进程守护：**只补「告诉你」这一步**。

最朴素的 cron 守护是 `pgrep -f X || start X`。它能保证进程活着，但有两个洞：

1. 进程崩了又默默起来，**没有人知道**——那段时间窗口里所有请求都没被处理；
2. 拉起后命令行变了（`python3 x.py` 变成 `/usr/bin/python3 /abs/x.py`），
   `pgrep` 的模式再也匹配不上，于是每次 cron 都再拉一个，形成进程堆积。

所以本脚本做三件事：**匹配要松、拉起要追、告警要限流**。

    pattern  用最宽松但仍可辨识的片段（如 `x.py`），别用完整命令行；
    spawn    拉起后用 `wait_alive()` 复查一次，确认真的起来了；
    cap      当日告警上限（默认 5 条），超了就只写日志，避免崩溃循环刷屏。

另有 `FileLockGuard`：给「同一轮任务不许双跑」的场景用的非阻塞文件锁。它除了互斥，
还把被跳过的那一轮写成一行结构化 JSONL（含持锁者已跑多久、是否 >= 60s），
这样「cron 拉起太密 / 某轮跑飞」才有据可查，而不是只剩一句 stdout。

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
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from core.atomic_io import atomic_write_json

try:
    import fcntl
except ImportError:  # pragma: no cover —— 非 POSIX 平台降级（见 FileLockGuard）
    fcntl = None  # type: ignore[assignment]

__all__ = ["alive", "bump_counter", "check_resources", "guard_once", "FileLockGuard", "LOCK_LONG_SECS"]

DAILY_CAP = 5
LOCK_LONG_SECS = 60.0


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


def _read_mem_available_mb(meminfo_path: Path | str = "/proc/meminfo") -> float | None:
    """读取 Linux ``/proc/meminfo`` 的 ``MemAvailable``（MB）；非 Linux 或缺失返回 ``None``。"""
    try:
        for line in Path(meminfo_path).read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        return None
    except ValueError:
        return None
    return None


def check_resources(
    path: Path | str = ".",
    *,
    min_disk_mb: float = 256.0,
    min_mem_mb: float = 128.0,
    meminfo_path: Path | str = "/proc/meminfo",
) -> dict:
    """边缘设备运行前轻量资源准入检查（纯标准库，零外部依赖）。

    面向 1GB ARM / 小容量 eMMC 节点：在执行回补、全量快照或批量落库前先核查磁盘剩余与
    Linux ``MemAvailable``；非 Linux 环境 ``mem_avail_mb`` 为 ``None``（不误报拒绝）。
    """
    target = Path(path)
    probe = target if target.exists() else target.parent
    disk_free_mb = round(shutil.disk_usage(probe).free / (1024.0 * 1024.0), 1)
    mem_avail_mb = _read_mem_available_mb(meminfo_path)
    reasons: list[str] = []
    if disk_free_mb < min_disk_mb:
        reasons.append(f"disk_low({disk_free_mb}MB<{min_disk_mb}MB)")
    if mem_avail_mb is not None and mem_avail_mb < min_mem_mb:
        reasons.append(f"mem_low({mem_avail_mb}MB<{min_mem_mb}MB)")
    return {
        "ok": not reasons,
        "disk_free_mb": disk_free_mb,
        "mem_avail_mb": mem_avail_mb,
        "min_disk_mb": float(min_disk_mb),
        "min_mem_mb": float(min_mem_mb),
        "reasons": reasons,
    }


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
        atomic_write_json(state_path, data)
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


class FileLockGuard:
    """非阻塞跨进程文件锁 + 结构化冲突归因（纯标准库，POSIX `flock`）。

    定时任务最常见的双跑场景是「上一轮还没跑完，cron 又拉起一轮」。裸 `flock` 能挡住
    双跑，但挡完之后**没人知道**：被跳过的那一轮只打一行 stdout，事后无法回答「跳过
    了多少次、是不是某轮跑飞了」。两个具体坑：

    * 锁文件用 `open(path, "w")` 打开会在**抢锁之前**就截断——持锁者写进去的自述被
      后来者抹掉，归因就永远拿不到持锁时长；
    * 抢锁失败直接 `return`，跳过次数只能靠数日志行，且没有「这次是不是异常长」的判断。

    所以本类做三件事：

    1. `os.open(O_RDWR|O_CREAT)` 打开（**不截断**），`flock(LOCK_EX|LOCK_NB)` 非阻塞抢锁；
    2. 抢到就把 `{pid, start, tag}` 写进锁文件（持锁期间写，天然互斥），释放时清空；
    3. 抢不到就追加一行 JSONL 到 `lock_skip.jsonl`（append-only，**不碰持锁者正在写的
       状态文件**）：`{ts, date, hhmm, pid, tag, held_s, long, reason}`，其中
       `long = held_s >= long_secs`（默认 60s）标记「不是瞬时抖动，是某轮跑飞」。

    语义边界：
    * 锁只表达「互斥」，不表达「该不该跑」——调用方自己决定抢不到时是退出还是降级；
    * 无 `fcntl` 的平台（Windows）降级为不互斥并置 `degraded=True`，绝不因为缺
      flock 让主任务起不来；
    * 锁文件打不开（运行目录不可用）时判为**抢锁失败**并记 `reason=open_error`：
      目录都坏了还硬跑，大概率产出坏数据。
    """

    def __init__(
        self,
        path: Path | str,
        *,
        tag: str = "",
        skip_log_path: Path | str | None = None,
        long_secs: float = LOCK_LONG_SECS,
        clock=time.time,
    ) -> None:
        self.path = Path(path)
        self.tag = str(tag)
        self.skip_log_path = (
            Path(skip_log_path) if skip_log_path is not None
            else self.path.with_name("lock_skip.jsonl")
        )
        self.long_secs = float(long_secs)
        self._clock = clock
        self._fd: int | None = None
        self.acquired = False
        self.degraded = False
        self.last_skip: dict | None = None

    # -- 持锁者自述 ----------------------------------------------------
    def holder(self) -> dict:
        """读持锁者写下的 `{pid, start, tag}`；内容为空/损坏/不是对象返回 `{}`。"""
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return {}
        if not raw:
            return {}
        try:
            info = json.loads(raw)
        except ValueError:
            return {}
        return info if isinstance(info, dict) else {}

    def holder_age(self) -> float | None:
        """持锁者已跑了多久（秒）。优先用自述里的 `start`，退回文件 mtime，都拿不到给 None。"""
        info = self.holder()
        start = info.get("start")
        if isinstance(start, (int, float)) and start > 0:
            return max(0.0, float(self._clock()) - float(start))
        try:
            return max(0.0, float(self._clock()) - self.path.stat().st_mtime)
        except OSError:
            return None

    # -- 抢锁 / 释放 ---------------------------------------------------
    def acquire(self) -> bool:
        """非阻塞抢锁。返回 True = 本进程持锁（或平台无 flock 降级放行）。"""
        if self.acquired:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is None:                                   # pragma: no cover
            self.degraded = True
            self.acquired = True
            print(f"警告：平台无 fcntl，{self.path} 不做互斥（降级放行）", file=sys.stderr, flush=True)
            return True
        try:
            fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            self._note_skip(None, reason=f"open_error:{type(exc).__name__}")
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # 抢不到：文件是用 O_CREAT 且**未截断**打开的，持锁者自述还在，能算出已跑多久
            age = self.holder_age()
            os.close(fd)
            self._note_skip(age, reason="lock_busy")
            return False
        self._fd = fd
        self.acquired = True
        self._write_self()
        return True

    def _write_self(self) -> None:
        """把本轮自述写进锁文件（`ftruncate` + 重写，绝不截断后再抢锁）。失败不影响持锁。"""
        if self._fd is None:
            return
        blob = json.dumps(
            {"pid": os.getpid(), "start": self._clock(), "tag": self.tag},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, blob)
        except OSError:
            pass      # 自述只是给后来者归因用，写不进去不该让本轮失败

    def release(self) -> None:
        """释放锁并清空自述。幂等，可重复调用。"""
        if self._fd is None:
            self.acquired = False
            return
        try:
            if fcntl is not None:
                try:
                    os.ftruncate(self._fd, 0)
                except OSError:
                    pass
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            self.acquired = False

    # -- 冲突归因 ------------------------------------------------------
    def _note_skip(self, held_s: float | None, *, reason: str) -> dict:
        """记一条锁冲突跳过：stdout 一行结构化 + JSONL 追加一行。绝不抛。"""
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "date": time.strftime("%Y%m%d"),
            "hhmm": time.strftime("%H%M"),
            "pid": os.getpid(),
            "tag": self.tag,
            "held_s": None if held_s is None else round(float(held_s), 1),
            "long": bool(held_s is not None and float(held_s) >= self.long_secs),
            "reason": reason,
        }
        self.last_skip = rec
        try:
            self.skip_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.skip_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"[lock] 跳过记录写失败：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        print(
            f"another process holds {self.path}, exit tag={self.tag} "
            f"held={rec['held_s']}s long={int(rec['long'])} reason={reason}",
            flush=True,
        )
        return rec

    # -- 上下文管理 ----------------------------------------------------
    def __enter__(self) -> "FileLockGuard":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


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
