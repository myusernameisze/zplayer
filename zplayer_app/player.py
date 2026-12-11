from __future__ import annotations

import ctypes
import json
import locale
import math
import os
import random
import shlex
import threading
from pathlib import Path
from typing import Any, Callable

from gi.repository import GLib

SHADERS_DIR = Path(__file__).resolve().parent / "shaders"
FSR_SHADER_FILES: dict[str, str] = {
    "balanced": "fsr_balanced.glsl",
    "sharp": "fsr_sharp.glsl",
    "soft": "fsr_soft.glsl",
}

# --- Eventi libmpv ---
MPV_EVENT_NONE = 0
MPV_EVENT_START_FILE = 6
MPV_EVENT_END_FILE = 7
MPV_EVENT_FILE_LOADED = 8

# --- Motivi MPV_EVENT_END_FILE ---
MPV_END_FILE_REASON_EOF = 0
MPV_END_FILE_REASON_STOP = 2
MPV_END_FILE_REASON_ERROR = 4

# --- Formati proprietà ---
MPV_FORMAT_FLAG = 3
MPV_FORMAT_INT64 = 4
MPV_FORMAT_DOUBLE = 5

# --- Parametri render context ---
MPV_RENDER_PARAM_INVALID = 0
MPV_RENDER_PARAM_API_TYPE = 1
MPV_RENDER_PARAM_OPENGL_INIT_PARAMS = 2
MPV_RENDER_PARAM_OPENGL_FBO = 3
MPV_RENDER_PARAM_FLIP_Y = 4

MPV_RENDER_UPDATE_FRAME = 1

# --- Costanti OpenGL ---
GL_FRAMEBUFFER_BINDING = 0x8CA6
GL_VIEWPORT = 0x0BA2

# --- Tipi callback C ---
GET_PROC_ADDR_FN = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)
WAKEUP_CB_FN = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
RENDER_UPDATE_CB_FN = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class MpvEvent(ctypes.Structure):
    _fields_ = [
        ("event_id", ctypes.c_int),
        ("error", ctypes.c_int),
        ("reply_userdata", ctypes.c_uint64),
        ("data", ctypes.c_void_p),
    ]


class MpvEventEndFile(ctypes.Structure):
    _fields_ = [
        ("reason", ctypes.c_int),
        ("error", ctypes.c_int),
        ("playlist_entry_id", ctypes.c_int64),
    ]


class MpvRenderParam(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("data", ctypes.c_void_p),
    ]


class MpvOpenGLInitParams(ctypes.Structure):
    _fields_ = [
        ("get_proc_address", GET_PROC_ADDR_FN),
        ("get_proc_address_ctx", ctypes.c_void_p),
    ]


class MpvOpenGLFbo(ctypes.Structure):
    _fields_ = [
        ("fbo", ctypes.c_int),
        ("w", ctypes.c_int),
        ("h", ctypes.c_int),
        ("internal_format", ctypes.c_int),
    ]


class _LibBundle:
    """Riferimenti alle librerie condivise e alle firme C ABI."""

    def __init__(self) -> None:
        try:
            self.mpv = ctypes.CDLL("libmpv.so.2")
        except OSError:
            bundled_dir = os.environ.get("ZPLAYER_BUNDLED_LIB_DIR")
            if not bundled_dir:
                raise
            self.mpv = ctypes.CDLL(str(Path(bundled_dir) / "libmpv.so.2"))
        self.egl = ctypes.CDLL("libEGL.so.1")
        self.gles = ctypes.CDLL("libGLESv2.so.2")
        self.gl = ctypes.CDLL("libGL.so.1")
        self.libc = ctypes.CDLL(None)

        # EGL / dlsym / GL
        self.egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
        self.egl.eglGetProcAddress.restype = ctypes.c_void_p

        self.libc.dlsym.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.libc.dlsym.restype = ctypes.c_void_p

        for lib in (self.gles, self.gl):
            lib.glGetIntegerv.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_int)]
            lib.glGetIntegerv.restype = None

        # libmpv core
        self.mpv.mpv_create.argtypes = []
        self.mpv.mpv_create.restype = ctypes.c_void_p

        self.mpv.mpv_initialize.argtypes = [ctypes.c_void_p]
        self.mpv.mpv_initialize.restype = ctypes.c_int

        self.mpv.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
        self.mpv.mpv_terminate_destroy.restype = None

        self.mpv.mpv_set_option_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self.mpv.mpv_set_option_string.restype = ctypes.c_int

        self.mpv.mpv_set_property_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self.mpv.mpv_set_property_string.restype = ctypes.c_int

        self.mpv.mpv_set_property.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        self.mpv.mpv_set_property.restype = ctypes.c_int

        self.mpv.mpv_get_property.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        self.mpv.mpv_get_property.restype = ctypes.c_int

        self.mpv.mpv_get_property_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.mpv.mpv_get_property_string.restype = ctypes.c_void_p

        self.mpv.mpv_free.argtypes = [ctypes.c_void_p]
        self.mpv.mpv_free.restype = None

        self.mpv.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
        self.mpv.mpv_command.restype = ctypes.c_int

        self.mpv.mpv_command_async.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_char_p),
        ]
        self.mpv.mpv_command_async.restype = ctypes.c_int

        self.mpv.mpv_wait_event.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self.mpv.mpv_wait_event.restype = ctypes.POINTER(MpvEvent)

        self.mpv.mpv_set_wakeup_callback.argtypes = [ctypes.c_void_p, WAKEUP_CB_FN, ctypes.c_void_p]
        self.mpv.mpv_set_wakeup_callback.restype = None

        # libmpv render API
        self.mpv.mpv_render_context_create.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(MpvRenderParam),
        ]
        self.mpv.mpv_render_context_create.restype = ctypes.c_int

        self.mpv.mpv_render_context_set_update_callback.argtypes = [
            ctypes.c_void_p,
            RENDER_UPDATE_CB_FN,
            ctypes.c_void_p,
        ]
        self.mpv.mpv_render_context_set_update_callback.restype = None

        self.mpv.mpv_render_context_update.argtypes = [ctypes.c_void_p]
        self.mpv.mpv_render_context_update.restype = ctypes.c_uint64

        self.mpv.mpv_render_context_render.argtypes = [ctypes.c_void_p, ctypes.POINTER(MpvRenderParam)]
        self.mpv.mpv_render_context_render.restype = ctypes.c_int

        self.mpv.mpv_render_context_free.argtypes = [ctypes.c_void_p]
        self.mpv.mpv_render_context_free.restype = None


_LIBS: _LibBundle | None = None
_LIBS_LOCK = threading.Lock()


def _get_libs() -> _LibBundle:
    global _LIBS
    with _LIBS_LOCK:
        if _LIBS is None:
            _LIBS = _LibBundle()
        return _LIBS


class PlaybackQueue:
    """Gestore coda riproduzione per modalità singolo, Play All e Play Random infinito."""

    MAX_HISTORY = 100

    def __init__(
        self,
        mode: str,
        items: list[Path] | Path,
        titles: dict[Path, str] | None = None,
    ) -> None:
        if mode not in ("single", "playlist", "random"):
            raise ValueError(f"Modalità coda non valida: {mode}")

        self.mode = mode
        self.items: list[Path] = [items] if isinstance(items, Path) else list(items)
        self.titles: dict[Path, str] = dict(titles) if titles else {}
        self.index: int = 0
        self.history: list[Path] = []
        self.history_index: int = -1
        self._deck: list[Path] = []
        self._rng = random.SystemRandom()
        self.consecutive_errors: int = 0

        if self.mode == "random" and self.items:
            first = self._draw_random()
            self.history.append(first)
            self.history_index = 0

    def _draw_random(self) -> Path:
        if not self._deck:
            self._deck = list(self.items)
            self._rng.shuffle(self._deck)
            if len(self.items) > 1 and self.history and self._deck[0] == self.history[-1]:
                swap_idx = self._rng.randrange(1, len(self._deck))
                self._deck[0], self._deck[swap_idx] = self._deck[swap_idx], self._deck[0]
        return self._deck.pop(0)

    @property
    def current(self) -> Path | None:
        if self.mode == "random":
            if 0 <= self.history_index < len(self.history):
                return self.history[self.history_index]
            return None
        if 0 <= self.index < len(self.items):
            return self.items[self.index]
        return None

    @property
    def current_title(self) -> str:
        cur = self.current
        if cur is None:
            return ""
        return self.titles.get(cur) or cur.stem

    @property
    def has_prev(self) -> bool:
        if self.mode == "playlist":
            return self.index > 0
        if self.mode == "random":
            return self.history_index > 0
        return False

    @property
    def has_next(self) -> bool:
        if self.mode == "playlist":
            return self.index + 1 < len(self.items)
        if self.mode == "random":
            return len(self.items) > 0
        return False

    @property
    def status_badge(self) -> str:
        if self.mode == "playlist" and self.items:
            return f"{self.index + 1} / {len(self.items)}"
        if self.mode == "random":
            return "Casuale ∞"
        return ""

    def next(self) -> Path | None:
        if self.mode == "playlist":
            if self.index + 1 < len(self.items):
                self.index += 1
                return self.items[self.index]
            return None
        if self.mode == "random":
            if not self.items:
                return None
            if self.history_index + 1 < len(self.history):
                self.history_index += 1
                return self.history[self.history_index]
            nxt = self._draw_random()
            self.history.append(nxt)
            if len(self.history) > self.MAX_HISTORY:
                del self.history[: len(self.history) - self.MAX_HISTORY]
            self.history_index = len(self.history) - 1
            return nxt
        return None

    def prev(self) -> Path | None:
        if self.mode == "playlist":
            if self.index > 0:
                self.index -= 1
                return self.items[self.index]
            return None
        if self.mode == "random":
            if self.history_index > 0:
                self.history_index -= 1
                return self.history[self.history_index]
            return None
        return None

    def record_loaded(self) -> None:
        self.consecutive_errors = 0

    def can_retry_after_error(self) -> bool:
        self.consecutive_errors += 1
        if self.mode == "single" or not self.items:
            return False
        return self.consecutive_errors <= min(len(self.items), 5)


class LibMpvEngine:
    """Wrapper ctypes per libmpv integrato in Gtk.GLArea."""

    _ISOLATION_OPTIONS: tuple[tuple[bytes, bytes], ...] = (
        (b"config", b"no"),
        (b"terminal", b"no"),
        (b"msg-level", b"all=no"),
        (b"vo", b"libmpv"),
        (b"ytdl", b"no"),
        (b"gpu-shader-cache", b"no"),
        (b"icc-cache", b"no"),
        (b"save-position-on-quit", b"no"),
        (b"osc", b"no"),
        (b"osd-level", b"0"),
        (b"keep-open", b"no"),
        (b"input-default-bindings", b"no"),
        (b"input-vo-keyboard", b"no"),
    )

    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        on_frame_ready: Callable[[], None] | None = None,
        on_start_file: Callable[[], None] | None = None,
        on_file_loaded: Callable[[], None] | None = None,
        on_end_file: Callable[[int, int], None] | None = None,
    ) -> None:
        self._libs = _get_libs()
        self._mpv_h: int | None = None
        self._render_ctx: int | None = None
        self._destroyed = False
        self._fsr_mode: str = "off"

        self.on_frame_ready = on_frame_ready
        self.on_start_file = on_start_file
        self.on_file_loaded = on_file_loaded
        self.on_end_file = on_end_file

        self._cb_lock = threading.Lock()
        self._wakeup_scheduled = False
        self._render_scheduled = False

        # Mantieni riferimenti forti ai callback C per tutta la vita dell'istanza
        self._get_proc_cb = GET_PROC_ADDR_FN(self._get_proc_address)
        self._wakeup_cb = WAKEUP_CB_FN(self._on_mpv_wakeup)
        self._render_update_cb = RENDER_UPDATE_CB_FN(self._on_render_update)
        self._api_type_buf = ctypes.create_string_buffer(b"opengl")

        # CRITICO: GTK/Adw reimposta LC_NUMERIC; libmpv richiede "C"
        locale.setlocale(locale.LC_NUMERIC, "C")
        handle = self._libs.mpv.mpv_create()
        if not handle:
            raise RuntimeError("mpv_create() ha restituito NULL")
        self._mpv_h = int(handle)

        for key, val in self._ISOLATION_OPTIONS:
            self._libs.mpv.mpv_set_option_string(self._mpv_h, key, val)

        locale.setlocale(locale.LC_NUMERIC, "C")
        rc = self._libs.mpv.mpv_initialize(self._mpv_h)
        if rc < 0:
            self._libs.mpv.mpv_terminate_destroy(self._mpv_h)
            self._mpv_h = None
            raise RuntimeError(f"mpv_initialize() fallito con codice {rc}")

        self._libs.mpv.mpv_set_wakeup_callback(self._mpv_h, self._wakeup_cb, None)

        if cfg is not None:
            self.apply_user_config(cfg)

    def _get_proc_address(self, _ctx: int | None, name: bytes | None) -> int:
        if not name:
            return 0
        addr = self._libs.egl.eglGetProcAddress(name)
        if addr:
            return int(addr)
        for handle in (self._libs.gles._handle, self._libs.gl._handle, None):
            sym = self._libs.libc.dlsym(handle, name)
            if sym:
                return int(sym)
        return 0

    def _on_mpv_wakeup(self, _ctx: int | None) -> None:
        with self._cb_lock:
            if self._destroyed or self._wakeup_scheduled:
                return
            self._wakeup_scheduled = True
        GLib.idle_add(self._drain_events)

    def _drain_events(self) -> bool:
        with self._cb_lock:
            self._wakeup_scheduled = False
            if self._destroyed or self._mpv_h is None:
                return GLib.SOURCE_REMOVE

        mpv = self._libs.mpv
        while not self._destroyed and self._mpv_h is not None:
            ev_ptr = mpv.mpv_wait_event(self._mpv_h, 0.0)
            if not ev_ptr:
                break
            ev = ev_ptr.contents
            if ev.event_id == MPV_EVENT_NONE:
                break
            if ev.event_id == MPV_EVENT_START_FILE:
                if self.on_start_file is not None:
                    self.on_start_file()
            elif ev.event_id == MPV_EVENT_FILE_LOADED:
                if self.on_file_loaded is not None:
                    self.on_file_loaded()
            elif ev.event_id == MPV_EVENT_END_FILE:
                reason = 0
                err = 0
                if ev.data:
                    end_info = ctypes.cast(ev.data, ctypes.POINTER(MpvEventEndFile)).contents
                    reason = int(end_info.reason)
                    err = int(end_info.error)
                if self.on_end_file is not None:
                    self.on_end_file(reason, err)
        return GLib.SOURCE_REMOVE

    def _on_render_update(self, _ctx: int | None) -> None:
        with self._cb_lock:
            if self._destroyed or self._render_scheduled:
                return
            self._render_scheduled = True
        GLib.idle_add(self._process_render_update)

    def _process_render_update(self) -> bool:
        with self._cb_lock:
            self._render_scheduled = False
            if self._destroyed or self._render_ctx is None:
                return GLib.SOURCE_REMOVE
            rctx = self._render_ctx

        flags = self._libs.mpv.mpv_render_context_update(rctx)
        if (flags & MPV_RENDER_UPDATE_FRAME) and self.on_frame_ready is not None:
            self.on_frame_ready()
        return GLib.SOURCE_REMOVE

    def init_gl(self) -> None:
        """Crea il contesto OpenGL/GLES di libmpv (chiamare in GLArea::realize dopo make_current)."""
        if self._destroyed or self._mpv_h is None or self._render_ctx is not None:
            return

        gl_init = MpvOpenGLInitParams(
            get_proc_address=self._get_proc_cb,
            get_proc_address_ctx=None,
        )
        params = (MpvRenderParam * 3)(
            MpvRenderParam(
                type=MPV_RENDER_PARAM_API_TYPE,
                data=ctypes.cast(self._api_type_buf, ctypes.c_void_p),
            ),
            MpvRenderParam(
                type=MPV_RENDER_PARAM_OPENGL_INIT_PARAMS,
                data=ctypes.cast(ctypes.pointer(gl_init), ctypes.c_void_p),
            ),
            MpvRenderParam(type=MPV_RENDER_PARAM_INVALID, data=None),
        )
        rctx = ctypes.c_void_p()
        rc = self._libs.mpv.mpv_render_context_create(ctypes.byref(rctx), self._mpv_h, params)
        if rc < 0 or not rctx.value:
            raise RuntimeError(f"mpv_render_context_create() fallito con codice {rc}")

        self._render_ctx = int(rctx.value)
        self._libs.mpv.mpv_render_context_set_update_callback(
            self._render_ctx, self._render_update_cb, None
        )

    def render_gl(self, width_fallback: int, height_fallback: int) -> None:
        """Renderizza il frame corrente nell'FBO attivo."""
        if self._destroyed or self._render_ctx is None:
            return

        fbo_id = ctypes.c_int(0)
        vp = (ctypes.c_int * 4)()
        self._libs.gles.glGetIntegerv(GL_FRAMEBUFFER_BINDING, ctypes.byref(fbo_id))
        self._libs.gles.glGetIntegerv(GL_VIEWPORT, vp)

        w = int(vp[2]) if vp[2] > 0 else max(1, int(width_fallback))
        h = int(vp[3]) if vp[3] > 0 else max(1, int(height_fallback))

        fbo_param = MpvOpenGLFbo(fbo=int(fbo_id.value), w=w, h=h, internal_format=0)
        flip_y = ctypes.c_int(1)
        params = (MpvRenderParam * 3)(
            MpvRenderParam(
                type=MPV_RENDER_PARAM_OPENGL_FBO,
                data=ctypes.cast(ctypes.pointer(fbo_param), ctypes.c_void_p),
            ),
            MpvRenderParam(
                type=MPV_RENDER_PARAM_FLIP_Y,
                data=ctypes.cast(ctypes.pointer(flip_y), ctypes.c_void_p),
            ),
            MpvRenderParam(type=MPV_RENDER_PARAM_INVALID, data=None),
        )
        self._libs.mpv.mpv_render_context_render(self._render_ctx, params)

    def destroy_gl(self) -> None:
        """Libera il contesto di rendering OpenGL (chiamare in GLArea::unrealize dopo make_current)."""
        rctx = self._render_ctx
        self._render_ctx = None
        if rctx is not None:
            self._libs.mpv.mpv_render_context_set_update_callback(
                rctx, ctypes.cast(None, RENDER_UPDATE_CB_FN), None
            )
            self._libs.mpv.mpv_render_context_free(rctx)

    def shutdown(self) -> None:
        """Arresta e distrugge definitivamente l'istanza libmpv."""
        with self._cb_lock:
            self._destroyed = True
            self.on_frame_ready = None
            self.on_start_file = None
            self.on_file_loaded = None
            self.on_end_file = None

        self.destroy_gl()
        mpv_h = self._mpv_h
        self._mpv_h = None
        if mpv_h is not None:
            self._libs.mpv.mpv_set_wakeup_callback(
                mpv_h, ctypes.cast(None, WAKEUP_CB_FN), None
            )
            self._libs.mpv.mpv_terminate_destroy(mpv_h)

    def _set_prop_str(self, key: str, value: str) -> int:
        if self._destroyed or self._mpv_h is None:
            return -1
        return int(
            self._libs.mpv.mpv_set_property_string(
                self._mpv_h, key.encode("utf-8"), value.encode("utf-8")
            )
        )

    def _get_prop_str(self, key: str) -> str | None:
        if self._destroyed or self._mpv_h is None:
            return None
        ptr = self._libs.mpv.mpv_get_property_string(self._mpv_h, key.encode("utf-8"))
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr).decode("utf-8", errors="replace")
        finally:
            self._libs.mpv.mpv_free(ptr)

    def _command(self, args: list[str]) -> int:
        if self._destroyed or self._mpv_h is None:
            return -1
        arr = (ctypes.c_char_p * (len(args) + 1))()
        for idx, arg in enumerate(args):
            arr[idx] = arg.encode("utf-8")
        arr[len(args)] = None
        return int(self._libs.mpv.mpv_command(self._mpv_h, arr))

    def _command_async(self, args: list[str]) -> int:
        if self._destroyed or self._mpv_h is None:
            return -1
        arr = (ctypes.c_char_p * (len(args) + 1))()
        for idx, arg in enumerate(args):
            arr[idx] = arg.encode("utf-8")
        arr[len(args)] = None
        return int(self._libs.mpv.mpv_command_async(self._mpv_h, 0, arr))

    def apply_user_config(self, cfg: dict[str, Any]) -> None:
        if self._destroyed or self._mpv_h is None:
            return
        mpv_cfg = cfg.get("mpv") if isinstance(cfg.get("mpv"), dict) else {}

        hwdec = str(mpv_cfg.get("hwdec", "auto-safe")).strip() or "auto-safe"
        self._set_prop_str("hwdec", hwdec)

        self._set_prop_str("volume-max", "130")
        volume = max(0, min(130, int(mpv_cfg.get("volume", 100))))
        self._set_prop_str("volume", str(volume))

        sub_auto = str(mpv_cfg.get("sub_auto", "fuzzy")).strip() or "fuzzy"
        self._set_prop_str("sub-auto", sub_auto)

        alang = str(mpv_cfg.get("alang", "")).strip()
        self._set_prop_str("alang", alang)

        slang = str(mpv_cfg.get("slang", "")).strip()
        self._set_prop_str("slang", slang)

        self.set_fsr_mode(str(mpv_cfg.get("fsr_mode", "off")))

        extra_args = str(mpv_cfg.get("extra_args", "")).strip()
        if extra_args:
            try:
                tokens = shlex.split(extra_args)
            except ValueError:
                tokens = []
            for token in tokens:
                if not token.startswith("--") or len(token) <= 2:
                    continue
                body = token[2:]
                if "=" in body:
                    k, v = body.split("=", 1)
                    self._set_prop_str(k, v)
                else:
                    rc = self._set_prop_str(body, "yes")
                    if rc < 0 and body.startswith("no-") and len(body) > 3:
                        self._set_prop_str(body[3:], "no")

    def load_file(self, path: Path) -> None:
        self._command(["loadfile", str(path), "replace"])
        self.set_pause(False)

    def stop(self) -> None:
        self._command(["stop"])

    def get_pause(self) -> bool:
        if self._destroyed or self._mpv_h is None:
            return False
        val = ctypes.c_int(0)
        rc = self._libs.mpv.mpv_get_property(
            self._mpv_h, b"pause", MPV_FORMAT_FLAG, ctypes.byref(val)
        )
        return rc >= 0 and bool(val.value)

    def set_pause(self, paused: bool) -> None:
        if self._destroyed or self._mpv_h is None:
            return
        val = ctypes.c_int(1 if paused else 0)
        self._libs.mpv.mpv_set_property(
            self._mpv_h, b"pause", MPV_FORMAT_FLAG, ctypes.byref(val)
        )

    def toggle_pause(self) -> bool:
        new_state = not self.get_pause()
        self.set_pause(new_state)
        return new_state

    def get_time_pos(self) -> float | None:
        if self._destroyed or self._mpv_h is None:
            return None
        val = ctypes.c_double(0.0)
        rc = self._libs.mpv.mpv_get_property(
            self._mpv_h, b"time-pos", MPV_FORMAT_DOUBLE, ctypes.byref(val)
        )
        if rc < 0 or not math.isfinite(val.value):
            return None
        return max(0.0, float(val.value))

    def get_duration(self) -> float:
        if self._destroyed or self._mpv_h is None:
            return 0.0
        val = ctypes.c_double(0.0)
        rc = self._libs.mpv.mpv_get_property(
            self._mpv_h, b"duration", MPV_FORMAT_DOUBLE, ctypes.byref(val)
        )
        if rc < 0 or not math.isfinite(val.value) or val.value <= 0.0:
            return 0.0
        return float(val.value)

    def seek_absolute(self, sec: float, fast: bool = False) -> None:
        if not math.isfinite(sec):
            return
        target = max(0.0, float(sec))
        mode = "absolute+keyframes" if fast else "absolute+exact"
        self._command_async(["seek", f"{target:.3f}", mode])

    def seek_relative(self, delta: float) -> None:
        if not math.isfinite(delta):
            return
        self._command_async(["seek", f"{float(delta):.3f}", "relative+exact"])

    def get_volume(self) -> float:
        if self._destroyed or self._mpv_h is None:
            return 100.0
        val = ctypes.c_double(100.0)
        rc = self._libs.mpv.mpv_get_property(
            self._mpv_h, b"volume", MPV_FORMAT_DOUBLE, ctypes.byref(val)
        )
        return float(val.value) if rc >= 0 else 100.0

    def set_volume(self, vol: float) -> None:
        if self._destroyed or self._mpv_h is None:
            return
        clamped = max(0.0, min(130.0, float(vol)))
        val = ctypes.c_double(clamped)
        self._libs.mpv.mpv_set_property(
            self._mpv_h, b"volume", MPV_FORMAT_DOUBLE, ctypes.byref(val)
        )

    def get_mute(self) -> bool:
        if self._destroyed or self._mpv_h is None:
            return False
        val = ctypes.c_int(0)
        rc = self._libs.mpv.mpv_get_property(
            self._mpv_h, b"mute", MPV_FORMAT_FLAG, ctypes.byref(val)
        )
        return rc >= 0 and bool(val.value)

    def set_mute(self, muted: bool) -> None:
        if self._destroyed or self._mpv_h is None:
            return
        val = ctypes.c_int(1 if muted else 0)
        self._libs.mpv.mpv_set_property(
            self._mpv_h, b"mute", MPV_FORMAT_FLAG, ctypes.byref(val)
        )

    def toggle_mute(self) -> bool:
        new_state = not self.get_mute()
        self.set_mute(new_state)
        return new_state

    def get_tracks(self) -> list[dict[str, Any]]:
        raw = self._get_prop_str("track-list")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return data if isinstance(data, list) else []

    def get_aid(self) -> int | str | None:
        raw = self._get_prop_str("aid")
        if raw is None:
            return None
        return int(raw) if raw.isdigit() else raw

    def set_aid(self, track_id: int | str) -> None:
        self._set_prop_str("aid", str(track_id))

    def get_sid(self) -> int | str | None:
        raw = self._get_prop_str("sid")
        if raw is None:
            return None
        return int(raw) if raw.isdigit() else raw

    def set_sid(self, track_id: int | str) -> None:
        self._set_prop_str("sid", str(track_id))

    def get_fsr_mode(self) -> str:
        return self._fsr_mode

    def set_fsr_mode(self, mode: str) -> None:
        if self._destroyed or self._mpv_h is None:
            return
        prev_mode = self._fsr_mode
        norm_mode = str(mode or "off").strip().lower()
        shader_name = FSR_SHADER_FILES.get(norm_mode)
        shader_path = (SHADERS_DIR / shader_name) if shader_name else None
        if shader_path is not None and shader_path.is_file():
            self._set_prop_str("glsl-shaders", str(shader_path))
            self._fsr_mode = norm_mode
        else:
            self._set_prop_str("glsl-shaders", "")
            self._fsr_mode = "off"

        if self._fsr_mode != prev_mode and self.get_pause():
            pos = self.get_time_pos()
            if pos is not None:
                self.seek_absolute(pos, fast=False)
