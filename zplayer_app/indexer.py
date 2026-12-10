from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath
from typing import Any, Callable

VIDEO_EXTENSIONS = frozenset({
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".mov",
    ".webm",
    ".wmv",
    ".flv",
    ".mpg",
    ".mpeg",
    ".ts",
    ".m2ts",
})

PREVIEW_RATIOS = (0.12, 0.26, 0.40, 0.54, 0.68, 0.82)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    top_folder TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    vcodec TEXT NOT NULL DEFAULT '',
    acodec TEXT NOT NULL DEFAULT '',
    preview_count INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL
);
"""


def get_zplayer_dir(library_dir: Path) -> Path:
    return library_dir / ".zplayer"


def get_db_path(library_dir: Path) -> Path:
    return get_zplayer_dir(library_dir) / "library.db"


def get_thumbs_dir(library_dir: Path) -> Path:
    return get_zplayer_dir(library_dir) / "thumbs"


def get_previews_dir(library_dir: Path) -> Path:
    return get_zplayer_dir(library_dir) / "previews"


def compute_video_id(rel_path: str) -> str:
    return hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]


def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.executescript(SCHEMA_SQL)
    return conn


def load_videos(library_dir: Path) -> list[dict[str, Any]]:
    db_path = get_db_path(library_dir)
    if not db_path.is_file():
        return []
    conn = _open_db(db_path)
    try:
        rows = conn.execute("SELECT * FROM videos ORDER BY title COLLATE NOCASE ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _cleanup_video_assets(vid: str, thumbs_dir: Path, previews_dir: Path) -> None:
    (thumbs_dir / f"{vid}.jpg").unlink(missing_ok=True)
    (thumbs_dir / f"{vid}.tmp.jpg").unlink(missing_ok=True)
    pdir = previews_dir / vid
    if pdir.is_dir():
        for entry in list(pdir.iterdir()):
            if entry.is_file() or entry.is_symlink():
                entry.unlink(missing_ok=True)
        try:
            pdir.rmdir()
        except OSError:
            pass


def _is_record_up_to_date(
    rec: dict[str, Any],
    size_bytes: int,
    mtime_ns: int,
    thumbs_dir: Path,
    previews_dir: Path,
) -> bool:
    if rec["size_bytes"] != size_bytes or rec["mtime_ns"] != mtime_ns:
        return False
    vid = rec["id"]
    thumb_path = thumbs_dir / f"{vid}.jpg"
    try:
        if thumb_path.stat().st_size <= 0:
            return False
    except OSError:
        return False

    preview_count = int(rec.get("preview_count") or 0)
    if preview_count <= 0:
        return False

    pdir = previews_dir / vid
    for i in range(preview_count):
        pfile = pdir / f"{i}.jpg"
        try:
            if pfile.stat().st_size <= 0:
                return False
        except OSError:
            return False
    return True


def _parse_float(value: Any) -> float:
    try:
        val = float(value)
        return val if val > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _probe_video(video_path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "duration": 0.0,
        "width": 0,
        "height": 0,
        "vcodec": "",
        "acodec": "",
        "v_stream_index": None,
    }
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(video_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return meta

    if res.returncode != 0 or not res.stdout:
        return meta

    try:
        info = json.loads(res.stdout)
    except json.JSONDecodeError:
        return meta

    streams = info.get("streams") or []
    fmt = info.get("format") or {}

    vstream = None
    fallback_vstream = None
    astream = None
    for s in streams:
        ctype = s.get("codec_type")
        if ctype == "video":
            if fallback_vstream is None:
                fallback_vstream = s
            disp = s.get("disposition") or {}
            if not disp.get("attached_pic") and vstream is None:
                vstream = s
        elif ctype == "audio" and astream is None:
            astream = s

    if vstream is None:
        vstream = fallback_vstream

    if vstream is not None:
        meta["width"] = int(vstream.get("width") or 0)
        meta["height"] = int(vstream.get("height") or 0)
        meta["vcodec"] = str(vstream.get("codec_name") or "")
        if "index" in vstream:
            meta["v_stream_index"] = int(vstream["index"])

    if astream is not None:
        meta["acodec"] = str(astream.get("codec_name") or "")

    dur = _parse_float(fmt.get("duration"))
    if dur <= 0.0 and vstream is not None:
        dur = _parse_float(vstream.get("duration"))
    meta["duration"] = dur
    return meta


def _clear_tmp_files(thumb_tmp: Path, preview_tmps: list[Path]) -> None:
    thumb_tmp.unlink(missing_ok=True)
    for p in preview_tmps:
        p.unlink(missing_ok=True)


def _file_nonempty(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _generate_thumbnails_and_previews(
    video_path: Path,
    vid: str,
    duration: float,
    v_stream_index: int | None,
    thumbs_dir: Path,
    previews_dir: Path,
    cancel_event: threading.Event | None,
) -> int:
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    item_pdir = previews_dir / vid
    item_pdir.mkdir(parents=True, exist_ok=True)

    thumb_final = thumbs_dir / f"{vid}.jpg"
    thumb_tmp = thumbs_dir / f"{vid}.tmp.jpg"
    preview_finals = [item_pdir / f"{i}.jpg" for i in range(len(PREVIEW_RATIOS))]
    preview_tmps = [item_pdir / f"{i}.tmp.jpg" for i in range(len(PREVIEW_RATIOS))]

    _clear_tmp_files(thumb_tmp, preview_tmps)
    stream_sel = f"{v_stream_index}" if v_stream_index is not None else "v:0"

    if cancel_event is not None and cancel_event.is_set():
        return 0

    if duration >= 4.0:
        cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        for ratio in PREVIEW_RATIOS:
            cmd.extend(["-ss", f"{duration * ratio:.3f}", "-i", str(video_path)])

        cmd.extend([
            "-map", f"1:{stream_sel}",
            "-frames:v", "1",
            "-vf", "scale=480:270:force_original_aspect_ratio=increase,crop=480:270",
            "-q:v", "3",
            "-f", "image2", "-update", "1",
            str(thumb_tmp),
        ])
        for idx in range(len(PREVIEW_RATIOS)):
            cmd.extend([
                "-map", f"{idx}:{stream_sel}",
                "-frames:v", "1",
                "-vf", "scale=320:180:force_original_aspect_ratio=increase,crop=320:180",
                "-q:v", "5",
                "-f", "image2", "-update", "1",
                str(preview_tmps[idx]),
            ])

        try:
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if (
                res.returncode == 0
                and _file_nonempty(thumb_tmp)
                and all(_file_nonempty(pt) for pt in preview_tmps)
            ):
                os.replace(thumb_tmp, thumb_final)
                for pt, pf in zip(preview_tmps, preview_finals):
                    os.replace(pt, pf)
                return len(PREVIEW_RATIOS)
        except (OSError, subprocess.SubprocessError):
            pass

        _clear_tmp_files(thumb_tmp, preview_tmps)

    if cancel_event is not None and cancel_event.is_set():
        return 0

    # Fallback for very short videos (< 4s) or problematic seek points
    for use_ss in (True, False):
        fb_cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        if use_ss:
            fb_cmd.extend(["-ss", "0"])
        fb_cmd.extend([
            "-i", str(video_path),
            "-map", f"0:{stream_sel}",
            "-frames:v", "1",
            "-vf", "scale=480:270:force_original_aspect_ratio=increase,crop=480:270",
            "-q:v", "3",
            "-f", "image2", "-update", "1",
            str(thumb_tmp),
            "-map", f"0:{stream_sel}",
            "-frames:v", "1",
            "-vf", "scale=320:180:force_original_aspect_ratio=increase,crop=320:180",
            "-q:v", "5",
            "-f", "image2", "-update", "1",
            str(preview_tmps[0]),
        ])
        try:
            res = subprocess.run(
                fb_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=45,
            )
            if res.returncode == 0 and (_file_nonempty(thumb_tmp) or _file_nonempty(preview_tmps[0])):
                if _file_nonempty(thumb_tmp):
                    os.replace(thumb_tmp, thumb_final)
                preview_count = 0
                if _file_nonempty(preview_tmps[0]):
                    os.replace(preview_tmps[0], preview_finals[0])
                    preview_count = 1
                for idx in range(1, len(preview_finals)):
                    preview_finals[idx].unlink(missing_ok=True)
                _clear_tmp_files(thumb_tmp, preview_tmps)
                return preview_count
        except (OSError, subprocess.SubprocessError):
            pass
        _clear_tmp_files(thumb_tmp, preview_tmps)

    return 0


def _process_one_video(
    task: dict[str, Any],
    thumbs_dir: Path,
    previews_dir: Path,
    cancel_event: threading.Event | None,
) -> dict[str, Any] | None:
    if cancel_event is not None and cancel_event.is_set():
        return None

    full_path: Path = task["full_path"]
    meta = _probe_video(full_path)

    if cancel_event is not None and cancel_event.is_set():
        return None

    preview_count = _generate_thumbnails_and_previews(
        video_path=full_path,
        vid=task["id"],
        duration=meta["duration"],
        v_stream_index=meta["v_stream_index"],
        thumbs_dir=thumbs_dir,
        previews_dir=previews_dir,
        cancel_event=cancel_event,
    )

    if cancel_event is not None and cancel_event.is_set():
        return None

    return {
        "id": task["id"],
        "rel_path": task["rel_path"],
        "title": task["title"],
        "rel_dir": task["rel_dir"],
        "top_folder": task["top_folder"],
        "size_bytes": task["size_bytes"],
        "mtime_ns": task["mtime_ns"],
        "duration": meta["duration"],
        "width": meta["width"],
        "height": meta["height"],
        "vcodec": meta["vcodec"],
        "acodec": meta["acodec"],
        "preview_count": preview_count,
        "added_at": task["added_at"],
    }


def _scan_disk(library_dir: Path, cancel_event: threading.Event | None) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    lib_res = library_dir.resolve()

    for root, dirs, files in os.walk(lib_res):
        if cancel_event is not None and cancel_event.is_set():
            break
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        root_path = Path(root)
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fpath = root_path / fname
            if fpath.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            rel_path = fpath.relative_to(lib_res).as_posix()
            posix_parent = PurePosixPath(rel_path).parent.as_posix()
            rel_dir = "" if posix_parent == "." else posix_parent
            top_folder = rel_dir.split("/", 1)[0] if rel_dir else ""
            discovered.append({
                "id": compute_video_id(rel_path),
                "rel_path": rel_path,
                "full_path": fpath,
                "title": fpath.stem,
                "rel_dir": rel_dir,
                "top_folder": top_folder,
                "size_bytes": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
                "mtime_sec": int(st.st_mtime),
            })

    return discovered


def sync_library(
    library_dir: Path,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int, str, dict[str, Any] | None], None] | None = None,
    on_complete: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    thumbs_dir = get_thumbs_dir(library_dir)
    previews_dir = get_previews_dir(library_dir)
    db_path = get_db_path(library_dir)

    thumbs_dir.mkdir(parents=True, exist_ok=True)
    previews_dir.mkdir(parents=True, exist_ok=True)

    conn = _open_db(db_path)
    stats: dict[str, Any] = {
        "total_disk": 0,
        "removed": 0,
        "removed_ids": [],
        "up_to_date": 0,
        "processed": 0,
        "cancelled": False,
    }

    try:
        existing_rows = conn.execute("SELECT * FROM videos").fetchall()
        existing_by_path: dict[str, dict[str, Any]] = {
            row["rel_path"]: dict(row) for row in existing_rows
        }
        is_initial_scan = len(existing_by_path) == 0

        disk_items = _scan_disk(library_dir, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            stats["cancelled"] = True
            if on_complete is not None:
                on_complete(stats)
            return stats

        stats["total_disk"] = len(disk_items)
        disk_paths = {item["rel_path"] for item in disk_items}

        stale = [rec for rpath, rec in existing_by_path.items() if rpath not in disk_paths]
        if stale:
            with conn:
                conn.executemany(
                    "DELETE FROM videos WHERE id = ?",
                    [(rec["id"],) for rec in stale],
                )
            for rec in stale:
                _cleanup_video_assets(rec["id"], thumbs_dir, previews_dir)
                stats["removed_ids"].append(rec["id"])
            stats["removed"] = len(stale)

        now_sec = int(time.time())
        to_process: list[dict[str, Any]] = []
        for item in disk_items:
            rec = existing_by_path.get(item["rel_path"])
            if rec is not None and _is_record_up_to_date(
                rec, item["size_bytes"], item["mtime_ns"], thumbs_dir, previews_dir
            ):
                stats["up_to_date"] += 1
            else:
                if rec is not None and rec.get("added_at"):
                    added_at = int(rec["added_at"])
                elif is_initial_scan:
                    added_at = item["mtime_sec"]
                else:
                    added_at = now_sec
                item["added_at"] = added_at
                to_process.append(item)

        total_todo = len(to_process)
        if total_todo == 0:
            if on_complete is not None:
                on_complete(stats)
            return stats

        workers = min(4, os.cpu_count() or 2)
        done = 0
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            future_map = {
                executor.submit(_process_one_video, item, thumbs_dir, previews_dir, cancel_event): item
                for item in to_process
            }
            for fut in as_completed(future_map):
                if cancel_event is not None and cancel_event.is_set():
                    stats["cancelled"] = True
                    break
                item = future_map[fut]
                record = fut.result()
                done += 1
                if record is not None:
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO videos (
                                id, rel_path, title, rel_dir, top_folder,
                                size_bytes, mtime_ns, duration, width, height,
                                vcodec, acodec, preview_count, added_at
                            ) VALUES (
                                :id, :rel_path, :title, :rel_dir, :top_folder,
                                :size_bytes, :mtime_ns, :duration, :width, :height,
                                :vcodec, :acodec, :preview_count, :added_at
                            )
                            ON CONFLICT(id) DO UPDATE SET
                                rel_path=excluded.rel_path,
                                title=excluded.title,
                                rel_dir=excluded.rel_dir,
                                top_folder=excluded.top_folder,
                                size_bytes=excluded.size_bytes,
                                mtime_ns=excluded.mtime_ns,
                                duration=excluded.duration,
                                width=excluded.width,
                                height=excluded.height,
                                vcodec=excluded.vcodec,
                                acodec=excluded.acodec,
                                preview_count=excluded.preview_count,
                                added_at=excluded.added_at
                            """,
                            record,
                        )
                    stats["processed"] += 1
                if on_progress is not None:
                    on_progress(done, total_todo, item["title"], record)
        finally:
            executor.shutdown(wait=True, cancel_futures=bool(stats["cancelled"]))

        if on_complete is not None:
            on_complete(stats)
        return stats
    finally:
        conn.close()


def rebuild_all(
    library_dir: Path,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int, str, dict[str, Any] | None], None] | None = None,
    on_complete: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    thumbs_dir = get_thumbs_dir(library_dir)
    previews_dir = get_previews_dir(library_dir)
    db_path = get_db_path(library_dir)

    if thumbs_dir.is_dir():
        for entry in list(thumbs_dir.iterdir()):
            if entry.is_file() or entry.is_symlink():
                entry.unlink(missing_ok=True)

    if previews_dir.is_dir():
        for sub in list(previews_dir.iterdir()):
            if sub.is_dir():
                for entry in list(sub.iterdir()):
                    if entry.is_file() or entry.is_symlink():
                        entry.unlink(missing_ok=True)
                try:
                    sub.rmdir()
                except OSError:
                    pass
            elif sub.is_file() or sub.is_symlink():
                sub.unlink(missing_ok=True)

    if db_path.is_file():
        conn = _open_db(db_path)
        try:
            with conn:
                conn.execute("DELETE FROM videos")
        finally:
            conn.close()

    return sync_library(
        library_dir,
        cancel_event=cancel_event,
        on_progress=on_progress,
        on_complete=on_complete,
    )
