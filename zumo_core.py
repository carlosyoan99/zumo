"""Backend de Zumo: análisis de enlaces, formatos, descargas y actualización de yt-dlp.

Este módulo no depende de GTK: se puede probar y usar desde Python directamente.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yt_dlp
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadCancelled

APP_NAME = "Zumo"
APP_VERSION = "0.9.1"
APP_ID = "com.carlosyoan.Zumo"

DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "zumo"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "zumo"
CONFIG_FILE = CONFIG_DIR / "config.json"
PYLIBS_DIR = DATA_DIR / "pylibs"
DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "Video"
DEFAULT_DOWNLOAD_AUDIO_DIR = Path.home() / "Downloads" / "Audio"

OUTTMPL_SINGLE = "%(title).120B [%(id)s].%(ext)s"
OUTTMPL_PLAYLIST = "%(playlist_title).80B/%(playlist_index)02d - %(title).90B [%(id)s].%(ext)s"

MODES: list[tuple[str, str]] = [
    ("video", "Vídeo + audio"),
    ("audio", "Solo audio"),
    ("video_only", "Solo vídeo"),
]

QUALITY_TIERS: list[tuple[int, str]] = [
    (2160, "2160p (4K)"),
    (1440, "1440p (2K)"),
    (1080, "1080p (Full HD)"),
    (720, "720p (HD)"),
    (480, "480p"),
    (360, "360p"),
    (240, "240p"),
    (144, "144p"),
]

VIDEO_CONTAINERS: list[tuple[str, str]] = [
    ("mp4", "MP4 (recomendado)"),
    ("mkv", "MKV (máxima compatibilidad)"),
]


@dataclass(frozen=True)
class AudioFormat:
    id: str
    label: str
    codec: str
    quality: str


AUDIO_FORMATS: list[AudioFormat] = [
    AudioFormat("mp3_192", "MP3 · 192 kbps (recomendado)", "mp3", "192"),
    AudioFormat("mp3_320", "MP3 · 320 kbps", "mp3", "320"),
    AudioFormat("m4a", "M4A · AAC original", "m4a", "0"),
    AudioFormat("opus", "Opus · audio original", "opus", "0"),
    AudioFormat("flac", "FLAC · sin pérdida", "flac", "0"),
]
AUDIO_FORMATS_BY_ID = {a.id: a for a in AUDIO_FORMATS}


# --------------------------------------------------------------------------- #
# Errores y utilidades
# --------------------------------------------------------------------------- #

class UserFacingError(Exception):
    """Error con un mensaje pensado para mostrarse tal cual al usuario."""


def normalize_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        raise UserFacingError("Pega primero el enlace de un vídeo o una playlist.")
    if "://" not in url:
        url = "https://" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserFacingError("El enlace no es válido: debe empezar por http:// o https://.")
    return url


def human_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def human_size(num: float | None) -> str:
    if not num or num <= 0:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}".replace(".", ",")
        value /= 1024
    return f"{value:.1f} TB"


def human_speed(speed: float | None) -> str:
    if not speed or speed <= 0:
        return ""
    value = float(speed)
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < 1024 or unit == "GB/s":
            if unit == "B/s":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}".replace(".", ",")
        value /= 1024
    return f"{value:.1f} GB/s"


def _parse_rate_limit(value: str) -> float | None:
    """Acepta valores como 2M, 500K, 1.5M; devuelve bytes/s o None."""
    raw = (value or "").strip().upper().replace("B/S", "").replace("BPS", "").replace(" ", "")
    if not raw:
        return None
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)([KMGT]?)$", raw)
    if not m:
        return None
    n = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[unit]
    return n * mult


def sanitize_filename_template(value: str) -> str:
    """Permite plantillas yt-dlp seguras (sin rutas absolutas ni traversal)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    # Normalizar separadores y bloquear rutas.
    if raw.startswith(("/", "~")):
        raise UserFacingError("La plantilla de nombre no debe ser una ruta absoluta.")
    parts = [p for p in re.split(r"[\\/]+", raw) if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise UserFacingError("La plantilla de nombre no puede contener '..'.")
    safe = "/".join(parts)
    # evitar caracteres nulos u otros raros
    if "\x00" in safe:
        raise UserFacingError("La plantilla de nombre no es válida.")
    return safe


def human_eta(eta: float | None) -> str:
    if eta is None or eta < 0:
        return ""
    total = int(round(eta))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- #
# Configuración
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG: dict[str, Any] = {
    "download_dir": str(DEFAULT_DOWNLOAD_DIR),
    "download_dir_video": str(DEFAULT_DOWNLOAD_DIR),
    "download_dir_audio": str(DEFAULT_DOWNLOAD_AUDIO_DIR),
    "embed_metadata": True,
    "subtitles": False,
    "mode": "video",
    "cookies_browser": "",
    "cookies_file": "",
    "max_parallel": 2,
    "notify_done": True,
    "open_folder_done": False,
    "last_quality": "best",
    "last_video_container": "mp4",
    "last_audio_format": "mp3_192",
    "window_width": 760,
    "window_height": 720,
    "speed_limit": "",
    "filename_template": "",
    "history": [],
    "downloaded_urls": [],
    "pending_queue": [],
}

COOKIE_BROWSERS: list[tuple[str, str]] = [
    ("", "Ninguna (predeterminado)"),
    ("firefox", "Firefox"),
    ("chromium", "Chromium"),
    ("chrome", "Google Chrome"),
    ("brave", "Brave"),
    ("edge", "Microsoft Edge"),
    ("opera", "Opera"),
    ("vivaldi", "Vivaldi"),
]
COOKIE_BROWSER_IDS = {value for value, _ in COOKIE_BROWSERS}


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, default in DEFAULT_CONFIG.items():
                if key in data and isinstance(data[key], type(default)):
                    cfg[key] = data[key]
    except Exception:
        pass
    if cfg["mode"] not in {m for m, _ in MODES}:
        cfg["mode"] = "video"
    if cfg.get("cookies_browser") not in COOKIE_BROWSER_IDS:
        cfg["cookies_browser"] = ""
    if not isinstance(cfg.get("cookies_file"), str):
        cfg["cookies_file"] = ""
    cfg["max_parallel"] = max(1, min(6, int(cfg.get("max_parallel", 2) or 2)))
    # compat: si no hay carpetas separadas, usar la general
    if not cfg.get("download_dir_video"):
        cfg["download_dir_video"] = cfg.get("download_dir", str(DEFAULT_DOWNLOAD_DIR))
    if not cfg.get("download_dir_audio"):
        cfg["download_dir_audio"] = str(DEFAULT_DOWNLOAD_AUDIO_DIR)
    for k in ("window_width","window_height"):
        try: cfg[k] = int(cfg.get(k, DEFAULT_CONFIG[k]))
        except Exception: cfg[k] = DEFAULT_CONFIG[k]
    cfg["window_width"] = max(400, min(2000, cfg["window_width"]))
    cfg["window_height"] = max(460, min(2000, cfg["window_height"]))
    if not isinstance(cfg.get("speed_limit"), str): cfg["speed_limit"] = ""
    if not isinstance(cfg.get("filename_template"), str): cfg["filename_template"] = ""
    if not isinstance(cfg.get("history"), list): cfg["history"] = []
    cfg["history"] = [h for h in cfg["history"] if isinstance(h, dict)][-30:]
    if not isinstance(cfg.get("downloaded_urls"), list):
        cfg["downloaded_urls"] = []
    cfg["downloaded_urls"] = [u for u in cfg["downloaded_urls"] if isinstance(u, str)][-500:]
    if not isinstance(cfg.get("pending_queue"), list):
        cfg["pending_queue"] = []
    cfg["pending_queue"] = [x for x in cfg["pending_queue"] if isinstance(x, dict)][-200:]
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_FILE)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Análisis de enlaces
# --------------------------------------------------------------------------- #

@dataclass
class MediaInfo:
    url: str
    title: str
    uploader: str = ""
    duration: float | None = None
    thumbnail_url: str | None = None
    is_playlist: bool = False
    playlist_count: int | None = None
    max_height: int | None = None
    heights: list[int] = field(default_factory=list)
    extractor: str = ""
    single_url: str = ""

    @property
    def effective_single_url(self) -> str:
        return self.single_url or self.url

    @property
    def subtitle_line(self) -> str:
        parts: list[str] = []
        if self.is_playlist:
            count = self.playlist_count or 1
            parts.append(f"Playlist · {count} vídeo" + ("" if count == 1 else "s"))
        if self.uploader:
            parts.append(self.uploader)
        duration = human_duration(self.duration)
        if duration:
            parts.append(duration)
        return "  ·  ".join(parts)


class _SilentLogger:
    def debug(self, msg: str) -> None: ...
    def info(self, msg: str) -> None: ...
    def warning(self, msg: str) -> None: ...
    def error(self, msg: str) -> None: ...


def _analysis_opts(cookies_browser: str = "", cookies_file: str = "") -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extract_flat": "in_playlist",
        "socket_timeout": 25,
        "retries": 3,
        "logger": _SilentLogger(),
    }
    if cookies_file:
        opts["cookiefile"] = cookies_file
    elif cookies_browser:
        opts["cookiesfrombrowser"] = (cookies_browser,)
    return opts


def _heights_from_info(info: dict[str, Any] | None) -> list[int]:
    if not info:
        return []
    heights: set[int] = set()
    for fmt in info.get("formats") or []:
        try:
            h = int(fmt.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if h > 0 and fmt.get("vcodec") != "none":
            heights.add(h)
    if not heights:
        try:
            h = int(info.get("height") or 0)
            if h > 0:
                heights.add(h)
        except (TypeError, ValueError):
            pass
    return sorted(heights, reverse=True)


def _pick_thumbnail(info: dict[str, Any] | None) -> str | None:
    if not info:
        return None
    if info.get("thumbnail"):
        return info["thumbnail"]
    best: tuple[int, str] | None = None
    for thumb in info.get("thumbnails") or []:
        url = thumb.get("url")
        if not url:
            continue
        score = int(thumb.get("preference") or 0) * 10_000 + int(thumb.get("width") or 0)
        if best is None or score > best[0]:
            best = (score, url)
    return best[1] if best else None


def _entry_url(entry: dict[str, Any]) -> str | None:
    for key in ("webpage_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    ie = entry.get("ie_key")
    vid = entry.get("id")
    if ie == "Youtube" and vid:
        return f"https://www.youtube.com/watch?v={vid}"
    return None


def expand_playlist(url: str, cookies_browser: str = "", cookies_file: str = "") -> list[MediaInfo]:
    """Devuelve una entrada MediaInfo por cada vídeo de la playlist."""
    url = normalize_url(url)
    opts = _analysis_opts(cookies_browser, cookies_file)
    opts["noplaylist"] = False
    opts["extract_flat"] = "in_playlist"
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        message, detail = friendly_error(exc)
        raise UserFacingError(f"{message}\n\n{detail}" if detail else message) from exc
    if not info:
        raise UserFacingError("No se pudo leer la playlist.")
    entries = info.get("entries") if info.get("_type") in ("playlist", "multi_video") else [info]
    result: list[MediaInfo] = []
    total = len([e for e in (entries or []) if e])
    for i, entry in enumerate(entries or [], start=1):
        if not entry:
            continue
        entry_url = _entry_url(entry) or url
        result.append(MediaInfo(
            url=entry_url,
            title=entry.get("title") or f"Elemento {i}",
            uploader=entry.get("uploader") or entry.get("channel") or info.get("uploader") or "",
            duration=entry.get("duration"),
            thumbnail_url=_pick_thumbnail(entry) or _pick_thumbnail(info),
            is_playlist=False,
            playlist_count=total,
            extractor=entry.get("ie_key") or info.get("extractor_key") or "",
            single_url=entry_url,
        ))
    if not result:
        raise UserFacingError("La playlist no contiene vídeos descargables.")
    return result


def analyze(url: str, cookies_browser: str = "", cookies_file: str = "") -> MediaInfo:
    """Extrae la información del vídeo o playlist sin descargar nada."""
    url = normalize_url(url)
    try:
        with YoutubeDL(_analysis_opts(cookies_browser, cookies_file)) as ydl:
            probe = ydl.extract_info(url, download=False)
    except UserFacingError:
        raise
    except Exception as exc:  # errores de yt-dlp
        message, detail = friendly_error(exc)
        raise UserFacingError(f"{message}\n\n{detail}" if detail else message) from exc

    if not probe:
        raise UserFacingError("No se encontró ningún vídeo en ese enlace.")

    if probe.get("_type") in ("playlist", "multi_video"):
        entries = [e for e in (probe.get("entries") or []) if e]
        if not entries:
            raise UserFacingError("La playlist no contiene vídeos accesibles.")
        first = entries[0]

        # Extraer el primer vídeo completo para conocer sus formatos reales.
        rep: dict[str, Any] | None = None
        try:
            opts = {**_analysis_opts(cookies_browser, cookies_file), "extract_flat": False, "playlist_items": "1"}
            with YoutubeDL(opts) as ydl2:
                first_info = ydl2.extract_info(url, download=False)
            if first_info:
                if first_info.get("_type") in ("playlist", "multi_video"):
                    sub = [e for e in (first_info.get("entries") or []) if e]
                    rep = sub[0] if sub else None
                else:
                    rep = first_info
        except Exception:
            rep = None

        single_url = (rep.get("webpage_url") if rep else None) or _entry_url(first) or url
        heights = _heights_from_info(rep)
        count = probe.get("playlist_count") or len(entries)
        return MediaInfo(
            url=url,
            title=probe.get("title") or first.get("title") or "Playlist",
            uploader=probe.get("uploader") or probe.get("channel") or first.get("uploader") or first.get("channel") or "",
            duration=None,
            thumbnail_url=_pick_thumbnail(probe) or _pick_thumbnail(rep),
            is_playlist=True,
            playlist_count=int(count),
            max_height=max(heights) if heights else None,
            heights=heights,
            extractor=probe.get("extractor_key") or "",
            single_url=single_url,
        )

    heights = _heights_from_info(probe)
    return MediaInfo(
        url=url,
        title=probe.get("title") or "Vídeo",
        uploader=probe.get("uploader") or probe.get("channel") or probe.get("creator") or "",
        duration=probe.get("duration"),
        thumbnail_url=_pick_thumbnail(probe),
        is_playlist=False,
        max_height=max(heights) if heights else None,
        heights=heights,
        extractor=probe.get("extractor_key") or "",
        single_url=probe.get("webpage_url") or url,
    )


# --------------------------------------------------------------------------- #
# Selección de formatos
# --------------------------------------------------------------------------- #

QUALITY_LABELS: dict[int, str] = {h: label for h, label in QUALITY_TIERS}


def quality_choices(heights: list[int] | None) -> list[tuple[str, str]]:
    """Pares (valor, etiqueta) para el selector de calidad.

    Solo se ofrecen las resoluciones que existen realmente para ese vídeo, de
    mayor a menor. Si se desconocen, queda únicamente «Mejor disponible».
    """
    choices: list[tuple[str, str]] = [("best", "Mejor disponible")]
    for height in sorted({int(h) for h in (heights or []) if h and int(h) > 0}, reverse=True):
        choices.append((str(height), QUALITY_LABELS.get(height, f"{height}p")))
    return choices


def container_choices(mode: str) -> list[tuple[str, str]]:
    if mode == "audio":
        return [(a.id, a.label) for a in AUDIO_FORMATS]
    return list(VIDEO_CONTAINERS)


def build_video_format(quality: str, container: str) -> str:
    """Selector de formato de yt-dlp para vídeo + audio."""
    if quality == "best":
        return "bv*+ba/b"
    height = int(quality)
    # En MP4 hasta 1080p preferimos H.264 + AAC (máxima compatibilidad).
    if container == "mp4" and height <= 1080:
        return (
            f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba/b[height<={height}]"
        )
    return f"bv*[height<={height}]+ba/b[height<={height}]"


def build_video_only_format(quality: str) -> str:
    """Selector de formato para vídeo sin audio."""
    if quality == "best":
        return "bv*"
    return f"bv*[height<={quality}]"


def summary_for(mode: str, quality: str, container: str) -> str:
    """Resumen corto de la descarga, p. ej. «MP4 · 1080p (Full HD)»."""
    if mode == "audio":
        audio = AUDIO_FORMATS_BY_ID.get(container, AUDIO_FORMATS[0])
        return audio.label.replace(" (recomendado)", "")
    if quality == "best":
        return "Mejor disponible"
    label = dict(QUALITY_TIERS).get(int(quality), f"{quality}p")
    return f"{container.upper()} · {label}"


# --------------------------------------------------------------------------- #
# Descargas
# --------------------------------------------------------------------------- #

@dataclass
class DownloadRequest:
    media: MediaInfo
    mode: str = "video"
    quality: str = "best"
    container: str = "mp4"
    download_dir: str = str(DEFAULT_DOWNLOAD_DIR)
    playlist: bool = False
    embed_metadata: bool = True
    subtitles: bool = False
    cookies_browser: str = ""
    cookies_file: str = ""
    speed_limit: str = ""
    filename_template: str = ""

    @property
    def summary(self) -> str:
        return summary_for(self.mode, self.quality, self.container)


@dataclass
class DownloadResult:
    paths: list[str] = field(default_factory=list)
    title: str = ""
    size: int = 0
    summary: str = ""


PP_PHASES: dict[str, str] = {
    "Merger": "Uniendo vídeo y audio…",
    "ExtractAudio": "Convirtiendo el audio…",
    "VideoRemuxer": "Convirtiendo el formato…",
    "VideoConvertor": "Convirtiendo el formato…",
    "ThumbnailsConvertor": "Preparando la miniatura…",
    "EmbedThumbnail": "Incrustando la miniatura…",
    "FFmpegEmbedThumbnail": "Incrustando la miniatura…",
    "EmbedSubtitle": "Incrustando los subtítulos…",
    "FFmpegEmbedSubtitle": "Incrustando los subtítulos…",
    "Metadata": "Añadiendo metadatos…",
    "FFmpegMetadata": "Añadiendo metadatos…",
    "MoveFiles": "Finalizando…",
    "ModifyChapters": "Procesando capítulos…",
    "SponsorBlock": "Procesando SponsorBlock…",
}


class _JobLogger:
    """Logger de yt-dlp que guarda los últimos avisos/errores para diagnóstico."""

    def __init__(self, job: "DownloadJob") -> None:
        self.job = job

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.job._remember_log(str(msg))

    def error(self, msg: str) -> None:
        self.job._remember_log(str(msg))


class DownloadJob:
    """Una descarga en segundo plano.

    Los eventos se emiten llamando a ``on_event(kind, payload)`` desde el hilo
    de trabajo; la interfaz se encarga de llevarlos al hilo principal.
    Tipos de evento: ``started``, ``progress``, ``phase``, ``done``,
    ``cancelled`` y ``error``.
    """

    def __init__(self, request: DownloadRequest, on_event: Callable[[str, dict[str, Any]], None]) -> None:
        self.request = request
        self.on_event = on_event
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._streams: dict[str, dict[str, int]] = {}
        self._log: deque[str] = deque(maxlen=12)
        self._thread: threading.Thread | None = None
        self._last_progress_emit = 0.0
        self._started_at = 0.0
        self._last_playlist_index: int | None = None

    # -- ciclo de vida ------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="zumo-download", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _remember_log(self, msg: str) -> None:
        clean = re.sub(r"\x1b\[[0-9;]*m", "", msg).strip()
        if clean:
            self._log.append(clean)

    def _emit(self, kind: str, **payload: Any) -> None:
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    # -- construcción de opciones -------------------------------------------
    def _target_url(self) -> str:
        req = self.request
        media = req.media
        if media.is_playlist:
            if req.playlist:
                return media.url
            return media.effective_single_url
        return media.url

    def _build_opts(self, download_dir: Path) -> dict[str, Any]:
        req = self.request
        playlist = bool(req.playlist and req.media.is_playlist)
        tmpl = OUTTMPL_PLAYLIST if playlist else OUTTMPL_SINGLE
        custom = sanitize_filename_template(str(getattr(req, "filename_template", "") or ""))
        if custom:
            # si no incluye extensión, la añadimos
            tmpl = custom if ".%(ext)s" in custom else (custom + ".%(ext)s")
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": _JobLogger(self),
            "paths": {"home": str(download_dir)},
            "outtmpl": {"default": tmpl},
            "noplaylist": not playlist,
            "continuedl": True,
            "retries": 5,
            "fragment_retries": 5,
            "socket_timeout": 30,
            "ignoreerrors": "only_download" if playlist else False,
            "progress_hooks": [self._progress_hook],
            "postprocessor_hooks": [self._pp_hook],
        }
        if playlist:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            opts["download_archive"] = str(DATA_DIR / "download-archive.txt")
        speed = str(getattr(req, "speed_limit", "") or "").strip()
        if speed:
            opts["ratelimit"] = _parse_rate_limit(speed)
        if req.cookies_file:
            opts["cookiefile"] = req.cookies_file
        elif req.cookies_browser:
            opts["cookiesfrombrowser"] = (req.cookies_browser,)

        postprocessors: list[dict[str, Any]] = []
        mode = req.mode

        if mode == "audio":
            audio = AUDIO_FORMATS_BY_ID.get(req.container, AUDIO_FORMATS[0])
            opts["format"] = "ba/b"
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio.codec,
                "preferredquality": audio.quality,
            })
            if req.embed_metadata:
                opts["writethumbnail"] = True
                postprocessors.append({"key": "EmbedThumbnail"})
                postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})

        elif mode == "video_only":
            opts["format"] = build_video_only_format(req.quality)
            opts["merge_output_format"] = req.container
            if req.embed_metadata:
                opts["writethumbnail"] = True
                postprocessors.append({"key": "EmbedThumbnail"})
                postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})

        else:  # "video": vídeo + audio
            opts["format"] = build_video_format(req.quality, req.container)
            opts["merge_output_format"] = req.container
            if req.subtitles:
                opts["writesubtitles"] = True
                opts["writeautomaticsub"] = True
                opts["subtitleslangs"] = ["es", "es-.*"]
                opts["subtitlesformat"] = "srt/vtt/best"
                postprocessors.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
            if req.embed_metadata:
                opts["writethumbnail"] = True
                postprocessors.append({"key": "EmbedThumbnail"})
                postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True})

        if postprocessors:
            opts["postprocessors"] = postprocessors
        return opts

    # -- hooks ---------------------------------------------------------------
    def _progress_payload(self, info: dict[str, Any], speed: float, eta: float | None) -> dict[str, Any]:
        label = "archivo"
        if info.get("acodec") == "none":
            label = "vídeo"
        elif info.get("vcodec") == "none":
            label = "audio"
        downloaded = sum(s["downloaded"] for s in self._streams.values())
        total = sum(s["total"] for s in self._streams.values())
        fraction: float | None = (downloaded / total) if total > 0 else None
        if fraction is not None:
            fraction = min(1.0, max(0.0, fraction))
        if (eta is None or eta <= 0) and speed and total > downloaded:
            eta = (total - downloaded) / speed
        phase = {"vídeo": "Descargando vídeo…", "audio": "Descargando audio…", "archivo": "Descargando…"}[label]
        playlist_index = info.get("playlist_index")
        playlist_count = info.get("n_entries") or info.get("playlist_count")
        # Algunos extractores dan n_entries=None
        try:
            playlist_index = int(playlist_index) if playlist_index is not None else None
        except Exception:
            playlist_index = None
        try:
            playlist_count = int(playlist_count) if playlist_count is not None else None
        except Exception:
            playlist_count = None
        return {
            "phase": phase,
            "label": label,
            "fraction": fraction,
            "percent": int(round((fraction or 0) * 100)),
            "speed": float(speed or 0),
            "eta": eta,
            "downloaded": downloaded,
            "total": total,
            "playlist_index": playlist_index,
            "playlist_count": playlist_count,
        }

    def _progress_hook(self, d: dict[str, Any]) -> None:
        if self._cancel.is_set():
            raise DownloadCancelled("Descarga cancelada por el usuario")
        status = d.get("status")
        info = d.get("info_dict") or {}
        key = str(info.get("format_id") or d.get("filename") or "archivo")
        # Si cambia el item de playlist, reiniciar contadores para el nuevo archivo.
        playlist_index = info.get("playlist_index")
        if playlist_index is not None:
            with self._lock:
                prev = getattr(self, "_last_playlist_index", None)
                if prev != playlist_index:
                    self._streams.clear()
                    self._last_playlist_index = playlist_index
        if status == "downloading":
            downloaded = int(d.get("downloaded_bytes") or 0)
            total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            with self._lock:
                prev = self._streams.get(key)
                if prev and prev["total"] and not total:
                    total = prev["total"]
                self._streams[key] = {"downloaded": downloaded, "total": max(total, downloaded)}
                payload = self._progress_payload(info, d.get("speed") or 0, d.get("eta"))
            now = time.monotonic()
            if now - self._last_progress_emit >= 0.12 or payload["fraction"] in (None, 1.0):
                self._last_progress_emit = now
                self._emit("progress", **payload)
        elif status == "finished":
            downloaded = int(d.get("downloaded_bytes") or 0)
            total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or downloaded)
            with self._lock:
                total = max(total, downloaded)
                self._streams[key] = {"downloaded": total, "total": total}
                payload = self._progress_payload(info, 0, None)
            self._emit("progress", **payload)

    def _pp_hook(self, d: dict[str, Any]) -> None:
        if d.get("status") != "started":
            return
        if self._cancel.is_set():
            raise DownloadCancelled("Descarga cancelada por el usuario")
        raw = str(d.get("postprocessor") or "")
        name = raw[:-2] if raw.endswith("PP") else raw
        phase = PP_PHASES.get(name, "Procesando…")
        self._emit("phase", phase=phase)

    # -- ejecución -----------------------------------------------------------
    def _run(self) -> None:
        self._started_at = time.monotonic()
        self._emit("started", phase="Preparando la descarga…")
        try:
            req = self.request
            download_dir = Path(req.download_dir).expanduser()
            download_dir.mkdir(parents=True, exist_ok=True)
            opts = self._build_opts(download_dir)
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self._target_url(), download=True)
            paths = _collect_paths(info)
            size = 0
            for path in paths:
                try:
                    size += os.path.getsize(path)
                except OSError:
                    pass
            title = self._result_title(info) or req.media.title
            warnings = [l for l in self._log if "ERROR" in l.upper() or "error" in l.lower()]
            self._emit(
                "done",
                paths=paths,
                title=title,
                size=size,
                summary=req.summary,
                elapsed=time.monotonic() - self._started_at,
                warnings=warnings[:5],
            )
        except DownloadCancelled:
            self._emit("cancelled")
        except Exception as exc:
            message, detail = friendly_error(exc)
            if self._log:
                extra = "\n".join(self._log)[-600:]
                if extra and extra not in detail:
                    detail = (detail + "\n" + extra).strip()[-900:]
            self._emit("error", message=message, detail=detail)

    def _result_title(self, info: dict[str, Any] | None) -> str:
        if not info:
            return ""
        if info.get("_type") in ("playlist", "multi_video"):
            return str(info.get("title") or "")
        return str(info.get("title") or "")


def _collect_paths(info: dict[str, Any] | None) -> list[str]:
    if not info:
        return []
    paths: list[str] = []

    def add(path: Any) -> None:
        if isinstance(path, str) and path and os.path.isfile(path) and path not in paths:
            paths.append(path)

    entries = info.get("entries") if info.get("_type") in ("playlist", "multi_video") else [info]
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        downloaded = entry.get("requested_downloads") or []
        for item in downloaded:
            if isinstance(item, dict):
                add(item.get("filepath"))
                add(item.get("_filename"))
        add(entry.get("filepath"))
        add(entry.get("_filename"))
    return paths


# --------------------------------------------------------------------------- #
# Mensajes de error amigables
# --------------------------------------------------------------------------- #

_ERROR_HINTS: list[tuple[str, str]] = [
    (r"Unsupported URL|is not a valid URL|no suitable extractor|Unable to extract",
     "La URL no es válida o esta web no está soportada."),
    (r"Private video|This video is private|is private",
     "El vídeo es privado."),
    (r"not a bot|Sign in to confirm|Use --cookies|login required|Please log in|requires authentication|"
     r"members-only|Join this channel|This video requires payment|Premium",
     "La plataforma pide iniciar sesión o una verificación anti-bots. Prueba a actualizar yt-dlp; "
     "si sigue igual, este vídeo puede requerir cookies del navegador."),
    (r"age|inappropriate for some users|confirm your age",
     "El vídeo tiene restricción de edad y requiere iniciar sesión."),
    (r"Video unavailable|This video is unavailable|has been removed|no longer available|"
     r"account associated with this video has been terminated|This video is not available",
     "El vídeo no está disponible (puede haber sido eliminado o restringido)."),
    (r"Requested format is not available|No video formats found|There is no video",
     "No hay ningún formato disponible con las opciones elegidas."),
    (r"Postprocessing: Conversion failed!|Postprocessing.*Conversion failed|ERROR: Postprocessing",
     "Falló el postprocesado (conversión/mezcla con ffmpeg). Prueba otro formato (ej. MKV), desactiva metadatos/miniatura o actualiza yt-dlp."),
    (r"ffmpeg.*(not found|not installed|not available)|ffprobe.*not found|"
     r"Postprocessing: ffmpeg|You have requested merging",
     "Falta ffmpeg o no se pudo ejecutar (es necesario para unir o convertir)."),
    (r"live event will begin|Premieres in|This live event|is live",
     "El directo o estreno aún no ha comenzado."),
    (r"No space left|disk full|Disk quota",
     "No hay espacio suficiente en el disco."),
    (r"Unable to download webpage|Failed to resolve|getaddrinfo|Connection (refused|reset|aborted)|"
     r"timed out|Network is unreachable|Temporary failure|Name or service not known|SSL|EOF occurred",
     "No se pudo conectar con el servidor. Revisa tu conexión a internet e inténtalo de nuevo."),
    (r"Cannot parse localized time text|unavailable videos are hidden",
     "yt-dlp no pudo interpretar una respuesta de la plataforma (puede ser por idioma/región o por un cambio en YouTube). Actualiza yt-dlp e inténtalo de nuevo."),
    (r"HTTP Error 4\d\d|HTTP Error 5\d\d",
     "El servidor rechazó la petición (puede requerir iniciar sesión o haber cambiado)."),
]


def friendly_error(exc: BaseException | str) -> tuple[str, str]:
    """Devuelve (mensaje amigable, detalle técnico)."""
    raw = re.sub(r"\x1b\[[0-9;]*m", "", str(exc) or exc.__class__.__name__).strip()
    detail = re.sub(r"^ERROR:\s*", "", raw).strip()
    for pattern, message in _ERROR_HINTS:
        if re.search(pattern, detail, re.IGNORECASE):
            return message, detail
    return "Ha ocurrido un error inesperado.", detail


# --------------------------------------------------------------------------- #
# Comprobaciones del sistema
# --------------------------------------------------------------------------- #

def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg"))


def current_ytdlp_version() -> str:
    return yt_dlp.version.__version__


# --------------------------------------------------------------------------- #
# Actualización de yt-dlp
# --------------------------------------------------------------------------- #

def parse_version(version: str) -> tuple[int, ...]:
    parts = [int(x) for x in re.findall(r"\d+", version or "")]
    return tuple(parts) if parts else (0,)


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    size = max(len(a), len(b))
    a += (0,) * (size - len(a))
    b += (0,) * (size - len(b))
    return a > b


def fetch_latest_version(timeout: float = 12.0) -> str | None:
    """Consulta la última versión publicada de yt-dlp (GitHub y, si falla, PyPI)."""
    sources: list[tuple[str, Callable[[dict[str, Any]], str | None]]] = [
        ("https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest",
         lambda d: str(d.get("tag_name") or "").lstrip("v") or None),
        ("https://pypi.org/pypi/yt-dlp/json",
         lambda d: str((d.get("info") or {}).get("version") or "") or None),
    ]
    for url, parser in sources:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"Zumo/{APP_VERSION} (comprobación de versiones)",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(3_000_000)
            data = json.loads(body.decode("utf-8", "replace"))
            version = parser(data)
            if version and re.search(r"\d", version):
                return version
        except Exception:
            continue
    return None


def check_ytdlp_update(timeout: float = 12.0) -> tuple[str, str | None, bool]:
    """Devuelve (versión_actual, última_versión, hay_actualización)."""
    current = current_ytdlp_version()
    latest = fetch_latest_version(timeout=timeout)
    return current, latest, bool(latest and is_newer(latest, current))


def _private_python_env(extra_path: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    parts: list[str] = []
    if extra_path is not None:
        parts.append(str(extra_path))
    parts.append(str(PYLIBS_DIR))
    existing = env.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def update_ytdlp_via_pip() -> tuple[bool, str]:
    """Instala la última versión de yt-dlp en el directorio privado de Zumo.

    No necesita sudo ni toca el yt-dlp del sistema. Devuelve (ok, versión o error).
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    staging = DATA_DIR / f"pylibs.new-{stamp}"
    backup = DATA_DIR / f"pylibs.old-{stamp}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    cmd = [
        sys.executable, "-m", "pip", "install",
        "--disable-pip-version-check", "--no-input", "--no-warn-script-location",
        "--upgrade", "--target", str(staging), "yt-dlp[default]",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return False, f"No se pudo ejecutar pip: {exc}"
    if proc.returncode != 0:
        shutil.rmtree(staging, ignore_errors=True)
        output = (proc.stderr or proc.stdout or "").strip()
        tail = "\n".join(output.splitlines()[-8:])
        return False, f"pip ha fallado (código {proc.returncode}).\n{tail}"
    try:
        check = subprocess.run(
            [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
            env=_private_python_env(staging), capture_output=True, text=True, timeout=90,
            cwd=str(DATA_DIR),
        )
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return False, f"No se pudo verificar la instalación: {exc}"
    verified = ""
    if check.returncode == 0 and check.stdout.strip():
        verified = check.stdout.strip().splitlines()[-1].strip()
    if not verified:
        shutil.rmtree(staging, ignore_errors=True)
        detail = (check.stderr or check.stdout or "").strip()[-500:]
        return False, f"La instalación nueva no se pudo verificar.\n{detail}"
    try:
        shutil.rmtree(backup, ignore_errors=True)
        if PYLIBS_DIR.exists():
            PYLIBS_DIR.rename(backup)
        staging.rename(PYLIBS_DIR)
        shutil.rmtree(backup, ignore_errors=True)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return False, f"No se pudo activar la nueva versión: {exc}"
    return True, verified
