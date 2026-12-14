"""采集进程超时或被上层中止时，连同它启动的子进程一并回收。"""
from __future__ import annotations

import os
import signal
import subprocess
from contextlib import suppress
from typing import Any


# 抖音全量计划包含账号间隔、批次冷却和尾部重试等待。
DOUYIN_TIMEOUT = 90 * 60
STEP_TIMEOUT = 15 * 60
PIPELINE_TIMEOUT = DOUYIN_TIMEOUT + 2 * STEP_TIMEOUT + 5 * 60


def install_termination_handler() -> None:
    def terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)


def run_collection(
    command: list[str], *, timeout: float, grace: float = 3, **options: Any,
) -> subprocess.CompletedProcess[str]:
    options.setdefault("stdout", subprocess.PIPE)
    options.setdefault("stderr", subprocess.PIPE)
    with subprocess.Popen(command, text=True, start_new_session=True, **options) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            # 给嵌套的 Python 采集器留时间执行自己的清理和解锁。
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=grace)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
