from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "library_path": "",
    "sort_by": "title",          # "title" | "added_desc" | "duration_desc" | "size_desc"
    "hover_preview": True,
    "scan_on_startup": False,
    "color_scheme": "system",    # "system" | "dark" | "light"
    "mpv": {
        "fullscreen": False,
        "hwdec": "auto-safe",    # "auto-safe" | "auto" | "vaapi" | "nvdec" | "no"
        "volume": 100,           # 0..130
        "osc": True,
        "ontop": False,
        "alang": "ita,it,jpn,ja,eng,en",
        "slang": "ita,it,eng,en",
        "sub_auto": "fuzzy",     # "fuzzy" | "exact" | "all" | "no"
        "fsr_mode": "off",       # "off" | "balanced" | "sharp" | "soft"
        "extra_args": "",
    },
}

VALID_SORT_BY = {"title", "added_desc", "duration_desc", "size_desc"}
VALID_COLOR_SCHEMES = {"system", "dark", "light"}
VALID_HWDEC = {"auto-safe", "auto", "vaapi", "nvdec", "no"}
VALID_SUB_AUTO = {"fuzzy", "exact", "all", "no"}
VALID_FSR_MODES = {"off", "balanced", "sharp", "soft"}


def _merge_defaults(raw: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("library_path"), str):
        cfg["library_path"] = raw["library_path"]
    if raw.get("sort_by") in VALID_SORT_BY:
        cfg["sort_by"] = raw["sort_by"]
    if isinstance(raw.get("hover_preview"), bool):
        cfg["hover_preview"] = raw["hover_preview"]
    if isinstance(raw.get("scan_on_startup"), bool):
        cfg["scan_on_startup"] = raw["scan_on_startup"]
    if raw.get("color_scheme") in VALID_COLOR_SCHEMES:
        cfg["color_scheme"] = raw["color_scheme"]

    raw_mpv = raw.get("mpv")
    if isinstance(raw_mpv, dict):
        mpv_cfg = cfg["mpv"]
        if isinstance(raw_mpv.get("fullscreen"), bool):
            mpv_cfg["fullscreen"] = raw_mpv["fullscreen"]
        if raw_mpv.get("hwdec") in VALID_HWDEC:
            mpv_cfg["hwdec"] = raw_mpv["hwdec"]
        vol = raw_mpv.get("volume")
        if isinstance(vol, (int, float)) and not isinstance(vol, bool):
            mpv_cfg["volume"] = max(0, min(130, int(vol)))
        if isinstance(raw_mpv.get("osc"), bool):
            mpv_cfg["osc"] = raw_mpv["osc"]
        if isinstance(raw_mpv.get("ontop"), bool):
            mpv_cfg["ontop"] = raw_mpv["ontop"]
        if isinstance(raw_mpv.get("alang"), str):
            mpv_cfg["alang"] = raw_mpv["alang"]
        if isinstance(raw_mpv.get("slang"), str):
            mpv_cfg["slang"] = raw_mpv["slang"]
        if raw_mpv.get("sub_auto") in VALID_SUB_AUTO:
            mpv_cfg["sub_auto"] = raw_mpv["sub_auto"]
        if raw_mpv.get("fsr_mode") in VALID_FSR_MODES:
            mpv_cfg["fsr_mode"] = raw_mpv["fsr_mode"]
        if isinstance(raw_mpv.get("extra_args"), str):
            mpv_cfg["extra_args"] = raw_mpv["extra_args"]

    return cfg


def load_config(app_dir: Path) -> dict[str, Any]:
    cfg_path = app_dir / "config.json"
    if not cfg_path.is_file():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(DEFAULT_CONFIG)
    return _merge_defaults(data)


def save_config(cfg: dict[str, Any], app_dir: Path) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = app_dir / ".config.json.tmp"
    cfg_path = app_dir / "config.json"
    payload = json.dumps(_merge_defaults(cfg), indent=2, ensure_ascii=False) + "\n"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, cfg_path)


def resolve_library_path(cfg: dict[str, Any], app_dir: Path) -> Path | None:
    raw = str(cfg.get("library_path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p
    return (app_dir / p).resolve()


def _removable_mount_root(path: Path) -> Path | None:
    parts = path.parts
    if len(parts) >= 5 and parts[0] == "/" and parts[1] == "run" and parts[2] == "media":
        return Path(*parts[:5])
    if len(parts) >= 4 and parts[0] == "/" and parts[1] == "media":
        return Path(*parts[:4])
    return None


def encode_library_path(chosen_path: Path, app_dir: Path) -> str:
    chosen_res = chosen_path.resolve()
    app_res = app_dir.resolve()

    if chosen_res == app_res or chosen_res.is_relative_to(app_res):
        return os.path.relpath(chosen_res, app_res)

    chosen_mount = _removable_mount_root(chosen_res)
    app_mount = _removable_mount_root(app_res)
    if chosen_mount is not None and chosen_mount == app_mount:
        return os.path.relpath(chosen_res, app_res)

    return str(chosen_res)
