from __future__ import annotations

import math
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango

from zplayer_app import indexer, player
from zplayer_app.config import (
    encode_library_path,
    load_config,
    resolve_library_path,
    save_config,
)

SORT_OPTIONS: list[tuple[str, str]] = [
    ("title", "Nome (A–Z)"),
    ("added_desc", "Aggiunti di recente"),
    ("duration_desc", "Durata"),
    ("size_desc", "Dimensione"),
]

COLOR_SCHEME_OPTIONS: list[tuple[str, str]] = [
    ("system", "Sistema (GTK)"),
    ("dark", "Scuro"),
    ("light", "Chiaro"),
]

HWDEC_OPTIONS: list[tuple[str, str]] = [
    ("auto-safe", "Auto (sicura)"),
    ("auto", "Auto"),
    ("vaapi", "VAAPI"),
    ("nvdec", "NVDEC"),
    ("no", "Disattivata"),
]

SUB_AUTO_OPTIONS: list[tuple[str, str]] = [
    ("fuzzy", "Automatico (fuzzy)"),
    ("exact", "Nome esatto"),
    ("all", "Tutti nella cartella"),
    ("no", "Disattivato"),
]

FSR_OPTIONS: list[tuple[str, str]] = [
    ("off", "Disattivato"),
    ("balanced", "AMD FSR — Bilanciato"),
    ("sharp", "AMD FSR — Nitido"),
    ("soft", "AMD FSR — Morbido"),
]

THUMB_W = 280
THUMB_H = 158
HOVER_INTERVAL_MS = 480


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return ""
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_player_time(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds <= 0:
        total = 0
    else:
        total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "0 MB"
    gb = size_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.1f} GB" if gb >= 10.0 else f"{gb:.2f} GB"
    mb = size_bytes / (1024 ** 2)
    if mb >= 1.0:
        return f"{mb:.0f} MB" if mb >= 100.0 else f"{mb:.1f} MB"
    return f"{max(1, size_bytes // 1024)} KB"


def compute_quality_badge(width: int, height: int) -> str:
    if height >= 2000 or width >= 3800:
        return "4K"
    if height >= 1400:
        return "1440p"
    if height >= 1000 or width >= 1900:
        return "1080p"
    if height >= 700 or width >= 1200:
        return "720p"
    return ""


def natural_sort_key(text: str) -> list[int | str]:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text.casefold())]


class ThumbnailCache:
    """Cache LRU in memoria per le miniature statiche Gdk.Texture."""

    def __init__(self, max_items: int = 150) -> None:
        self.max_items = max_items
        self._cache: OrderedDict[str, Gdk.Texture] = OrderedDict()

    def get(self, path: Path, stamp: int) -> Gdk.Texture | None:
        key = f"{path}:{stamp}"
        tex = self._cache.get(key)
        if tex is not None:
            self._cache.move_to_end(key)
            return tex
        if not path.is_file():
            return None
        try:
            tex = Gdk.Texture.new_from_filename(str(path))
        except GLib.Error:
            return None
        self._cache[key] = tex
        if len(self._cache) > self.max_items:
            self._cache.popitem(last=False)
        return tex

    def clear(self) -> None:
        self._cache.clear()


class VideoItem(GObject.Object):
    """Modello dati GObject per un singolo video nella libreria."""

    def __init__(self, record: dict[str, Any], library_dir: Path) -> None:
        super().__init__()
        self.vid: str = str(record["id"])
        self.rel_path: str = str(record["rel_path"])
        self.title: str = str(record["title"])
        self.rel_dir: str = str(record.get("rel_dir") or "")
        self.top_folder: str = str(record.get("top_folder") or "")
        self.size_bytes: int = int(record.get("size_bytes") or 0)
        self.mtime_ns: int = int(record.get("mtime_ns") or 0)
        self.duration: float = float(record.get("duration") or 0.0)
        self.width: int = int(record.get("width") or 0)
        self.height: int = int(record.get("height") or 0)
        self.vcodec: str = str(record.get("vcodec") or "")
        self.acodec: str = str(record.get("acodec") or "")
        self.preview_count: int = int(record.get("preview_count") or 0)
        self.added_at: int = int(record.get("added_at") or 0)

        self.library_dir: Path = library_dir
        self.video_path: Path = library_dir / self.rel_path
        self.thumb_path: Path = indexer.get_thumbs_dir(library_dir) / f"{self.vid}.jpg"
        pdir = indexer.get_previews_dir(library_dir) / self.vid
        self.preview_paths: list[Path] = [pdir / f"{i}.jpg" for i in range(self.preview_count)]

        self.quality_badge: str = compute_quality_badge(self.width, self.height)
        self.duration_text: str = format_duration(self.duration)

        meta_parts: list[str] = []
        if self.top_folder:
            meta_parts.append(self.top_folder)
        meta_parts.append(format_size(self.size_bytes))
        if self.vcodec:
            meta_parts.append(self.vcodec.upper())
        self.metadata_text: str = " · ".join(meta_parts)

        self.search_blob: str = f"{self.title}\n{self.rel_path}".casefold()
        self.title_sort_key: list[int | str] = natural_sort_key(self.title)


class VideoCard(Gtk.Box):
    """Widget card 280px stile YouTube con anteprima hover animata."""

    def __init__(self, window: ZPlayerWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._window = window
        self._bound_item: VideoItem | None = None
        self._hover_timer_id: int = 0
        self._hover_textures: list[Gdk.Texture] = []
        self._hover_index: int = 0

        self.set_size_request(THUMB_W, -1)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.START)

        self.thumb_frame = Gtk.Box()
        self.thumb_frame.add_css_class("thumb-frame")
        self.thumb_frame.set_size_request(THUMB_W, THUMB_H)
        self.thumb_frame.set_overflow(Gtk.Overflow.HIDDEN)

        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)

        self.picture = Gtk.Picture()
        self.picture.set_content_fit(Gtk.ContentFit.COVER)
        self.picture.set_can_shrink(True)
        self.picture.set_hexpand(True)
        self.picture.set_vexpand(True)
        overlay.set_child(self.picture)

        self.placeholder = Gtk.Image.new_from_icon_name("video-x-generic-symbolic")
        self.placeholder.set_pixel_size(40)
        self.placeholder.add_css_class("dim-label")
        self.placeholder.set_halign(Gtk.Align.CENTER)
        self.placeholder.set_valign(Gtk.Align.CENTER)
        overlay.add_overlay(self.placeholder)

        self.quality_label = Gtk.Label()
        self.quality_label.add_css_class("badge-quality")
        self.quality_label.set_halign(Gtk.Align.START)
        self.quality_label.set_valign(Gtk.Align.START)
        self.quality_label.set_margin_top(8)
        self.quality_label.set_margin_start(8)
        self.quality_label.set_can_target(False)
        overlay.add_overlay(self.quality_label)

        self.duration_label = Gtk.Label()
        self.duration_label.add_css_class("badge-duration")
        self.duration_label.set_halign(Gtk.Align.END)
        self.duration_label.set_valign(Gtk.Align.END)
        self.duration_label.set_margin_bottom(8)
        self.duration_label.set_margin_end(8)
        self.duration_label.set_can_target(False)
        overlay.add_overlay(self.duration_label)

        self.hover_progress = Gtk.ProgressBar()
        self.hover_progress.add_css_class("hover-progress")
        self.hover_progress.set_halign(Gtk.Align.FILL)
        self.hover_progress.set_valign(Gtk.Align.END)
        self.hover_progress.set_can_target(False)
        self.hover_progress.set_visible(False)
        overlay.add_overlay(self.hover_progress)

        self.thumb_frame.append(overlay)
        self.append(self.thumb_frame)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_hover_enter)
        motion.connect("leave", self._on_hover_leave)
        self.thumb_frame.add_controller(motion)

        self.title_label = Gtk.Label()
        self.title_label.add_css_class("card-title")
        self.title_label.set_xalign(0.0)
        self.title_label.set_wrap(True)
        self.title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.title_label.set_lines(2)
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_label.set_size_request(THUMB_W, -1)
        self.append(self.title_label)

        self.meta_label = Gtk.Label()
        self.meta_label.add_css_class("dim-label")
        self.meta_label.add_css_class("card-meta")
        self.meta_label.set_xalign(0.0)
        self.meta_label.set_single_line_mode(True)
        self.meta_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.meta_label.set_size_request(THUMB_W, -1)
        self.append(self.meta_label)

    def bind(self, item: VideoItem) -> None:
        self.stop_hover()
        self._bound_item = item

        self.title_label.set_text(item.title)
        self.title_label.set_tooltip_text(item.title)
        self.meta_label.set_text(item.metadata_text)

        if item.quality_badge:
            self.quality_label.set_text(item.quality_badge)
            self.quality_label.set_visible(True)
        else:
            self.quality_label.set_visible(False)

        if item.duration_text:
            self.duration_label.set_text(item.duration_text)
            self.duration_label.set_visible(True)
        else:
            self.duration_label.set_visible(False)

        self._restore_static_thumb()

    def unbind(self) -> None:
        self.stop_hover()
        self._bound_item = None
        self.picture.set_paintable(None)
        self.placeholder.set_visible(True)

    def _restore_static_thumb(self) -> None:
        item = self._bound_item
        if item is None:
            self.picture.set_paintable(None)
            self.placeholder.set_visible(True)
            return
        tex = self._window.thumb_cache.get(item.thumb_path, item.mtime_ns)
        if tex is not None:
            self.picture.set_paintable(tex)
            self.placeholder.set_visible(False)
        else:
            self.picture.set_paintable(None)
            self.placeholder.set_visible(True)

    def stop_hover(self) -> None:
        if self._hover_timer_id:
            GLib.Source.remove(self._hover_timer_id)
            self._hover_timer_id = 0
        self._hover_textures.clear()
        self._hover_index = 0
        self.hover_progress.set_visible(False)
        self.hover_progress.set_fraction(0.0)

    def _on_hover_enter(self, _ctrl: Gtk.EventControllerMotion, _x: float, _y: float) -> None:
        if not self._window.cfg.get("hover_preview", True):
            return
        item = self._bound_item
        if item is None or not item.preview_paths:
            return

        self.stop_hover()
        textures: list[Gdk.Texture] = []
        for ppath in item.preview_paths:
            if ppath.is_file():
                try:
                    textures.append(Gdk.Texture.new_from_filename(str(ppath)))
                except GLib.Error:
                    pass
        if not textures:
            return

        self._hover_textures = textures
        self._hover_index = 0
        self._show_hover_frame()

        if len(textures) > 1:
            self._hover_timer_id = GLib.timeout_add(HOVER_INTERVAL_MS, self._on_hover_tick)

    def _on_hover_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self.stop_hover()
        self._restore_static_thumb()

    def _show_hover_frame(self) -> None:
        if not self._hover_textures:
            return
        total = len(self._hover_textures)
        idx = self._hover_index % total
        self.picture.set_paintable(self._hover_textures[idx])
        self.placeholder.set_visible(False)
        self.hover_progress.set_visible(True)
        self.hover_progress.set_fraction((idx + 1) / total)

    def _on_hover_tick(self) -> bool:
        if self._bound_item is None or not self._hover_textures:
            self._hover_timer_id = 0
            return GLib.SOURCE_REMOVE
        self._hover_index = (self._hover_index + 1) % len(self._hover_textures)
        self._show_hover_frame()
        return GLib.SOURCE_CONTINUE


class PreferencesDialog(Adw.PreferencesDialog):
    """Dialogo impostazioni libreria e parametri mpv."""

    def __init__(self, window: ZPlayerWindow) -> None:
        super().__init__()
        self._window = window
        self._loading = True
        self.set_title("Impostazioni")

        page = Adw.PreferencesPage()
        self.add(page)

        # --- Gruppo 1: Libreria e Interfaccia ---
        lib_group = Adw.PreferencesGroup(title="Libreria e Interfaccia")
        page.add(lib_group)

        self.lib_row = Adw.ActionRow(title="Cartella libreria")
        self._update_library_subtitle()
        change_btn = Gtk.Button(label="Cambia…", valign=Gtk.Align.CENTER)
        change_btn.connect("clicked", self._on_change_library)
        self.lib_row.add_suffix(change_btn)
        lib_group.add(self.lib_row)

        self.hover_row = Adw.SwitchRow(title="Anteprima animata al passaggio del mouse")
        self.hover_row.set_active(bool(window.cfg.get("hover_preview", True)))
        self.hover_row.connect("notify::active", self._on_hover_changed)
        lib_group.add(self.hover_row)

        self.startup_scan_row = Adw.SwitchRow(title="Aggiorna libreria all'avvio")
        self.startup_scan_row.set_active(bool(window.cfg.get("scan_on_startup", False)))
        self.startup_scan_row.connect("notify::active", self._on_startup_scan_changed)
        lib_group.add(self.startup_scan_row)

        self.theme_row = Adw.ComboRow(title="Tema")
        self.theme_row.set_model(Gtk.StringList.new([label for _, label in COLOR_SCHEME_OPTIONS]))
        cur_scheme = window.cfg.get("color_scheme", "system")
        self.theme_row.set_selected(self._index_for_key(COLOR_SCHEME_OPTIONS, cur_scheme))
        self.theme_row.connect("notify::selected", self._on_theme_changed)
        lib_group.add(self.theme_row)

        self.rebuild_row = Adw.ActionRow(
            title="Rigenera database e anteprime",
            subtitle="Ricrea miniature e metadati di tutti i video",
        )
        self.rebuild_btn = Gtk.Button(label="Rigenera", valign=Gtk.Align.CENTER)
        self.rebuild_btn.add_css_class("destructive-action")
        lib_dir = resolve_library_path(window.cfg, window.app_dir)
        self.rebuild_btn.set_sensitive(
            lib_dir is not None and lib_dir.is_dir() and not window.is_scanning
        )
        self.rebuild_btn.connect("clicked", self._on_rebuild_clicked)
        self.rebuild_row.add_suffix(self.rebuild_btn)
        lib_group.add(self.rebuild_row)

        # --- Gruppo 2: Lettore mpv ---
        mpv_group = Adw.PreferencesGroup(title="Lettore mpv")
        page.add(mpv_group)
        mpv_cfg = window.cfg["mpv"]

        self.fs_row = Adw.SwitchRow(title="Avvia a schermo intero")
        self.fs_row.set_active(bool(mpv_cfg.get("fullscreen", False)))
        self.fs_row.connect("notify::active", lambda r, _: self._save_mpv("fullscreen", r.get_active()))
        mpv_group.add(self.fs_row)

        self.hwdec_row = Adw.ComboRow(title="Decodifica hardware")
        self.hwdec_row.set_model(Gtk.StringList.new([label for _, label in HWDEC_OPTIONS]))
        self.hwdec_row.set_selected(self._index_for_key(HWDEC_OPTIONS, mpv_cfg.get("hwdec", "auto-safe")))
        self.hwdec_row.connect(
            "notify::selected",
            lambda r, _: self._save_mpv("hwdec", HWDEC_OPTIONS[r.get_selected()][0]),
        )
        mpv_group.add(self.hwdec_row)

        self.volume_row = Adw.SpinRow.new_with_range(0, 130, 5)
        self.volume_row.set_title("Volume iniziale")
        self.volume_row.set_value(float(mpv_cfg.get("volume", 100)))
        self.volume_row.connect(
            "notify::value",
            lambda r, _: self._save_mpv("volume", int(r.get_value())),
        )
        mpv_group.add(self.volume_row)

        self.alang_row = Adw.EntryRow(title="Lingue audio preferite")
        self.alang_row.set_text(str(mpv_cfg.get("alang", "")))
        self.alang_row.connect("changed", lambda r: self._save_mpv("alang", r.get_text()))
        mpv_group.add(self.alang_row)

        self.slang_row = Adw.EntryRow(title="Lingue sottotitoli preferite")
        self.slang_row.set_text(str(mpv_cfg.get("slang", "")))
        self.slang_row.connect("changed", lambda r: self._save_mpv("slang", r.get_text()))
        mpv_group.add(self.slang_row)

        self.sub_auto_row = Adw.ComboRow(title="Sottotitoli esterni")
        self.sub_auto_row.set_model(Gtk.StringList.new([label for _, label in SUB_AUTO_OPTIONS]))
        self.sub_auto_row.set_selected(
            self._index_for_key(SUB_AUTO_OPTIONS, mpv_cfg.get("sub_auto", "fuzzy"))
        )
        self.sub_auto_row.connect(
            "notify::selected",
            lambda r, _: self._save_mpv("sub_auto", SUB_AUTO_OPTIONS[r.get_selected()][0]),
        )
        mpv_group.add(self.sub_auto_row)

        self.fsr_row = Adw.ComboRow(
            title="Upscaling AMD FSR",
            subtitle="EASU + RCAS per video a risoluzione inferiore alla finestra",
        )
        self.fsr_row.set_model(Gtk.StringList.new([label for _, label in FSR_OPTIONS]))
        self.fsr_row.set_selected(
            self._index_for_key(FSR_OPTIONS, mpv_cfg.get("fsr_mode", "off"))
        )
        self.fsr_row.connect(
            "notify::selected",
            lambda r, _: self._save_mpv("fsr_mode", FSR_OPTIONS[r.get_selected()][0]),
        )
        mpv_group.add(self.fsr_row)

        self.extra_row = Adw.EntryRow(title="Parametri extra mpv")
        self.extra_row.set_text(str(mpv_cfg.get("extra_args", "")))
        self.extra_row.connect("changed", lambda r: self._save_mpv("extra_args", r.get_text()))
        mpv_group.add(self.extra_row)

        self._loading = False

    @staticmethod
    def _index_for_key(options: list[tuple[str, str]], key: str) -> int:
        for idx, (opt_key, _) in enumerate(options):
            if opt_key == key:
                return idx
        return 0

    def _update_library_subtitle(self) -> None:
        resolved = resolve_library_path(self._window.cfg, self._window.app_dir)
        self.lib_row.set_subtitle(str(resolved) if resolved is not None else "Non configurata")

    def _on_change_library(self, _btn: Gtk.Button) -> None:
        self._window.prompt_choose_library(on_chosen=self._after_library_changed)

    def _after_library_changed(self) -> None:
        self._update_library_subtitle()
        lib_dir = resolve_library_path(self._window.cfg, self._window.app_dir)
        self.rebuild_btn.set_sensitive(lib_dir is not None and lib_dir.is_dir())

    def _on_hover_changed(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._loading:
            return
        self._window.cfg["hover_preview"] = row.get_active()
        save_config(self._window.cfg, self._window.app_dir)

    def _on_startup_scan_changed(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._loading:
            return
        self._window.cfg["scan_on_startup"] = row.get_active()
        save_config(self._window.cfg, self._window.app_dir)

    def _on_theme_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(COLOR_SCHEME_OPTIONS):
            scheme = COLOR_SCHEME_OPTIONS[idx][0]
            self._window.cfg["color_scheme"] = scheme
            self._window.apply_color_scheme()
            save_config(self._window.cfg, self._window.app_dir)

    def _on_rebuild_clicked(self, _btn: Gtk.Button) -> None:
        self.close()
        self._window.start_scan(rebuild=True)

    def _save_mpv(self, key: str, value: Any) -> None:
        if self._loading:
            return
        self._window.cfg["mpv"][key] = value
        save_config(self._window.cfg, self._window.app_dir)
        self._window.player_view.apply_config(self._window.cfg)


class PlayerSeekBar(Gtk.Widget):
    """Barra di progressione video custom basata su GSK (zero Cairo) e Gtk.GestureDrag."""

    DRAG_SEEK_THROTTLE_S = 0.060

    def __init__(
        self,
        on_seek: Callable[[float, bool], None],
        on_preview_time: Callable[[float], None],
        on_drag_finished: Callable[[], None],
    ) -> None:
        super().__init__()
        self._on_seek = on_seek
        self._on_preview_time = on_preview_time
        self._on_drag_finished = on_drag_finished

        self._position: float = 0.0
        self._duration: float = 0.0
        self._dragging: bool = False
        self._hovered: bool = False
        self._drag_start_x: float = 0.0
        self._last_drag_seek_ts: float = 0.0

        self.set_size_request(-1, 20)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)

        drag = Gtk.GestureDrag(button=1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_motion_enter)
        motion.connect("leave", self._on_motion_leave)
        self.add_controller(motion)

        self.connect("unmap", self._on_unmap)

    @property
    def is_dragging(self) -> bool:
        return self._dragging

    def reset(self) -> None:
        self._position = 0.0
        self._duration = 0.0
        self._dragging = False
        self.queue_draw()

    def set_progress(self, position: float, duration: float) -> None:
        self._duration = max(0.0, float(duration)) if math.isfinite(duration) else 0.0
        if not self._dragging:
            if self._duration > 0 and math.isfinite(position):
                self._position = max(0.0, min(self._duration, float(position)))
            else:
                self._position = 0.0
        self.queue_draw()

    def _position_for_x(self, x: float) -> float:
        width = self.get_width()
        if width <= 0 or self._duration <= 0:
            return 0.0
        pad = 7.0 if width > 20 else 0.0
        track_w = max(1.0, width - 2.0 * pad)
        frac = max(0.0, min(1.0, (x - pad) / track_w))
        return frac * self._duration

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width = float(self.get_width())
        height = float(self.get_height())
        if width <= 0 or height <= 0:
            return
        active = self._hovered or self._dragging
        track_h = 7.0 if active else 5.0
        knob_r = 7.0 if active else 5.0
        pad = 7.0 if width > 20 else 0.0
        track_x = pad
        track_w = max(1.0, width - 2.0 * pad)
        track_y = (height - track_h) / 2.0
        radius = track_h / 2.0

        bg_col = Gdk.RGBA()
        bg_col.red, bg_col.green, bg_col.blue, bg_col.alpha = 1.0, 1.0, 1.0, 0.28
        bg_rect = Graphene.Rect().init(track_x, track_y, track_w, track_h)
        rr_bg = Gsk.RoundedRect()
        rr_bg.init_from_rect(bg_rect, radius)
        snapshot.push_rounded_clip(rr_bg)
        snapshot.append_color(bg_col, bg_rect)
        snapshot.pop()

        frac = max(0.0, min(1.0, self._position / self._duration)) if self._duration > 0 else 0.0
        fill_w = frac * track_w
        if fill_w > 0.5:
            accent = Adw.StyleManager.get_default().get_accent_color_rgba()
            fg_rect = Graphene.Rect().init(track_x, track_y, fill_w, track_h)
            rr_fg = Gsk.RoundedRect()
            rr_fg.init_from_rect(fg_rect, radius)
            snapshot.push_rounded_clip(rr_fg)
            snapshot.append_color(accent, fg_rect)
            snapshot.pop()

        knob_x = track_x + frac * track_w
        knob_y = height / 2.0
        white = Gdk.RGBA()
        white.red, white.green, white.blue, white.alpha = 1.0, 1.0, 1.0, 1.0
        k_rect = Graphene.Rect().init(knob_x - knob_r, knob_y - knob_r, knob_r * 2.0, knob_r * 2.0)
        rr_k = Gsk.RoundedRect()
        rr_k.init_from_rect(k_rect, knob_r)
        snapshot.push_rounded_clip(rr_k)
        snapshot.append_color(white, k_rect)
        snapshot.pop()

    def _on_drag_begin(
        self, _gesture: Gtk.GestureDrag, start_x: float, _start_y: float
    ) -> None:
        if self._duration <= 0:
            return
        self._drag_start_x = start_x
        self._dragging = True
        target = self._position_for_x(start_x)
        self._position = target
        self._last_drag_seek_ts = time.monotonic()
        self.queue_draw()
        self._on_preview_time(target)
        self._on_seek(target, True)

    def _on_drag_update(
        self, _gesture: Gtk.GestureDrag, offset_x: float, _offset_y: float
    ) -> None:
        if not self._dragging or self._duration <= 0:
            return
        target = self._position_for_x(self._drag_start_x + offset_x)
        self._position = target
        self.queue_draw()
        self._on_preview_time(target)
        now = time.monotonic()
        if now - self._last_drag_seek_ts >= self.DRAG_SEEK_THROTTLE_S:
            self._last_drag_seek_ts = now
            self._on_seek(target, True)

    def _on_drag_end(
        self, _gesture: Gtk.GestureDrag, offset_x: float, _offset_y: float
    ) -> None:
        if not self._dragging:
            return
        target = self._position_for_x(self._drag_start_x + offset_x)
        self._dragging = False
        self._position = target
        self.queue_draw()
        self._on_preview_time(target)
        if self._duration > 0:
            self._on_seek(target, False)
        self._on_drag_finished()

    def _on_motion_enter(
        self, _ctrl: Gtk.EventControllerMotion, _x: float, _y: float
    ) -> None:
        self._hovered = True
        self.queue_draw()

    def _on_motion_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self._hovered = False
        self.queue_draw()

    def _on_unmap(self, _widget: Gtk.Widget) -> None:
        self._dragging = False
        self._hovered = False


class EmbeddedPlayerView(Gtk.Box):
    """Vista player libmpv integrata con controlli GTK minimali a scomparsa automatica."""

    HIDE_DELAY_MS = 2500
    POLL_INTERVAL_MS = 200

    def __init__(self, window: ZPlayerWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._window = window
        self.add_css_class("player-view")
        self.set_hexpand(True)
        self.set_vexpand(True)

        self._queue: player.PlaybackQueue | None = None
        self._pending_path: Path | None = None
        self._active = False
        self._gl_ready = False
        self._updating_volume = False
        self._pointer_in_controls = False
        self._last_motion_pos: tuple[float, float] | None = None
        self._hide_timer_id = 0
        self._poll_timer_id = 0
        self._duration = 0.0
        self._last_known_pos = 0.0
        self._optimistic_until = 0.0
        self._drag_start_x = 0.0
        self._drag_start_y = 0.0
        self._drag_started_move = False

        self.engine = player.LibMpvEngine(
            cfg=window.cfg,
            on_frame_ready=self._on_frame_ready,
            on_file_loaded=self._on_file_loaded,
            on_end_file=self._on_end_file,
        )

        self.overlay = Gtk.Overlay()
        self.overlay.set_hexpand(True)
        self.overlay.set_vexpand(True)
        self.append(self.overlay)

        # Base OpenGL / GLES (preferisce OpenGL desktop con fallback GL | GLES)
        self.gl_area = Gtk.GLArea()
        allowed_apis = Gdk.GLAPI.GL | Gdk.GLAPI.GLES
        display = Gdk.Display.get_default()
        if display is not None:
            try:
                probe_ctx = display.create_gl_context()
                probe_ctx.set_allowed_apis(Gdk.GLAPI.GL)
                if probe_ctx.realize():
                    allowed_apis = Gdk.GLAPI.GL
            except GLib.Error:
                pass
        self.gl_area.set_allowed_apis(allowed_apis)
        self.gl_area.set_hexpand(True)
        self.gl_area.set_vexpand(True)
        self.gl_area.set_auto_render(False)
        self.gl_area.set_focusable(True)
        self.gl_area.connect("realize", self._on_gl_realize)
        self.gl_area.connect("unrealize", self._on_gl_unrealize)
        self.gl_area.connect("render", self._on_gl_render)
        self.overlay.set_child(self.gl_area)

        gl_click = Gtk.GestureClick(button=1)
        gl_click.connect("pressed", self._on_gl_pressed)
        gl_click.connect("released", self._on_gl_clicked)
        self.gl_area.add_controller(gl_click)
        self._gl_click = gl_click

        gl_drag = Gtk.GestureDrag(button=1)
        gl_drag.connect("drag-begin", self._on_gl_drag_begin)
        gl_drag.connect("drag-update", self._on_gl_drag_update)
        self.gl_area.add_controller(gl_drag)

        # Barra superiore minimale a scomparsa (fade CSS senza unmap/remap)
        self.top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.top_bar.add_css_class("player-topbar")

        self.win_controls_start = Gtk.WindowControls(side=Gtk.PackType.START)
        self.top_bar.append(self.win_controls_start)

        self.back_btn = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name="go-previous-symbolic",
                label="Libreria",
            ),
            tooltip_text="Torna alla libreria (Esc)",
        )
        self.back_btn.add_css_class("flat")
        self.back_btn.connect("clicked", lambda _b: self._window.exit_player())
        self.top_bar.append(self.back_btn)

        self.title_label = Gtk.Label(xalign=0.0, hexpand=True)
        self.title_label.add_css_class("player-title")
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.top_bar.append(self.title_label)

        self.queue_badge = Gtk.Label()
        self.queue_badge.add_css_class("player-queue-badge")
        self.queue_badge.set_valign(Gtk.Align.CENTER)
        self.queue_badge.set_visible(False)
        self.top_bar.append(self.queue_badge)

        self.win_controls_end = Gtk.WindowControls(side=Gtk.PackType.END)
        self.top_bar.append(self.win_controls_end)

        self.top_window_handle = Gtk.WindowHandle(child=self.top_bar)
        self.top_window_handle.set_valign(Gtk.Align.START)
        self.top_window_handle.set_halign(Gtk.Align.FILL)
        self.overlay.add_overlay(self.top_window_handle)

        # Barra controlli inferiore minimale a scomparsa (fade CSS senza unmap/remap)
        self.controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.controls_box.add_css_class("player-controls")
        self.controls_box.set_valign(Gtk.Align.END)
        self.controls_box.set_halign(Gtk.Align.FILL)

        self.seek_bar = PlayerSeekBar(
            on_seek=self._on_seek_bar_seek,
            on_preview_time=self._on_seek_bar_preview,
            on_drag_finished=self._on_seek_bar_drag_finished,
        )
        self.controls_box.append(self.seek_bar)

        controls_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        self.prev_btn = Gtk.Button(
            icon_name="media-skip-backward-symbolic",
            tooltip_text="Video precedente (P / <)",
        )
        self.prev_btn.add_css_class("flat")
        self.prev_btn.connect("clicked", lambda _b: self.play_prev())
        controls_row.append(self.prev_btn)

        self.play_btn = Gtk.Button(
            icon_name="media-playback-pause-symbolic",
            tooltip_text="Riproduci / Pausa (Spazio)",
        )
        self.play_btn.add_css_class("flat")
        self.play_btn.connect("clicked", lambda _b: self.toggle_pause())
        controls_row.append(self.play_btn)

        self.next_btn = Gtk.Button(
            icon_name="media-skip-forward-symbolic",
            tooltip_text="Video successivo (N / >)",
        )
        self.next_btn.add_css_class("flat")
        self.next_btn.connect("clicked", lambda _b: self.play_next())
        controls_row.append(self.next_btn)

        self.time_label = Gtk.Label(label="0:00 / 0:00")
        self.time_label.add_css_class("numeric")
        self.time_label.add_css_class("player-time")
        self.time_label.set_margin_start(6)
        controls_row.append(self.time_label)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        controls_row.append(spacer)

        self.fsr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.fsr_box.set_margin_top(4)
        self.fsr_box.set_margin_bottom(4)
        self.fsr_box.set_margin_start(4)
        self.fsr_box.set_margin_end(4)
        self.fsr_popover = Gtk.Popover(child=self.fsr_box)
        self.fsr_popover.connect("notify::visible", self._on_fsr_popover_visible_changed)

        self.fsr_btn = Gtk.MenuButton(
            label="FSR",
            tooltip_text="Upscaling AMD FSR (Disattivato)",
            popover=self.fsr_popover,
        )
        self.fsr_btn.add_css_class("flat")
        self.fsr_btn.add_css_class("fsr-button")
        controls_row.append(self.fsr_btn)
        self._sync_fsr_controls()

        self.audio_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.audio_box.set_margin_top(4)
        self.audio_box.set_margin_bottom(4)
        self.audio_box.set_margin_start(4)
        self.audio_box.set_margin_end(4)
        self.audio_popover = Gtk.Popover()
        self.audio_popover.set_child(self.audio_box)
        self.audio_popover.connect("notify::visible", self._on_popover_visible_changed)

        self.audio_btn = Gtk.MenuButton(
            icon_name="audio-speakers-symbolic",
            tooltip_text="Traccia audio",
            popover=self.audio_popover,
        )
        self.audio_btn.add_css_class("flat")
        self.audio_btn.set_visible(False)
        controls_row.append(self.audio_btn)

        self.sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.sub_box.set_margin_top(4)
        self.sub_box.set_margin_bottom(4)
        self.sub_box.set_margin_start(4)
        self.sub_box.set_margin_end(4)
        self.sub_popover = Gtk.Popover()
        self.sub_popover.set_child(self.sub_box)
        self.sub_popover.connect("notify::visible", self._on_popover_visible_changed)

        self.sub_btn = Gtk.MenuButton(
            icon_name="media-view-subtitles-symbolic",
            tooltip_text="Sottotitoli",
            popover=self.sub_popover,
        )
        self.sub_btn.add_css_class("flat")
        self.sub_btn.set_visible(False)
        controls_row.append(self.sub_btn)

        self.mute_btn = Gtk.Button(
            icon_name="audio-volume-high-symbolic",
            tooltip_text="Muto (M)",
        )
        self.mute_btn.add_css_class("flat")
        self.mute_btn.connect("clicked", lambda _b: self.toggle_mute())
        controls_row.append(self.mute_btn)

        self.vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 130.0, 1.0)
        self.vol_scale.set_draw_value(False)
        self.vol_scale.set_size_request(100, -1)
        self.vol_scale.set_valign(Gtk.Align.CENTER)
        self.vol_scale.add_css_class("player-volume")
        self.vol_scale.set_value(float(window.cfg["mpv"].get("volume", 100)))
        self.vol_scale.connect("value-changed", self._on_volume_changed)
        controls_row.append(self.vol_scale)

        self.fs_btn = Gtk.Button(
            icon_name="view-fullscreen-symbolic",
            tooltip_text="Schermo intero (F)",
        )
        self.fs_btn.add_css_class("flat")
        self.fs_btn.connect("clicked", lambda _b: self._window.toggle_player_fullscreen())
        controls_row.append(self.fs_btn)

        self.controls_box.append(controls_row)
        self.overlay.add_overlay(self.controls_box)

        # Movimento mouse e auto-hide
        overlay_motion = Gtk.EventControllerMotion()
        overlay_motion.connect("motion", self._on_pointer_motion)
        overlay_motion.connect("enter", self._on_pointer_enter)
        self.overlay.add_controller(overlay_motion)

        for bar in (self.top_bar, self.controls_box):
            bar_motion = Gtk.EventControllerMotion()
            bar_motion.connect("enter", self._on_controls_enter)
            bar_motion.connect("leave", self._on_controls_leave)
            bar.add_controller(bar_motion)

    def apply_config(self, cfg: dict[str, Any]) -> None:
        self.engine.apply_user_config(cfg)
        self._sync_volume_controls()
        self._sync_fsr_controls()

    def start_queue(self, queue: player.PlaybackQueue) -> None:
        self._queue = queue
        self._active = True
        self._duration = 0.0
        self._last_known_pos = 0.0
        self._optimistic_until = 0.0
        self.engine.apply_user_config(self._window.cfg)
        self._sync_volume_controls()
        self._sync_fsr_controls()
        self._update_queue_ui()
        self._reset_timeline_ui()

        cur = queue.current
        if cur is not None:
            self._load_current_path(cur)

        self._start_poll_timer()
        self._show_controls()
        self._window.set_inhibit(True)

    def stop_playback(self) -> None:
        self._active = False
        self._pending_path = None
        self._last_known_pos = 0.0
        self._optimistic_until = 0.0
        self._stop_poll_timer()
        self._stop_hide_timer()
        self.fsr_popover.popdown()
        self.audio_popover.popdown()
        self.sub_popover.popdown()
        self.engine.stop()
        self._queue = None
        self.seek_bar.reset()
        self.gl_area.set_cursor(None)
        self.top_bar.remove_css_class("player-bar-hidden")
        self.controls_box.remove_css_class("player-bar-hidden")
        self.top_window_handle.set_can_target(True)
        self.controls_box.set_can_target(True)
        self._window.set_inhibit(False)

    def shutdown(self) -> None:
        self.stop_playback()
        self.engine.shutdown()

    def _load_current_path(self, path: Path) -> None:
        self._duration = 0.0
        self._last_known_pos = 0.0
        self._optimistic_until = 0.0
        self._reset_timeline_ui()
        self._update_queue_ui()
        if self._gl_ready:
            self._pending_path = None
            self.engine.load_file(path)
        else:
            self._pending_path = path

    def _reset_timeline_ui(self) -> None:
        self.seek_bar.reset()
        self.time_label.set_text("0:00 / 0:00")
        self.play_btn.set_icon_name("media-playback-pause-symbolic")
        self.audio_btn.set_visible(False)
        self.sub_btn.set_visible(False)

    def _update_queue_ui(self) -> None:
        if self._queue is None:
            self.title_label.set_text("")
            self.queue_badge.set_visible(False)
            self.prev_btn.set_visible(False)
            self.next_btn.set_visible(False)
            return

        self.title_label.set_text(self._queue.current_title)
        badge = self._queue.status_badge
        if badge:
            self.queue_badge.set_text(badge)
            self.queue_badge.set_visible(True)
        else:
            self.queue_badge.set_visible(False)

        in_multi = self._queue.mode in ("playlist", "random")
        self.prev_btn.set_visible(in_multi)
        self.next_btn.set_visible(in_multi)
        self.prev_btn.set_sensitive(self._queue.has_prev)
        self.next_btn.set_sensitive(self._queue.has_next)

    def update_fullscreen_icon(self, is_fullscreen: bool) -> None:
        self.fs_btn.set_icon_name(
            "view-restore-symbolic" if is_fullscreen else "view-fullscreen-symbolic"
        )
        self.win_controls_start.set_visible(not is_fullscreen)
        self.win_controls_end.set_visible(not is_fullscreen)

    # --- GL Area callbacks ---
    def _on_gl_realize(self, area: Gtk.GLArea) -> None:
        area.make_current()
        if area.get_error() is not None:
            return
        self.engine.init_gl()
        self._gl_ready = True
        if self._pending_path is not None and self._active:
            path = self._pending_path
            self._pending_path = None
            self.engine.load_file(path)

    def _on_gl_unrealize(self, area: Gtk.GLArea) -> None:
        self._gl_ready = False
        area.make_current()
        self.engine.destroy_gl()

    def _on_gl_render(self, area: Gtk.GLArea, _context: Gdk.GLContext) -> bool:
        scale = max(1, area.get_scale_factor())
        self.engine.render_gl(area.get_width() * scale, area.get_height() * scale)
        return True

    def _on_frame_ready(self) -> None:
        if self._gl_ready and self.gl_area.get_realized():
            self.gl_area.queue_render()

    # --- Eventi libmpv ---
    def _on_file_loaded(self) -> None:
        if not self._active:
            return
        if self._queue is not None:
            self._queue.record_loaded()
        self._duration = self.engine.get_duration()
        self._last_known_pos = 0.0
        self._optimistic_until = 0.0
        self.seek_bar.set_progress(0.0, self._duration)
        self._refresh_tracks()
        self._update_playback_state_ui()

    def _on_end_file(self, reason: int, _error: int) -> None:
        if not self._active or self._queue is None:
            return
        if reason == player.MPV_END_FILE_REASON_STOP:
            return
        if reason == player.MPV_END_FILE_REASON_EOF:
            nxt = self._queue.next()
            if nxt is not None:
                self._load_current_path(nxt)
            else:
                self._window.exit_player()
            return
        if reason == player.MPV_END_FILE_REASON_ERROR:
            if self._queue.can_retry_after_error():
                nxt = self._queue.next()
                if nxt is not None:
                    self._load_current_path(nxt)
                    return
            self._window.toast_overlay.add_toast(
                Adw.Toast.new("Impossibile riprodurre il video")
            )
            self._window.exit_player()

    # --- Controlli riproduzione ---
    def _on_gl_pressed(self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        self._drag_started_move = False

    def _on_gl_drag_begin(self, _gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        self._drag_start_x = start_x
        self._drag_start_y = start_y
        self._drag_started_move = False

    def _on_gl_drag_update(self, gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if (
            not self._drag_started_move
            and not self._window.is_fullscreen()
            and self.gl_area.drag_check_threshold(0, 0, int(offset_x), int(offset_y))
        ):
            self._drag_started_move = True
            self._gl_click.set_state(Gtk.EventSequenceState.DENIED)
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            native = self.gl_area.get_native()
            surface = native.get_surface() if native is not None else None
            device = gesture.get_current_event_device()
            if native is not None and isinstance(surface, Gdk.Toplevel) and device is not None:
                pt = Graphene.Point()
                pt.init(self._drag_start_x + offset_x, self._drag_start_y + offset_y)
                ok, out_pt = self.gl_area.compute_point(native, pt)
                if ok:
                    nx, ny = native.get_surface_transform()
                    surface.begin_move(
                        device,
                        gesture.get_current_button(),
                        out_pt.x + nx,
                        out_pt.y + ny,
                        gesture.get_current_event_time(),
                    )
                    gesture.reset()

    def _on_gl_clicked(self, _gesture: Gtk.GestureClick, n_press: int, _x: float, _y: float) -> None:
        if self._drag_started_move:
            return
        if n_press == 1:
            self.toggle_pause()
        elif n_press == 2:
            self.toggle_pause()
            self._window.toggle_player_fullscreen()

    def toggle_pause(self) -> None:
        paused = self.engine.toggle_pause()
        self._update_playback_state_ui()
        self._window.set_inhibit(self._active and not paused)
        self._show_controls()

    def play_next(self) -> None:
        if self._queue is None or not self._queue.has_next:
            return
        nxt = self._queue.next()
        if nxt is not None:
            self._load_current_path(nxt)
            self._show_controls()

    def play_prev(self) -> None:
        if self._queue is None or not self._queue.has_prev:
            return
        prv = self._queue.prev()
        if prv is not None:
            self._load_current_path(prv)
            self._show_controls()

    def seek_relative(self, delta: float) -> None:
        if not self._active:
            return
        base_pos = self._last_known_pos
        if self._duration > 0:
            est = max(0.0, min(self._duration, base_pos + delta))
        else:
            est = max(0.0, base_pos + delta)
        self._last_known_pos = est
        self._optimistic_until = time.monotonic() + 0.25
        self.engine.seek_relative(delta)
        self.seek_bar.set_progress(est, self._duration)
        self.time_label.set_text(
            f"{format_player_time(est)} / {format_player_time(self._duration)}"
        )
        self._show_controls()

    def adjust_volume(self, delta: float) -> None:
        cur = self.engine.get_volume()
        self.engine.set_volume(cur + delta)
        self._sync_volume_controls()
        self._show_controls()

    def toggle_mute(self) -> None:
        self.engine.toggle_mute()
        self._sync_volume_controls()
        self._show_controls()

    def _on_seek_bar_preview(self, target: float) -> None:
        self._last_known_pos = target
        self.time_label.set_text(
            f"{format_player_time(target)} / {format_player_time(self._duration)}"
        )
        self._show_controls()

    def _on_seek_bar_seek(self, target: float, fast: bool) -> None:
        self._last_known_pos = target
        self._optimistic_until = time.monotonic() + (0.5 if fast else 0.3)
        self.engine.seek_absolute(target, fast=fast)
        self._show_controls()

    def _on_seek_bar_drag_finished(self) -> None:
        self._schedule_hide()

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        if self._updating_volume:
            return
        self.engine.set_volume(scale.get_value())
        self._update_mute_icon()
        self._show_controls()

    def _sync_volume_controls(self) -> None:
        self._updating_volume = True
        try:
            self.vol_scale.set_value(self.engine.get_volume())
        finally:
            self._updating_volume = False
        self._update_mute_icon()

    def _update_mute_icon(self) -> None:
        muted = self.engine.get_mute() or self.engine.get_volume() <= 0.0
        self.mute_btn.set_icon_name(
            "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
        )

    def _update_playback_state_ui(self) -> None:
        paused = self.engine.get_pause()
        self.play_btn.set_icon_name(
            "media-playback-start-symbolic" if paused else "media-playback-pause-symbolic"
        )
        self._window.set_inhibit(self._active and not paused)

        dur = self.engine.get_duration()
        if dur > 0 and abs(dur - self._duration) > 0.2:
            self._duration = dur

        raw_pos = self.engine.get_time_pos()
        if raw_pos is not None:
            if (
                time.monotonic() >= self._optimistic_until
                or abs(raw_pos - self._last_known_pos) < 1.0
            ):
                self._last_known_pos = raw_pos

        if not self.seek_bar.is_dragging:
            self.seek_bar.set_progress(self._last_known_pos, self._duration)
            self.time_label.set_text(
                f"{format_player_time(self._last_known_pos)} / {format_player_time(self._duration)}"
            )

    # --- Tracce Audio / Sottotitoli ---
    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        while True:
            child = box.get_first_child()
            if child is None:
                break
            box.remove(child)

    @staticmethod
    def _format_track_label(track: dict[str, Any], kind: str) -> str:
        tid = track.get("id", "?")
        lang = str(track.get("lang") or "").strip().upper()
        title = str(track.get("title") or "").strip()
        parts: list[str] = []
        if lang:
            parts.append(f"[{lang}]")
        if title:
            parts.append(title)
        elif not lang:
            parts.append(f"Traccia {tid}")
        if kind == "audio":
            codec = str(track.get("codec") or "").strip().upper()
            ch = track.get("demux-channel-count")
            extra: list[str] = []
            if codec:
                extra.append(codec)
            if isinstance(ch, int) and ch > 0:
                extra.append(f"{ch}ch")
            if extra:
                parts.append(f"({', '.join(extra)})")
        elif kind == "sub" and track.get("external"):
            parts.append("(esterno)")
        return " ".join(parts)

    def _make_track_button(self, label_text: str, selected: bool, on_click: Any) -> Gtk.Button:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=label_text, xalign=0.0, hexpand=True)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(36)
        row.append(lbl)
        check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check.set_opacity(1.0 if selected else 0.0)
        row.append(check)
        btn.set_child(row)
        btn.connect("clicked", on_click)
        return btn

    def _refresh_tracks(self) -> None:
        tracks = self.engine.get_tracks()
        audio_tracks = [t for t in tracks if t.get("type") == "audio"]
        sub_tracks = [t for t in tracks if t.get("type") == "sub"]

        cur_aid = self.engine.get_aid()
        cur_sid = self.engine.get_sid()

        self._clear_box(self.audio_box)
        for tr in audio_tracks:
            tid = tr.get("id")
            if tid is None:
                continue
            is_sel = (cur_aid == tid) or bool(tr.get("selected") and cur_aid is None)
            btn = self._make_track_button(
                self._format_track_label(tr, "audio"),
                is_sel,
                lambda _b, t=tid: self._select_audio(t),
            )
            self.audio_box.append(btn)
        self.audio_btn.set_visible(len(audio_tracks) > 0)

        self._clear_box(self.sub_box)
        sub_off = cur_sid in (None, "no", False)
        self.sub_box.append(
            self._make_track_button(
                "Disattivati",
                sub_off,
                lambda _b: self._select_sub("no"),
            )
        )
        for tr in sub_tracks:
            tid = tr.get("id")
            if tid is None:
                continue
            is_sel = (cur_sid == tid) or bool(tr.get("selected") and not sub_off and cur_sid is None)
            btn = self._make_track_button(
                self._format_track_label(tr, "sub"),
                is_sel,
                lambda _b, t=tid: self._select_sub(t),
            )
            self.sub_box.append(btn)
        self.sub_btn.set_visible(True)

    def _select_audio(self, track_id: int | str) -> None:
        self.engine.set_aid(track_id)
        self.audio_popover.popdown()
        self._refresh_tracks()

    def _select_sub(self, track_id: int | str) -> None:
        self.engine.set_sid(track_id)
        self.sub_popover.popdown()
        self._refresh_tracks()

    def _sync_fsr_controls(self) -> None:
        cur_mode = self.engine.get_fsr_mode()
        label_map = dict(FSR_OPTIONS)
        if cur_mode != "off" and cur_mode in label_map:
            self.fsr_btn.add_css_class("fsr-active")
            self.fsr_btn.set_tooltip_text(f"Upscaling: {label_map[cur_mode]}")
        else:
            self.fsr_btn.remove_css_class("fsr-active")
            self.fsr_btn.set_tooltip_text("Upscaling AMD FSR (Disattivato)")

        self._clear_box(self.fsr_box)
        for mode, label in FSR_OPTIONS:
            btn = self._make_track_button(
                label,
                mode == cur_mode,
                lambda _b, m=mode: self._select_fsr(m),
            )
            self.fsr_box.append(btn)

    def _select_fsr(self, mode: str) -> None:
        self._window.cfg["mpv"]["fsr_mode"] = mode
        save_config(self._window.cfg, self._window.app_dir)
        self.engine.set_fsr_mode(mode)
        self._sync_fsr_controls()
        self.fsr_popover.popdown()

    # --- Timer e auto-hide ---
    def _start_poll_timer(self) -> None:
        if self._poll_timer_id == 0:
            self._poll_timer_id = GLib.timeout_add(self.POLL_INTERVAL_MS, self._on_poll_tick)

    def _stop_poll_timer(self) -> None:
        if self._poll_timer_id:
            GLib.Source.remove(self._poll_timer_id)
            self._poll_timer_id = 0

    def _on_poll_tick(self) -> bool:
        if not self._active:
            self._poll_timer_id = 0
            return GLib.SOURCE_REMOVE
        try:
            self._update_playback_state_ui()
        except Exception:
            pass
        return GLib.SOURCE_CONTINUE

    def _stop_hide_timer(self) -> None:
        if self._hide_timer_id:
            GLib.Source.remove(self._hide_timer_id)
            self._hide_timer_id = 0

    def _schedule_hide(self) -> None:
        self._stop_hide_timer()
        if not self._active:
            return
        self._hide_timer_id = GLib.timeout_add(self.HIDE_DELAY_MS, self._on_hide_timeout)

    def _can_auto_hide(self) -> bool:
        if not self._active:
            return False
        if self.engine.get_pause():
            return False
        if self.seek_bar.is_dragging or self._pointer_in_controls:
            return False
        if self.fsr_popover.is_visible() or self.audio_popover.is_visible() or self.sub_popover.is_visible():
            return False
        return True

    def _on_hide_timeout(self) -> bool:
        self._hide_timer_id = 0
        if self._can_auto_hide():
            self.top_bar.add_css_class("player-bar-hidden")
            self.controls_box.add_css_class("player-bar-hidden")
            self.top_window_handle.set_can_target(False)
            self.controls_box.set_can_target(False)
            self.gl_area.set_cursor_from_name("none")
        return GLib.SOURCE_REMOVE

    def _show_controls(self) -> None:
        self.top_window_handle.set_can_target(True)
        self.controls_box.set_can_target(True)
        self.top_bar.remove_css_class("player-bar-hidden")
        self.controls_box.remove_css_class("player-bar-hidden")
        self.gl_area.set_cursor(None)
        self._schedule_hide()

    def _on_pointer_motion(self, _ctrl: Gtk.EventControllerMotion, x: float, y: float) -> None:
        if self._last_motion_pos is not None:
            lx, ly = self._last_motion_pos
            if abs(x - lx) <= 1.0 and abs(y - ly) <= 1.0:
                return
        self._last_motion_pos = (x, y)
        self._show_controls()

    def _on_pointer_enter(self, _ctrl: Gtk.EventControllerMotion, x: float, y: float) -> None:
        self._last_motion_pos = (x, y)
        self._show_controls()

    def _on_controls_enter(self, _ctrl: Gtk.EventControllerMotion, _x: float, _y: float) -> None:
        self._pointer_in_controls = True
        self._show_controls()

    def _on_controls_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self._pointer_in_controls = False
        self._schedule_hide()

    def _on_popover_visible_changed(self, popover: Gtk.Popover, _pspec: Any) -> None:
        if popover.is_visible():
            self._refresh_tracks()
            self._show_controls()
        else:
            self._schedule_hide()

    def _on_fsr_popover_visible_changed(self, popover: Gtk.Popover, _pspec: Any) -> None:
        if popover.is_visible():
            self._sync_fsr_controls()
            self._show_controls()
        else:
            self._schedule_hide()

    # --- Scorciatoie tastiera ---
    def handle_key_pressed(self, keyval: int, state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            if self.fsr_popover.is_visible():
                self.fsr_popover.popdown()
                return True
            if self.audio_popover.is_visible():
                self.audio_popover.popdown()
                return True
            if self.sub_popover.is_visible():
                self.sub_popover.popdown()
                return True
            self._window.exit_player()
            return True
        if keyval in (Gdk.KEY_space, Gdk.KEY_k, Gdk.KEY_K):
            self.toggle_pause()
            return True
        if keyval in (Gdk.KEY_f, Gdk.KEY_F, Gdk.KEY_F11):
            self._window.toggle_player_fullscreen()
            return True
        if keyval == Gdk.KEY_Left:
            shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
            self.seek_relative(-30.0 if shift else -5.0)
            return True
        if keyval == Gdk.KEY_Right:
            shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
            self.seek_relative(30.0 if shift else 5.0)
            return True
        if keyval == Gdk.KEY_Up:
            self.adjust_volume(5.0)
            return True
        if keyval == Gdk.KEY_Down:
            self.adjust_volume(-5.0)
            return True
        if keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.toggle_mute()
            return True
        if keyval in (Gdk.KEY_Page_Down, Gdk.KEY_n, Gdk.KEY_N, Gdk.KEY_greater):
            self.play_next()
            return True
        if keyval in (Gdk.KEY_Page_Up, Gdk.KEY_p, Gdk.KEY_P, Gdk.KEY_less):
            self.play_prev()
            return True
        return False


class ZPlayerWindow(Adw.ApplicationWindow):
    """Finestra principale di zPlayer."""

    def __init__(self, app: Adw.Application, app_dir: Path) -> None:
        super().__init__(application=app, title="zPlayer")
        self.app_dir = app_dir
        self.cfg: dict[str, Any] = load_config(app_dir)
        self.thumb_cache = ThumbnailCache(max_items=150)

        self._scan_cancel: threading.Event | None = None
        self._scan_thread: threading.Thread | None = None
        self.is_scanning: bool = False
        self._current_library_dir: Path | None = None

        self._search_text: str = ""
        self._selected_folder: str = ""
        self._folder_values: list[str] = []
        self._updating_folders: bool = False
        self._updating_sort: bool = False
        self._items_by_id: dict[str, VideoItem] = {}
        self._inhibit_cookie: int = 0

        self.set_default_size(1220, 780)
        self.connect("close-request", self._on_close_request)
        self.connect("notify::fullscreened", self._on_fullscreen_changed)
        self.apply_color_scheme()

        # --- Modelli dati ---
        self.list_store = Gio.ListStore(item_type=VideoItem)
        self.custom_filter = Gtk.CustomFilter.new(self._filter_func)
        self.filter_model = Gtk.FilterListModel.new(self.list_store, self.custom_filter)
        self.custom_sorter = Gtk.CustomSorter.new(self._sort_func)
        self.sort_model = Gtk.SortListModel.new(self.filter_model, self.custom_sorter)
        self.selection_model = Gtk.NoSelection.new(self.sort_model)

        # --- Layout principale ---
        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.root_stack = Gtk.Stack()
        self.root_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.toast_overlay.set_child(self.root_stack)

        toolbar_view = Adw.ToolbarView()
        self.root_stack.add_named(toolbar_view, "library")

        # --- HeaderBar ---
        header = Adw.HeaderBar()
        header.set_show_title(False)
        toolbar_view.add_top_bar(header)

        left_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Filtra per nome…")
        self.search_entry.set_size_request(240, -1)
        self.search_entry.set_search_delay(0)
        self.search_entry.connect("search-changed", self._on_search_changed)
        left_box.append(self.search_entry)

        self.folder_dropdown = Gtk.DropDown()
        self.folder_dropdown.set_model(Gtk.StringList.new(["Tutte le cartelle"]))
        self.folder_dropdown.set_visible(False)
        self.folder_dropdown.connect("notify::selected", self._on_folder_changed)
        left_box.append(self.folder_dropdown)

        self.play_all_btn = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name="media-playback-start-symbolic",
                label="Play All",
            ),
            tooltip_text="Riproduci tutti i video visualizzati in ordine",
        )
        self.play_all_btn.connect("clicked", self._on_play_all)
        left_box.append(self.play_all_btn)

        self.play_random_btn = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name="media-playlist-shuffle-symbolic",
                label="Play Random",
            ),
            tooltip_text="Riproduzione casuale infinita dei video visualizzati",
        )
        self.play_random_btn.connect("clicked", self._on_play_random)
        left_box.append(self.play_random_btn)

        header.pack_start(left_box)

        right_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.count_label = Gtk.Label()
        self.count_label.add_css_class("dim-label")
        self.count_label.add_css_class("numeric")
        self.count_label.set_margin_end(4)
        right_box.append(self.count_label)

        self.sort_dropdown = Gtk.DropDown()
        self.sort_dropdown.set_model(Gtk.StringList.new([label for _, label in SORT_OPTIONS]))
        self._updating_sort = True
        self.sort_dropdown.set_selected(self._sort_index(self.cfg.get("sort_by", "title")))
        self._updating_sort = False
        self.sort_dropdown.connect("notify::selected", self._on_sort_changed)
        right_box.append(self.sort_dropdown)

        self.refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text="Aggiorna libreria",
        )
        self.refresh_btn.connect(
            "clicked", lambda _b: self.start_scan(rebuild=False, manual=True)
        )
        right_box.append(self.refresh_btn)

        self.settings_btn = Gtk.Button(
            icon_name="emblem-system-symbolic",
            tooltip_text="Impostazioni",
        )
        self.settings_btn.connect("clicked", self._on_open_settings)
        right_box.append(self.settings_btn)
        header.pack_end(right_box)

        # --- Barra progresso scansione ---
        self.scan_banner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.scan_banner.add_css_class("scan-banner")
        self.scan_banner.set_visible(False)

        self.scan_label = Gtk.Label(xalign=0.0)
        self.scan_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.scan_banner.append(self.scan_label)

        self.scan_progress = Gtk.ProgressBar()
        self.scan_banner.append(self.scan_progress)
        toolbar_view.add_top_bar(self.scan_banner)

        # --- Stack contenuti ---
        self.content_stack = Gtk.Stack()
        self.content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        toolbar_view.set_content(self.content_stack)

        # Pagina setup / disco non montato
        self.setup_page = Adw.StatusPage()
        setup_actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )
        self.retry_btn = Gtk.Button(label="Riprova")
        self.retry_btn.add_css_class("suggested-action")
        self.retry_btn.add_css_class("pill")
        self.retry_btn.connect("clicked", lambda _b: self.reload_from_config())
        setup_actions.append(self.retry_btn)

        self.choose_lib_btn = Gtk.Button(label="Scegli cartella libreria…")
        self.choose_lib_btn.add_css_class("pill")
        self.choose_lib_btn.connect("clicked", lambda _b: self.prompt_choose_library())
        setup_actions.append(self.choose_lib_btn)
        self.setup_page.set_child(setup_actions)
        self.content_stack.add_named(self.setup_page, "setup")

        # Pagina risultato vuoto
        self.empty_page = Adw.StatusPage(
            icon_name="edit-find-symbolic",
            title="Nessun video trovato",
            description="Modifica i filtri di ricerca o aggiungi video alla libreria.",
        )
        self.content_stack.add_named(self.empty_page, "empty")

        # Pagina griglia
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_factory_setup)
        factory.connect("bind", self._on_factory_bind)
        factory.connect("unbind", self._on_factory_unbind)

        self.grid_view = Gtk.GridView.new(self.selection_model, factory)
        self.grid_view.add_css_class("video-grid")
        self.grid_view.set_single_click_activate(True)
        self.grid_view.set_min_columns(1)
        self.grid_view.set_max_columns(8)
        self.grid_view.connect("activate", self._on_grid_activate)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(self.grid_view)
        self.content_stack.add_named(scrolled, "grid")

        # --- Vista player integrato ---
        self.player_view = EmbeddedPlayerView(self)
        self.root_stack.add_named(self.player_view, "player")
        self.root_stack.set_visible_child_name("library")

        # --- Scorciatoie tastiera ---
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        self.reload_from_config()

    def apply_color_scheme(self) -> None:
        scheme = self.cfg.get("color_scheme", "system")
        mgr = Adw.StyleManager.get_default()
        if scheme == "dark":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        elif scheme == "light":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        else:
            mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)

    @staticmethod
    def _sort_index(sort_key: str) -> int:
        for idx, (key, _) in enumerate(SORT_OPTIONS):
            if key == sort_key:
                return idx
        return 0

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self.root_stack.get_visible_child_name() == "player":
            return self.player_view.handle_key_pressed(keyval, state)

        ctrl_pressed = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl_pressed and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self.search_entry.grab_focus()
            self.search_entry.select_region(0, -1)
            return True
        if keyval == Gdk.KEY_Escape and self.search_entry.has_focus():
            if self.search_entry.get_text():
                self.search_entry.set_text("")
            else:
                self.grid_view.grab_focus()
            return True
        return False

    def _on_fullscreen_changed(self, _win: Adw.ApplicationWindow, _pspec: Any) -> None:
        self.player_view.update_fullscreen_icon(self.is_fullscreen())

    def set_inhibit(self, active: bool) -> None:
        app = self.get_application()
        if app is None:
            return
        if active and self._inhibit_cookie == 0:
            self._inhibit_cookie = app.inhibit(
                self,
                Gtk.ApplicationInhibitFlags.IDLE,
                "Riproduzione video",
            )
        elif not active and self._inhibit_cookie != 0:
            app.uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0

    def toggle_player_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()
        self.player_view.update_fullscreen_icon(self.is_fullscreen())

    def start_playback(self, queue: player.PlaybackQueue) -> None:
        self.root_stack.set_visible_child_name("player")
        self.player_view.start_queue(queue)
        if self.cfg["mpv"].get("fullscreen", False) and not self.is_fullscreen():
            self.fullscreen()
        self.player_view.update_fullscreen_icon(self.is_fullscreen())
        self.player_view.gl_area.grab_focus()

    def exit_player(self) -> None:
        self.player_view.stop_playback()
        self.set_inhibit(False)
        if self.is_fullscreen():
            self.unfullscreen()
        self.root_stack.set_visible_child_name("library")
        self.grid_view.grab_focus()

    def _on_close_request(self, _win: Adw.ApplicationWindow) -> bool:
        self.cancel_active_scan()
        self.player_view.shutdown()
        self.set_inhibit(False)
        return False

    def cancel_active_scan(self) -> None:
        if self._scan_cancel is not None:
            self._scan_cancel.set()

    def reload_from_config(self) -> None:
        self.cancel_active_scan()
        lib_dir = resolve_library_path(self.cfg, self.app_dir)
        raw_cfg_path = str(self.cfg.get("library_path") or "").strip()

        if lib_dir is None or not lib_dir.is_dir():
            self._current_library_dir = None
            self.list_store.remove_all()
            self._items_by_id.clear()
            self.thumb_cache.clear()
            self._refresh_folders()
            self._update_controls_state(has_library=False)

            if raw_cfg_path:
                self.setup_page.set_icon_name("drive-harddisk-symbolic")
                self.setup_page.set_title("Libreria non disponibile")
                self.setup_page.set_description(
                    f"La cartella configurata non è raggiungibile (disco smontato o percorso spostato):\n{lib_dir}"
                )
                self.retry_btn.set_visible(True)
                self.choose_lib_btn.remove_css_class("suggested-action")
            else:
                self.setup_page.set_icon_name("folder-videos-symbolic")
                self.setup_page.set_title("Configura la libreria video")
                self.setup_page.set_description(
                    "Scegli la cartella locale o su disco esterno che contiene i tuoi video."
                )
                self.retry_btn.set_visible(False)
                self.choose_lib_btn.add_css_class("suggested-action")

            self.content_stack.set_visible_child_name("setup")
            self._update_count_and_page()
            return

        self._current_library_dir = lib_dir
        self._update_controls_state(has_library=True)
        self._load_cached_into_store(lib_dir)

        if self.cfg.get("scan_on_startup", False) or self.list_store.get_n_items() == 0:
            self.start_scan(rebuild=False)

    def _update_controls_state(self, has_library: bool) -> None:
        self.search_entry.set_sensitive(has_library)
        self.sort_dropdown.set_sensitive(has_library)
        self.refresh_btn.set_sensitive(has_library and not self.is_scanning)
        can_play = has_library and self.sort_model.get_n_items() > 0
        self.play_all_btn.set_sensitive(can_play)
        self.play_random_btn.set_sensitive(can_play)

    def _load_cached_into_store(self, library_dir: Path) -> None:
        self.thumb_cache.clear()
        records = indexer.load_videos(library_dir)
        items = [VideoItem(rec, library_dir) for rec in records]
        self._items_by_id = {it.vid: it for it in items}
        self.list_store.splice(0, self.list_store.get_n_items(), items)
        self._refresh_folders()
        self._update_count_and_page()

    def _refresh_folders(self) -> None:
        folders = sorted(
            {
                self.list_store.get_item(i).top_folder
                for i in range(self.list_store.get_n_items())
                if self.list_store.get_item(i).top_folder
            },
            key=str.casefold,
        )
        if folders == self._folder_values and (len(folders) > 0) == self.folder_dropdown.get_visible():
            return

        self._folder_values = folders
        self._updating_folders = True
        try:
            if not folders:
                self._selected_folder = ""
                self.folder_dropdown.set_model(Gtk.StringList.new(["Tutte le cartelle"]))
                self.folder_dropdown.set_selected(0)
                self.folder_dropdown.set_visible(False)
            else:
                labels = ["Tutte le cartelle"] + folders
                self.folder_dropdown.set_model(Gtk.StringList.new(labels))
                if self._selected_folder in folders:
                    self.folder_dropdown.set_selected(folders.index(self._selected_folder) + 1)
                else:
                    self._selected_folder = ""
                    self.folder_dropdown.set_selected(0)
                self.folder_dropdown.set_visible(True)
        finally:
            self._updating_folders = False

    def _filter_func(self, item: VideoItem) -> bool:
        if self._selected_folder and item.top_folder != self._selected_folder:
            return False
        if self._search_text and self._search_text not in item.search_blob:
            return False
        return True

    def _sort_func(self, a: VideoItem, b: VideoItem, _user_data: Any = None) -> int:
        sort_by = self.cfg.get("sort_by", "title")
        if sort_by == "added_desc":
            if a.added_at != b.added_at:
                return -1 if a.added_at > b.added_at else 1
        elif sort_by == "duration_desc":
            if a.duration != b.duration:
                return -1 if a.duration > b.duration else 1
        elif sort_by == "size_desc":
            if a.size_bytes != b.size_bytes:
                return -1 if a.size_bytes > b.size_bytes else 1

        if a.title_sort_key != b.title_sort_key:
            return -1 if a.title_sort_key < b.title_sort_key else 1
        if a.rel_path != b.rel_path:
            return -1 if a.rel_path < b.rel_path else 1
        return 0

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_text = entry.get_text().strip().casefold()
        self.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_count_and_page()

    def _on_folder_changed(self, dropdown: Gtk.DropDown, _pspec: Any) -> None:
        if self._updating_folders:
            return
        idx = dropdown.get_selected()
        if idx == 0 or idx == Gtk.INVALID_LIST_POSITION:
            self._selected_folder = ""
        else:
            folder_idx = idx - 1
            self._selected_folder = (
                self._folder_values[folder_idx] if folder_idx < len(self._folder_values) else ""
            )
        self.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_count_and_page()

    def _on_sort_changed(self, dropdown: Gtk.DropDown, _pspec: Any) -> None:
        if self._updating_sort:
            return
        idx = dropdown.get_selected()
        if 0 <= idx < len(SORT_OPTIONS):
            self.cfg["sort_by"] = SORT_OPTIONS[idx][0]
            save_config(self.cfg, self.app_dir)
            self.custom_sorter.changed(Gtk.SorterChange.DIFFERENT)

    def _update_count_and_page(self) -> None:
        if self._current_library_dir is None:
            self.count_label.set_text("")
            self.play_all_btn.set_sensitive(False)
            self.play_random_btn.set_sensitive(False)
            return

        total = self.list_store.get_n_items()
        shown = self.sort_model.get_n_items()
        can_play = shown > 0
        self.play_all_btn.set_sensitive(can_play)
        self.play_random_btn.set_sensitive(can_play)
        if total == 0:
            self.count_label.set_text("0 video")
        elif shown == total:
            self.count_label.set_text(f"{total} video")
        else:
            self.count_label.set_text(f"{shown} / {total} video")

        if shown == 0:
            if total == 0:
                self.empty_page.set_title(
                    "Indicizzazione in corso…" if self.is_scanning else "Nessun video trovato"
                )
                self.empty_page.set_description(
                    "Attendi il completamento della scansione."
                    if self.is_scanning
                    else "La cartella selezionata non contiene file video supportati."
                )
            else:
                self.empty_page.set_title("Nessun video trovato")
                self.empty_page.set_description("Nessun video corrisponde ai filtri attivi.")
            self.content_stack.set_visible_child_name("empty")
        else:
            self.content_stack.set_visible_child_name("grid")

    def _on_factory_setup(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        list_item.set_child(VideoCard(self))

    def _on_factory_bind(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        card = list_item.get_child()
        item = list_item.get_item()
        if isinstance(card, VideoCard) and isinstance(item, VideoItem):
            card.bind(item)

    def _on_factory_unbind(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        card = list_item.get_child()
        if isinstance(card, VideoCard):
            card.unbind()

    def _on_grid_activate(self, _grid: Gtk.GridView, position: int) -> None:
        item = self.selection_model.get_item(position)
        if not isinstance(item, VideoItem):
            return
        if not item.video_path.is_file():
            self.toast_overlay.add_toast(Adw.Toast.new("File video non trovato su disco"))
            return
        queue = player.PlaybackQueue(
            "single",
            [item.video_path],
            titles={item.video_path: item.title},
        )
        self.start_playback(queue)

    def _get_visible_video_entries(self) -> tuple[list[Path], dict[Path, str]]:
        paths: list[Path] = []
        titles: dict[Path, str] = {}
        for i in range(self.sort_model.get_n_items()):
            item = self.sort_model.get_item(i)
            if isinstance(item, VideoItem) and item.video_path.is_file():
                paths.append(item.video_path)
                titles[item.video_path] = item.title
        return paths, titles

    def _launch_visible_playlist(self, random_infinite: bool) -> None:
        paths, titles = self._get_visible_video_entries()
        if not paths:
            self.toast_overlay.add_toast(Adw.Toast.new("Nessun file video disponibile su disco"))
            return
        mode = "random" if random_infinite else "playlist"
        queue = player.PlaybackQueue(mode, paths, titles=titles)
        self.start_playback(queue)

    def _on_play_all(self, _btn: Gtk.Button) -> None:
        self._launch_visible_playlist(random_infinite=False)

    def _on_play_random(self, _btn: Gtk.Button) -> None:
        self._launch_visible_playlist(random_infinite=True)

    def prompt_choose_library(self, on_chosen: Any = None) -> None:
        dialog = Gtk.FileDialog(title="Scegli cartella libreria")
        cur_dir = resolve_library_path(self.cfg, self.app_dir)
        if cur_dir is not None and cur_dir.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(cur_dir)))

        def _done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                folder = dlg.select_folder_finish(res)
            except GLib.Error:
                return
            if folder is None:
                return
            chosen = folder.get_path()
            if not chosen:
                return
            self.cfg["library_path"] = encode_library_path(Path(chosen), self.app_dir)
            save_config(self.cfg, self.app_dir)
            self.reload_from_config()
            if on_chosen is not None:
                on_chosen()

        dialog.select_folder(self, None, _done)

    def _on_open_settings(self, _btn: Gtk.Button) -> None:
        dlg = PreferencesDialog(self)
        dlg.present(self)

    def start_scan(self, rebuild: bool = False, manual: bool = False) -> None:
        lib_dir = resolve_library_path(self.cfg, self.app_dir)
        if lib_dir is None or not lib_dir.is_dir():
            self.reload_from_config()
            return
        if self.is_scanning:
            return

        if rebuild:
            self.thumb_cache.clear()
            self.list_store.remove_all()
            self._items_by_id.clear()
            self._refresh_folders()
            self._update_count_and_page()

        cancel_event = threading.Event()
        self._scan_cancel = cancel_event
        self.is_scanning = True
        self.refresh_btn.set_sensitive(False)
        self.scan_label.set_text("Scansione libreria in corso…")
        self.scan_progress.set_fraction(0.0)
        self.scan_banner.set_visible(True)
        self._update_count_and_page()

        def _on_progress(done: int, total: int, current_title: str, record: dict[str, Any] | None) -> None:
            GLib.idle_add(self._handle_scan_progress, lib_dir, cancel_event, done, total, current_title, record)

        def _on_complete(stats: dict[str, Any]) -> None:
            GLib.idle_add(self._handle_scan_complete, lib_dir, cancel_event, stats, manual)

        def _worker() -> None:
            if rebuild:
                indexer.rebuild_all(
                    lib_dir,
                    cancel_event=cancel_event,
                    on_progress=_on_progress,
                    on_complete=_on_complete,
                )
            else:
                indexer.sync_library(
                    lib_dir,
                    cancel_event=cancel_event,
                    on_progress=_on_progress,
                    on_complete=_on_complete,
                )

        self._scan_thread = threading.Thread(target=_worker, daemon=True)
        self._scan_thread.start()

    def _upsert_video_item(self, record: dict[str, Any], library_dir: Path) -> None:
        new_item = VideoItem(record, library_dir)
        old_item = self._items_by_id.get(new_item.vid)
        self._items_by_id[new_item.vid] = new_item
        if old_item is not None:
            found, pos = self.list_store.find(old_item)
            if found:
                self.list_store.splice(pos, 1, [new_item])
                return
        self.list_store.append(new_item)

    def _handle_scan_progress(
        self,
        library_dir: Path,
        cancel_event: threading.Event,
        done: int,
        total: int,
        current_title: str,
        record: dict[str, Any] | None,
    ) -> bool:
        if cancel_event.is_set() or self._current_library_dir != library_dir:
            return GLib.SOURCE_REMOVE

        self.scan_label.set_text(
            f"Indicizzazione e creazione anteprime: {done} / {total} — {current_title}"
        )
        if total > 0:
            self.scan_progress.set_fraction(min(1.0, done / total))

        if record is not None:
            self._upsert_video_item(record, library_dir)
            self._refresh_folders()
            self._update_count_and_page()
        return GLib.SOURCE_REMOVE

    def _handle_scan_complete(
        self,
        library_dir: Path,
        cancel_event: threading.Event,
        stats: dict[str, Any],
        manual: bool = False,
    ) -> bool:
        if self._scan_cancel is cancel_event:
            self.is_scanning = False
            self.scan_banner.set_visible(False)
            self._update_controls_state(has_library=self._current_library_dir is not None)

        if self._current_library_dir != library_dir:
            return GLib.SOURCE_REMOVE

        removed_ids = set(stats.get("removed_ids") or [])
        if removed_ids:
            for idx in range(self.list_store.get_n_items() - 1, -1, -1):
                it = self.list_store.get_item(idx)
                if it.vid in removed_ids:
                    self._items_by_id.pop(it.vid, None)
                    self.list_store.remove(idx)

        self._refresh_folders()
        self._update_count_and_page()

        if not stats.get("cancelled"):
            processed = int(stats.get("processed") or 0)
            removed = int(stats.get("removed") or 0)
            if processed > 0 or removed > 0:
                self.toast_overlay.add_toast(
                    Adw.Toast.new(
                        f"Libreria aggiornata ({stats.get('total_disk', 0)} video)"
                    )
                )
            elif manual:
                self.toast_overlay.add_toast(
                    Adw.Toast.new(
                        f"Libreria già aggiornata ({stats.get('total_disk', 0)} video)"
                    )
                )
        return GLib.SOURCE_REMOVE


class ZPlayerApp(Adw.Application):
    """Applicazione Adw portabile senza GSettings/dconf o stato globale."""

    def __init__(self, app_dir: Path) -> None:
        super().__init__(
            application_id="local.zplayer.app",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.app_dir = app_dir
        self._css_loaded = False
        self.window: ZPlayerWindow | None = None

    def _load_css(self) -> None:
        if self._css_loaded:
            return
        css_path = Path(__file__).resolve().parent / "style.css"
        if css_path.is_file():
            provider = Gtk.CssProvider()
            provider.load_from_path(str(css_path))
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )
                self._css_loaded = True

    def do_activate(self) -> None:
        self._load_css()
        if self.window is None:
            self.window = ZPlayerWindow(self, self.app_dir)
        self.window.present()


def main(app_dir: Path) -> int:
    app = ZPlayerApp(app_dir)
    return app.run([])
