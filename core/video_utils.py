from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import List, Tuple

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MEDIA_EXTS = VIDEO_EXTS | IMAGE_EXTS

DEFAULT_WATERMARK_MODE = "classic"
WATERMARK_MOTION_MODES = [
    ("classic", "Ngẫu nhiên hiện tại"),
    ("lissajous", "Đường cong Lissajous"),
    ("brown", "Bụi Brown"),
    ("pulse_rotate", "Hô hấp + xoay"),
    ("morph", "Biến hình khi di chuyển"),
    ("ghost", "Ghost kéo vệt mờ"),
]


def probe(file_path: str, ffprobe_path: str = "ffprobe") -> dict:
    """Return dict with keys: duration, size, width, height, codec, fps, has_audio."""

    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        result = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                file_path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=flags,
        )
        if result.returncode != 0:
            return {}
        raw = json.loads(result.stdout)
    except Exception:
        return {}

    info: dict = {}
    fmt = raw.get("format", {})
    info["duration"] = float(fmt.get("duration", 0) or 0)
    info["size"] = int(fmt.get("size", 0) or 0)
    info["has_audio"] = False

    for stream in raw.get("streams", []):
        codec_type = stream.get("codec_type", "")
        if codec_type == "video" and "width" not in info:
            info["width"] = stream.get("width", 0)
            info["height"] = stream.get("height", 0)
            info["codec"] = stream.get("codec_name", "")
            fps_str = stream.get("r_frame_rate", "0/1")
            try:
                num, den = fps_str.split("/")
                info["fps"] = round(int(num) / int(den), 2) if int(den) else 0
            except Exception:
                info["fps"] = 0
        elif codec_type == "audio":
            info["has_audio"] = True

    return info


def check_binary(path: str) -> Tuple[bool, str]:
    """Check whether a binary (ffmpeg/ffprobe) is accessible."""

    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        result = subprocess.run(
            [path, "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=flags,
        )
        if result.returncode == 0:
            return True, result.stdout.split("\n")[0].strip()
        return False, "Lệnh chạy được nhưng trả về mã lỗi."
    except FileNotFoundError:
        return False, f"Không tìm thấy: {path}"
    except Exception as exc:
        return False, str(exc)


def file_type(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in VIDEO_EXTS:
        return "Video"
    if ext in IMAGE_EXTS:
        return "Ảnh"
    return "Không rõ"


def collect_media(directory: str) -> List[str]:
    """Recursively collect all supported media files from directory."""

    files: List[str] = []
    for root, _, names in os.walk(directory):
        for name in names:
            if Path(name).suffix.lower() in MEDIA_EXTS:
                files.append(os.path.join(root, name))
    return sorted(files)


def format_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f} TB"


def unique_output_path(output_dir: str, stem: str, suffix: str, ext: str) -> str:
    """Return a path that does not overwrite existing files."""

    base = os.path.join(output_dir, f"{stem}{suffix}{ext}")
    if not os.path.exists(base):
        return base

    index = 2
    while True:
        candidate = os.path.join(output_dir, f"{stem}{suffix}_{index}{ext}")
        if not os.path.exists(candidate):
            return candidate
        index += 1


def motion_phases(filename: str) -> dict:
    """Derive deterministic-but-varied motion params from filename hash."""

    hashed = int(hashlib.md5(os.path.basename(filename).encode()).hexdigest()[:8], 16)
    return {
        "px": round((hashed % 628) / 100.0, 2),
        "py": round(((hashed >> 8) % 628) / 100.0, 2),
        "sx": round(0.25 + (hashed % 11) * 0.01, 2),
        "sy": round(0.20 + ((hashed >> 4) % 11) * 0.01, 2),
    }


def normalize_watermark_mode(mode: str | None) -> str:
    valid = {key for key, _label in WATERMARK_MOTION_MODES}
    if mode in valid:
        return str(mode)
    return DEFAULT_WATERMARK_MODE


def escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def spaced_text_variant(text: str) -> str:
    lines = []
    for line in text.splitlines() or [text]:
        lines.append(" ".join(list(line)) if line else " ")
    return "\n".join(lines)


def watermark_text_filter(
    text: str,
    font_name: str,
    font_size: int,
    color_hex: str,
    opacity_pct: int,
    speed_x: float,
    speed_y: float,
    phase_x: float,
    phase_y: float,
) -> str:
    alpha = round(opacity_pct / 100.0, 2)
    x_expr = f"(W-text_w)/2*(1+sin(t*{speed_x}+{phase_x}))"
    y_expr = f"(H-text_h)/2*(1+cos(t*{speed_y}+{phase_y}))"
    safe_text = text.replace("'", "\\'").replace(":", "\\:")
    color = color_hex.lstrip("#")
    return (
        f"drawtext=font='{font_name}':text='{safe_text}':"
        f"fontsize={font_size}:fontcolor=0x{color}@{alpha}:"
        f"x='{x_expr}':y='{y_expr}'"
    )


def watermark_image_filter(
    wm_size: int,
    opacity_pct: int,
    speed_x: float,
    speed_y: float,
    phase_x: float,
    phase_y: float,
) -> str:
    alpha = round(opacity_pct / 100.0, 2)
    x_expr = f"(W-w)/2*(1+sin(t*{speed_x}+{phase_x}))"
    y_expr = f"(H-h)/2*(1+cos(t*{speed_y}+{phase_y}))"
    return (
        f"[1:v]scale={wm_size}:{wm_size},format=rgba,"
        f"colorchannelmixer=aa={alpha}[wm];"
        f"[0:v][wm]overlay=x='{x_expr}':y='{y_expr}'"
    )


_TIME_PAT = re.compile(r"(\d{2}:\d{2}:\d{2}(?:\.\d+)?)")


def parse_cut_txt(txt_path: str) -> Tuple[List[dict], List[str]]:
    """
    Parse a cut-list TXT file.

    Supported formats:
    - `00:00:00 - 00:00:10`
    - `start=00:00:00,end=00:00:10,name=intro`
    """

    segments: List[dict] = []
    errors: List[str] = []

    try:
        with open(txt_path, "r", encoding="utf-8") as file:
            lines = file.readlines()
    except Exception as exc:
        return [], [f"Không đọc được file: {exc}"]

    for line_no, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        if "start=" in line:
            parts = {}
            for chunk in line.split(","):
                if "=" in chunk:
                    key, value = chunk.split("=", 1)
                    parts[key.strip()] = value.strip()
            start = parts.get("start")
            end = parts.get("end")
            name = parts.get("name")
            if not start or not end:
                errors.append(f"Dòng {line_no}: thiếu start hoặc end.")
                continue
            if not _TIME_PAT.match(start) or not _TIME_PAT.match(end):
                errors.append(f"Dòng {line_no}: sai định dạng thời gian.")
                continue
            segments.append({"start": start, "end": end, "name": name})
        elif " - " in line:
            times = _TIME_PAT.findall(line)
            if len(times) < 2:
                errors.append(f"Dòng {line_no}: không đủ mốc thời gian.")
                continue
            segments.append({"start": times[0], "end": times[1], "name": None})
        else:
            errors.append(f"Dòng {line_no}: định dạng không hỗ trợ.")

    return segments, errors


def calc_segments(duration: float, seg_secs: int, keep_last: bool) -> List[Tuple[float, float]]:
    """Return list of `(start, end)` second pairs."""

    segments: List[Tuple[float, float]] = []
    start = 0.0
    while start < duration:
        end = min(start + seg_secs, duration)
        length = end - start
        if not keep_last and length < seg_secs * 0.5 and segments:
            break
        segments.append((start, end))
        start = end
    return segments
