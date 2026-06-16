import json
from pathlib import Path
from typing import Any


_DEFAULTS: dict = {
    "ffmpeg_path": "ffmpeg",
    "ffprobe_path": "ffprobe",
    "default_import_dir": "",
    "default_output_dir": "",
    "imported_files": [],
    "watermark": {
        "text": "@username",
        "font_size": 32,
        "font_name": "Arial",
        "color": "#FFFFFF",
        "opacity": 45,
        "image_path": "",
        "image_size": 50,
        "image_opacity": 50,
        "video_path": "",
        "video_size": 240,
        "video_opacity": 70,
        "motion_mode": "classic",
        "speed_x": 0.30,
        "speed_y": 0.25,
    },
    "text_title": {
        "text": "",
        "font_size": 48,
        "font_name": "Arial",
        "color": "#FFFFFF",
        "border_color": "#000000",
        "border_width": 2,
        "position": "top_center",
        "custom_x": "(w-text_w)/2",
        "custom_y": "80",
        "start_time": "0",
        "end_time": "",
    },
    "export": {
        "output_dir": "",
        "suffix": "_output",
        "codec": "libx264",
        "crf": 23,
        "preset": "fast",
        "keep_audio": True,
    },
    "cut": {
        "seconds_per_segment": 30,
        "keep_last_segment": True,
        "output_dir": "",
        "txt_path": "",
        "mode": "fast",
    },
    "bgm": {
        "music_path": "",
        "volume_pct": 35,
        "speed": 1.0,
        "keep_original_audio": True,
        "suffix": "_bgm",
    },
    "audio": {
        "default_mode": "keep",
        "last_audio_path": "",
        "default_volume_pct": 100,
        "default_speed": 1.0,
        "default_video_speed": 1.0,
        "bgm_last_audio_path": "",
        "bgm_default_volume_pct": 35,
        "bgm_default_speed": 1.0,
        "suffix": "_audio",
    },
    "bg_mask": {
        "image_path": "",
        "rotation": 0,
        "position_pct": 70,
        "feather_pct": 0,
        "output_dir": "",
        "suffix": "_bg_mask",
        "crf": 23,
        "preset": "fast",
    },
    "edit_video": {
        "imported_files": [],
        "active_tab": 0,
        "group_size": 4,
        "concat_suffix": "_edit_join",
        "concat_crf": 23,
        "concat_preset": "fast",
        "concat_export_txt": True,
        "scene_suffix": "_scene_shuffle",
        "scene_crf": 23,
        "scene_preset": "fast",
        "scene_export_txt": True,
        "scene_source": "",
        "scene_voice_map": {},
        "scene_keep_original_audio_with_voice": False,
        "scene_muted": False,
        "scene_detect_threshold": 35,
        "scene_min_ms": 500,
        "scene_bg_enabled": False,
        "scene_bg_path": "",
        "scene_bg_above": True,
        "scene_bg_mask_mode": "none",
        "scene_bg_rotation": 0,
        "scene_bg_position_pct": 70,
        "scene_bg_feather_pct": 0,
        "scene_bg_x_pct": 25,
        "scene_bg_y_pct": 25,
        "scene_bg_w_pct": 50,
        "scene_bg_h_pct": 50,
        "scene_bg_start": 0.0,
        "scene_bg_end": 0.0,
        "recut_suffix": "_recut_split",
        "recut_crf": 23,
        "recut_preset": "fast",
        "recut_video_path": "",
        "recut_txt_path": "",
    },
    "window": {
        "width": 1200,
        "height": 780,
        "page_index": 0,
    },
}


class SettingsManager:
    """Singleton settings manager backed by settings.json."""

    _instance: "SettingsManager | None" = None

    def __new__(cls) -> "SettingsManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._ready = False
        return cls._instance

    def __init__(self) -> None:
        if self._ready:
            return
        self._ready = True
        self._config_dir = Path("config")
        self._config_file = self._config_dir / "settings.json"
        self._data: dict = {}
        self.load()

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    def load(self) -> None:
        self._config_dir.mkdir(exist_ok=True)
        if self._config_file.exists():
            try:
                with open(self._config_file, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                self._data = _deep_merge(_DEFAULTS.copy(), loaded)
            except Exception:
                self._data = _deep_merge({}, _DEFAULTS)
        else:
            self._data = _deep_merge({}, _DEFAULTS)
            self.save()

    def save(self) -> None:
        self._config_dir.mkdir(exist_ok=True)
        with open(self._config_file, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2)

    def get(self, key: str, default: Any = None) -> Any:
        """Dot-notation getter: settings.get('watermark.opacity')."""
        val: Any = self._data
        for part in key.split("."):
            if isinstance(val, dict):
                val = val.get(part, default)
            else:
                return default
        return val

    def set(self, key: str, value: Any) -> None:
        """Dot-notation setter. Saves immediately."""
        parts = key.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
        self.save()

    def set_many(self, values: dict[str, Any]) -> None:
        """Apply multiple dot-notation values and save once."""
        for key, value in values.items():
            parts = key.split(".")
            node = self._data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
        self.save()


# ------------------------------------------------------------------ #
# Helpers                                                             #
# ------------------------------------------------------------------ #

def _deep_merge(base: dict, override: dict) -> dict:
    for key, val in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(val, dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val
    return base
