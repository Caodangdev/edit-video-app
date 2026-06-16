from __future__ import annotations

import shutil
import tempfile
from pathlib import Path


APP_TEMP_PREFIXES = (
    "video_tool_waveforms",
    "video_tool_preview_proxies",
    "video_tool_preview_frames",
)


def app_temp_dirs() -> list[Path]:
    base = Path(tempfile.gettempdir())
    return [base / name for name in APP_TEMP_PREFIXES]


def cleanup_app_cache(workspace: str | Path | None = None) -> tuple[int, list[str]]:
    removed: list[str] = []

    for path in app_temp_dirs():
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path))

    tmp_dir = Path(tempfile.gettempdir())
    for txt_path in tmp_dir.glob("video_tool_concat_*.txt"):
        try:
            txt_path.unlink(missing_ok=True)
            removed.append(str(txt_path))
        except OSError:
            pass

    if workspace:
        pycache = Path(workspace) / "__pycache__"
        if pycache.exists():
            shutil.rmtree(pycache, ignore_errors=True)
            removed.append(str(pycache))

    return len(removed), removed
