from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import List

from PySide6.QtCore import QThread, Signal


@dataclass
class FFmpegTask:
    """One FFmpeg job."""

    cmd: List[str]
    input_path: str = ""
    output_path: str = ""
    duration: float = 0.0
    label: str = ""


class FFmpegWorker(QThread):
    """
    Run a list of FFmpegTask objects sequentially in a background thread.
    """

    overall_progress = Signal(int)
    file_progress = Signal(int)
    log_line = Signal(str)
    task_started = Signal(str)
    task_finished = Signal(str, bool)
    all_finished = Signal()

    _TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")

    def __init__(self, tasks: List[FFmpegTask], ffmpeg_path: str = "ffmpeg") -> None:
        super().__init__()
        self.tasks = tasks
        self.ffmpeg_path = ffmpeg_path
        self._stop = False
        self._proc: subprocess.Popen | None = None

    def run(self) -> None:
        total = len(self.tasks)
        for index, task in enumerate(self.tasks):
            if self._stop:
                self.log_line.emit("⚠  Dừng theo yêu cầu người dùng.")
                break

            label = task.label or os.path.basename(task.input_path) or f"Task {index + 1}"
            self.task_started.emit(label)
            self.log_line.emit(f"\n▶  {label}")
            self.log_line.emit("   " + " ".join(task.cmd))

            success = self._exec(task)

            self.task_finished.emit(label, success)
            self.overall_progress.emit(int((index + 1) / total * 100))

            status = "✅ Xong" if success else "❌ Lỗi"
            self.log_line.emit(f"{status}: {label}")

        self.all_finished.emit()

    def request_stop(self) -> None:
        self._stop = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def _exec(self, task: FFmpegTask) -> bool:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                task.cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )

            for line in self._proc.stdout:  # type: ignore[union-attr]
                line = line.rstrip()
                if line:
                    self.log_line.emit(line)
                if task.duration > 0:
                    self._emit_file_progress(line, task.duration)
                if self._stop:
                    self._proc.terminate()
                    return False

            self._proc.wait()
            rc = self._proc.returncode
            self._proc = None
            self.file_progress.emit(100)
            return rc == 0
        except FileNotFoundError:
            self.log_line.emit("❌ Không tìm thấy ffmpeg. Kiểm tra lại phần Cài đặt.")
            return False
        except Exception as exc:
            self.log_line.emit(f"❌ Ngoại lệ: {exc}")
            return False

    def _emit_file_progress(self, line: str, duration: float) -> None:
        match = self._TIME_RE.search(line)
        if not match:
            return
        hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
        elapsed = hours * 3600 + minutes * 60 + seconds
        pct = min(int(elapsed / duration * 100), 99)
        self.file_progress.emit(pct)
