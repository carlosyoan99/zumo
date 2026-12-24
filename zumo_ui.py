"""Interfaz gráfica de Zumo (GTK 4 + libadwaita)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from zumo_core import (  # noqa: E402
    APP_ID,
    APP_NAME,
    APP_VERSION,
    AUDIO_FORMATS,
    AUDIO_FORMATS_BY_ID,
    DEFAULT_DOWNLOAD_DIR,
    MODES,
    DownloadJob,
    DownloadRequest,
    MediaInfo,
    UserFacingError,
    analyze,
    check_ytdlp_update,
    container_choices,
    current_ytdlp_version,
    friendly_error,
    have_ffmpeg,
    human_duration,
    human_eta,
    human_size,
    human_speed,
    load_config,
    normalize_url,
    quality_choices,
    save_config,
    summary_for,
    update_ytdlp_via_pip,
    COOKIE_BROWSERS,
    DEFAULT_CONFIG,
    expand_playlist,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICON_PATH = ASSETS_DIR / f"{APP_ID}.svg"

CSS = """
.url-card {
  padding: 6px;
  border-radius: 16px;
}
entry.url-entry {
  background: transparent;
  box-shadow: none;
  border: none;
  padding-left: 8px;
  font-size: 1.02rem;
}
.thumb {
  border-radius: 10px;
  background-color: alpha(@window_fg_color, 0.08);
}
.duration-badge {
  background-color: rgba(0, 0, 0, 0.74);
  color: #ffffff;
  font-size: 0.78rem;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 6px;
  margin: 6px;
}
.summary-card {
  padding: 12px;
  border-radius: 16px;
}
.progress-card {
  padding: 16px;
  border-radius: 16px;
}
.percent-label {
  font-size: 1.3rem;
  font-weight: 800;
}
.icon-ok {
  color: @success_color;
}
.icon-error {
  color: @error_color;
}
.icon-dim {
  color: alpha(@window_fg_color, 0.55);
}
.hint-line {
  font-size: 0.92rem;
}
.download-button {
  padding: 11px 18px;
  font-weight: 700;
  font-size: 1.02rem;
}
.mode-box {
  padding: 10px;
}
.option-label {
  font-weight: 700;
}
"""


@dataclass
class HistoryEntry:
    title: str
    path: str
    summary: str
    size: int
    url: str = ""
    status: str = "done"  # done/error
    error: str = "" 


@dataclass
class QueueItem:
    request: DownloadRequest
    job: DownloadJob | None = None
    status: str = "pending"  # pending/running/done/error/cancelled
    row: Adw.ActionRow | None = None
    status_label: Gtk.Label | None = None
    title: str = ""
    subtitle: str = ""
    paths: list[str] = field(default_factory=list)


def _pretty_path(path: str | Path) -> str:
    try:
        p = Path(path).expanduser()
        home = Path.home()
        rel = p.relative_to(home)
        return "~" if str(rel) == "." else f"~/{rel}"
    except Exception:
        return str(path)


def _spawn_quiet(argv: list[str]) -> None:
    """Lanza un proceso sin bloquear y sin dejar zombies."""
    try:
        Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
        return
    except Exception:
        pass
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # evitar zombie: recoger estado cuando termine
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, proc.pid, lambda _pid, _status: None)
    except Exception:
        pass


def _open_uri(uri: str) -> None:
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except Exception:
        _spawn_quiet(["xdg-open", uri])


class ZumoWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title=APP_NAME)
        self.cfg: dict[str, Any] = load_config()
        w = int(self.cfg.get("window_width", 760) or 760)
        h = int(self.cfg.get("window_height", 720) or 720)
        self.set_default_size(w, h)
        self.set_size_request(400, 460)
        self.connect("close-request", self._on_close_request)
        self.media: MediaInfo | None = None
        self.job: DownloadJob | None = None
        self.active_item: QueueItem | None = None
        self.queue_items: list[QueueItem] = []
        self._analyzing = False
        self._setting_widgets = False
        self._pulse_id: int | None = None
        self._progress_state = "hidden"
        self._last_paths: list[str] = []
        self._thumb_seq = 0
        self._analysis_seq = 0
        self._update_checking = False
        self._update_latest: str | None = None
        self._update_dialog: Adw.Dialog | None = None
        self._update_running = False
        self._history: list[HistoryEntry] = []
        self._history_rows: list[Gtk.Widget] = []
        self._max_parallel = int(self.cfg.get("max_parallel", 2) or 2)
        if self._max_parallel < 1: self._max_parallel = 1
        if self._max_parallel > 6: self._max_parallel = 6
        self._cookie_opts = list(COOKIE_BROWSERS)
        self._parallel_opts = [("1","1 (una a la vez)"),("2","2"),("3","3"),("4","4")]
        self._pref_folder_row = None

        self._mode = self.cfg.get("mode", "video")
        if self._mode not in {m for m, _ in MODES}:
            self._mode = "video"
        self._quality_opts: list[tuple[str, str]] = [("best", "Mejor disponible")]
        self._format_opts: list[tuple[str, str]] = list(container_choices(self._mode))

        self._install_css()
        self._build_actions()
        self._build_ui()
        self._apply_mode_visibility()
        self._set_progress_state("hidden")
        self._update_folder_row()
        self._load_history()
        self._restore_pending_queue()

        self._setup_shortcuts()
        self._setup_drop_target()
        self.connect("map", self._on_map)

    # ------------------------------------------------------------------ #
    # Construcción de la interfaz
    # ------------------------------------------------------------------ #
    def _install_css(self) -> None:
        provider = Gtk.CssProvider()
        try:
            provider.load_from_data(CSS.encode("utf-8"))
        except Exception:
            provider.load_from_data(CSS, -1)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        self.insert_action_group("win", group)

        def add(name: str, callback: Any) -> None:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_: callback())
            group.add_action(action)

        add("preferences", self._show_preferences)
        add("check-updates", lambda: self._check_updates_async(announce=True))
        add("open-folder", self._on_open_download_folder)
        add("quick-add", self._on_quick_add)
        add("clear-downloaded", self._clear_downloaded_urls)
        add("export-config", self._on_export_config)
        add("import-config", self._on_import_config)
        add("about", self._on_about)

    def _build_ui(self) -> None:
        header = Adw.HeaderBar()
        title = Adw.WindowTitle(title=APP_NAME, subtitle="Descargador de vídeo y audio")
        header.set_title_widget(title)

        menu = Gio.Menu()
        section1 = Gio.Menu()
        section1.append("Configuración", "win.preferences")
        section1.append("Agregar varias URLs…", "win.quick-add")
        section1.append("Buscar actualización de yt-dlp", "win.check-updates")
        section1.append("Acerca de Zumo", "win.about")
        menu.append_section(None, section1)
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True)
        menu_btn.set_tooltip_text("Menú principal")
        header.pack_end(menu_btn)

        self.toolbar = Adw.ToolbarView()
        self.toolbar.add_top_bar(header)

        self.banner = Adw.Banner(revealed=False)
        self.banner.connect("button-clicked", lambda *_: self._start_update())
        self.toolbar.add_top_bar(self.banner)

        self.ffmpeg_banner = Adw.Banner(
            revealed=False,
            title="ffmpeg no está instalado: no se podrán unir vídeo y audio ni convertir formatos.",
        )
        self.toolbar.add_top_bar(self.ffmpeg_banner)

        self.toast_overlay = Adw.ToastOverlay()
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        self.main_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            margin_top=18,
            margin_bottom=36,
            margin_start=18,
            margin_end=18,
        )
        clamp = Adw.Clamp(maximum_size=660, tightening_threshold=520, child=self.main_box)
        scrolled.set_child(clamp)
        self.toast_overlay.set_child(scrolled)
        self.toolbar.set_content(self.toast_overlay)
        self.set_content(self.toolbar)

        self.main_box.append(self._build_url_card())
        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=160,
            hhomogeneous=False,
            vhomogeneous=False,
        )
        self.stack.add_named(self._build_empty_page(), "empty")
        self.stack.add_named(self._build_result_page(), "result")
        self.stack.set_visible_child_name("empty")
        self.main_box.append(self.stack)

        self.history_group = Adw.PreferencesGroup(
            title="Historial de descargas", visible=False, margin_top=2
        )
        clear_hist = Gtk.Button(label="Limpiar", valign=Gtk.Align.CENTER)
        clear_hist.add_css_class("flat")
        clear_hist.connect("clicked", lambda *_: self._clear_recent_history())
        self.history_group.set_header_suffix(clear_hist)
        self.main_box.append(self.history_group)

    def _build_url_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        card.add_css_class("card")
        card.add_css_class("url-card")

        self.url_entry = Gtk.Entry(
            hexpand=True,
            placeholder_text="Pega el enlace del vídeo o de la playlist",
            has_frame=False,
            valign=Gtk.Align.CENTER,
        )
        self.url_entry.add_css_class("url-entry")
        self.url_entry.connect("activate", lambda *_: self._on_analyze_clicked())
        self.url_entry.connect("changed", self._on_url_changed)
        self.url_entry.connect("icon-press", self._on_entry_icon_press)
        card.append(self.url_entry)

        self.paste_btn = Gtk.Button(
            icon_name="edit-paste-symbolic",
            tooltip_text="Pegar desde el portapapeles",
            valign=Gtk.Align.CENTER,
        )
        self.paste_btn.add_css_class("flat")
        self.paste_btn.connect("clicked", self._on_paste_clicked)
        card.append(self.paste_btn)

        self.analyze_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self.analyze_btn.add_css_class("suggested-action")
        self.analyze_btn.set_tooltip_text("Analizar el enlace (Intro)")
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.analyze_spinner = Adw.Spinner(width_request=16, height_request=16, visible=False)
        self.analyze_label = Gtk.Label(label="Analizar")
        box.append(self.analyze_spinner)
        box.append(self.analyze_label)
        self.analyze_btn.set_child(box)
        self.analyze_btn.connect("clicked", lambda *_: self._on_analyze_clicked())
        card.append(self.analyze_btn)
        return card

    def _build_empty_page(self) -> Gtk.Widget:
        page = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            halign=Gtk.Align.CENTER,
            margin_top=28,
            margin_bottom=28,
        )
        icon_stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            halign=Gtk.Align.CENTER,
            width_request=112,
            height_request=112,
        )
        if ICON_PATH.exists():
            self.empty_icon = Gtk.Image.new_from_file(str(ICON_PATH))
            self.empty_icon.set_pixel_size(104)
        else:
            self.empty_icon = Gtk.Image.new_from_icon_name(APP_ID)
            self.empty_icon.set_pixel_size(96)
        icon_stack.add_named(self.empty_icon, "icon")
        spinner_holder = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spinner_holder.append(Adw.Spinner(width_request=44, height_request=44))
        icon_stack.add_named(spinner_holder, "loading")
        icon_stack.set_visible_child_name("icon")
        self.empty_icon_stack = icon_stack
        page.append(icon_stack)

        self.empty_title = Gtk.Label(label="¿Qué quieres descargar?")
        self.empty_title.add_css_class("title-2")
        self.empty_title.set_margin_top(4)
        page.append(self.empty_title)

        self.empty_desc = Gtk.Label(
            label="Pega el enlace de un vídeo o una playlist.\nElige la calidad, el formato y si quieres solo el audio.",
            justify=Gtk.Justification.CENTER,
            wrap=True,
            max_width_chars=46,
        )
        self.empty_desc.add_css_class("dim-label")
        page.append(self.empty_desc)

        self.empty_hint = Gtk.Label(
            label="Vídeo en MP4 o MKV  ·  Audio en MP3, M4A, Opus o FLAC  ·  Playlists",
            justify=Gtk.Justification.CENTER,
            wrap=True,
            max_width_chars=50,
            margin_top=10,
        )
        self.empty_hint.add_css_class("dim-label")
        self.empty_hint.add_css_class("hint-line")
        page.append(self.empty_hint)
        return page

    def _build_result_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        # --- Tarjeta del vídeo ------------------------------------------- #
        summary_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        summary_card.add_css_class("card")
        summary_card.add_css_class("summary-card")

        self.thumb_overlay = Gtk.Overlay(valign=Gtk.Align.CENTER)
        self.thumb_pic = Gtk.Picture(
            width_request=176,
            height_request=99,
            content_fit=Gtk.ContentFit.COVER,
            can_shrink=True,
        )
        self.thumb_pic.add_css_class("thumb")
        self.thumb_overlay.set_child(self.thumb_pic)
        self.duration_badge = Gtk.Label(
            halign=Gtk.Align.END, valign=Gtk.Align.END, visible=False
        )
        self.duration_badge.add_css_class("duration-badge")
        self.thumb_overlay.add_overlay(self.duration_badge)
        summary_card.append(self.thumb_overlay)

        info_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        self.title_label = Gtk.Label(
            xalign=0.0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            lines=2,
            ellipsize=Pango.EllipsizeMode.END,
            max_width_chars=26,
            hexpand=True,
        )
        self.title_label.add_css_class("title-4")
        info_box.append(self.title_label)
        self.meta_label = Gtk.Label(
            xalign=0.0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            lines=2,
            ellipsize=Pango.EllipsizeMode.END,
            max_width_chars=30,
            hexpand=True,
        )
        self.meta_label.add_css_class("dim-label")
        info_box.append(self.meta_label)
        summary_card.append(info_box)
        page.append(summary_card)

        # --- Formato ------------------------------------------------------ #
        format_group = Adw.PreferencesGroup(title="Formato de descarga")

        mode_wrap = Gtk.Box(
            margin_top=10, margin_bottom=10, margin_start=10, margin_end=10, homogeneous=True
        )
        self.mode_group = Adw.ToggleGroup(homogeneous=True)
        for key, label in MODES:
            self.mode_group.add(Adw.Toggle(name=key, label=label))
        self.mode_group.set_active_name(self._mode)
        self.mode_group.connect("notify::active-name", self._on_mode_changed)
        mode_wrap.append(self.mode_group)
        format_group.add(mode_wrap)

        self.quality_row = Adw.ComboRow(title="Calidad")
        self.quality_row.set_model(Gtk.StringList.new([label for _, label in self._quality_opts]))
        self.quality_row.connect("notify::selected", self._on_quality_changed)
        format_group.add(self.quality_row)

        self.format_row = Adw.ComboRow(title="Formato")
        self.format_row.set_model(Gtk.StringList.new([label for _, label in self._format_opts]))
        self.format_row.connect("notify::selected", self._on_format_changed)
        format_group.add(self.format_row)

        self.playlist_row = Adw.SwitchRow(
            title="Descargar toda la playlist",
            subtitle="",
            visible=False,
        )
        self.playlist_row.connect("notify::active", lambda *_: None)
        format_group.add(self.playlist_row)
        page.append(format_group)

        # (Configuración movida al menú → Configuración)

        # --- Destino ------------------------------------------------------ #
        dest_group = Adw.PreferencesGroup(title="Guardar en")
        self.dir_row = Adw.ActionRow(title="Carpeta de descargas")
        self.dir_row.set_subtitle_selectable(False)
        self.dir_btn = Gtk.Button(label="Cambiar…", valign=Gtk.Align.CENTER)
        self.dir_btn.add_css_class("flat")
        self.dir_btn.connect("clicked", lambda *_: self._on_choose_folder())
        self.dir_row.add_suffix(self.dir_btn)
        self.dir_row.set_activatable_widget(self.dir_btn)
        dest_group.add(self.dir_row)
        page.append(dest_group)

        # --- Botón de descarga -------------------------------------------- #
        self.download_btn = Gtk.Button()
        self.download_btn.add_css_class("suggested-action")
        self.download_btn.add_css_class("download-button")
        dl_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        self.dl_spinner = Adw.Spinner(width_request=18, height_request=18, visible=False)
        self.dl_icon = Gtk.Image.new_from_icon_name("folder-download-symbolic")
        self.dl_label = Gtk.Label(label="Descargar")
        dl_box.append(self.dl_spinner)
        dl_box.append(self.dl_icon)
        dl_box.append(self.dl_label)
        self.download_btn.set_child(dl_box)
        self.download_btn.connect("clicked", lambda *_: self._on_download_clicked())
        page.append(self.download_btn)

        self.quick_add_btn = Gtk.Button(label="Agregar varias URLs a la cola…")
        self.quick_add_btn.add_css_class("flat")
        self.quick_add_btn.connect("clicked", lambda *_: self._on_quick_add())
        page.append(self.quick_add_btn)

        # --- Tarjeta de progreso / resultado ------------------------------ #
        self.progress_card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10, visible=False
        )
        self.progress_card.add_css_class("card")
        self.progress_card.add_css_class("progress-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.prog_state_stack = Gtk.Stack(
            halign=Gtk.Align.START,
            valign=Gtk.Align.CENTER,
            width_request=24,
            height_request=24,
            hhomogeneous=True,
            vhomogeneous=True,
        )
        self.prog_spinner = Adw.Spinner(width_request=22, height_request=22)
        self.prog_state_stack.add_named(self.prog_spinner, "spinner")
        self.prog_ok_icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
        self.prog_ok_icon.add_css_class("icon-ok")
        self.prog_state_stack.add_named(self.prog_ok_icon, "ok")
        self.prog_error_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        self.prog_error_icon.add_css_class("icon-error")
        self.prog_state_stack.add_named(self.prog_error_icon, "error")
        self.prog_stop_icon = Gtk.Image.new_from_icon_name("process-stop-symbolic")
        self.prog_stop_icon.add_css_class("icon-dim")
        self.prog_state_stack.add_named(self.prog_stop_icon, "stop")
        top_row.append(self.prog_state_stack)

        text_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER
        )
        self.prog_title = Gtk.Label(xalign=0.0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, lines=2)
        self.prog_title.add_css_class("heading")
        self.prog_phase = Gtk.Label(
            xalign=0.0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=44
        )
        self.prog_phase.add_css_class("dim-label")
        text_box.append(self.prog_title)
        text_box.append(self.prog_phase)
        top_row.append(text_box)

        self.cancel_btn = Gtk.Button(label="Cancelar", valign=Gtk.Align.CENTER)
        self.cancel_btn.add_css_class("flat")
        self.cancel_btn.connect("clicked", lambda *_: self._on_cancel_clicked())
        top_row.append(self.cancel_btn)
        self.progress_card.append(top_row)

        self.progress_bar = Gtk.ProgressBar(show_text=False, valign=Gtk.Align.CENTER)
        self.progress_card.append(self.progress_bar)

        stats_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.stats_left = Gtk.Label(xalign=0.0, hexpand=True)
        self.stats_left.add_css_class("percent-label")
        self.stats_right = Gtk.Label(xalign=1.0, valign=Gtk.Align.END)
        self.stats_right.add_css_class("dim-label")
        stats_row.append(self.stats_left)
        stats_row.append(self.stats_right)
        self.stats_row = stats_row
        self.progress_card.append(stats_row)

        self.prog_detail = Gtk.Label(
            xalign=0.0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=52,
            selectable=True,
        )
        self.prog_detail.add_css_class("dim-label")
        self.prog_detail.set_visible(False)
        self.progress_card.append(self.prog_detail)

        self.result_actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
            margin_top=2,
        )
        self.retry_btn = Gtk.Button(label="Reintentar")
        self.retry_btn.connect("clicked", lambda *_: self._on_download_clicked())
        self.open_file_btn = Gtk.Button(label="Abrir archivo")
        self.open_file_btn.connect("clicked", lambda *_: self._on_open_last_file())
        self.open_folder_btn = Gtk.Button(label="Abrir carpeta")
        self.open_folder_btn.add_css_class("suggested-action")
        self.open_folder_btn.connect("clicked", lambda *_: self._on_open_last_folder())
        self.result_actions.append(self.retry_btn)
        self.result_actions.append(self.open_file_btn)
        self.result_actions.append(self.open_folder_btn)
        self.progress_card.append(self.result_actions)
        page.append(self.progress_card)

        # --- Cola --------------------------------------------------------- #
        self.queue_group = Adw.PreferencesGroup(title="Cola de descargas", visible=False, margin_top=2)
        clear_btn = Gtk.Button(label="Limpiar completadas", valign=Gtk.Align.CENTER)
        clear_btn.add_css_class("flat")
        clear_btn.connect("clicked", lambda *_: self._clear_finished_queue())
        self.queue_group.set_header_suffix(clear_btn)
        self.queue_hint = Adw.ActionRow(title="No hay descargas en cola")
        self.queue_hint.add_css_class("dim-label")
        self.queue_group.add(self.queue_hint)
        page.append(self.queue_group)

        return page

    def _on_close_request(self, *_args: Any) -> bool:
        try:
            w = self.get_width()
            h = self.get_height()
            if w > 100 and h > 100:
                self.cfg["window_width"] = int(w)
                self.cfg["window_height"] = int(h)
                save_config(self.cfg)
        except Exception:
            pass
        # Guardar cola pendiente para poder reanudar luego.
        try:
            self._save_pending_queue()
        except Exception:
            pass
        # Cancelar trabajos activos para que no queden hilos bloqueando el cierre.
        try:
            self._stop_pulse()
        except Exception:
            pass
        for item in list(self.queue_items):
            if item.status == "running" and item.job is not None:
                try:
                    item.job.cancel()
                except Exception:
                    pass
        app = self.get_application()
        if app is not None:
            # Cerrar explícitamente la app (instancia única).
            GLib.idle_add(app.quit)
        return False

    def _setup_shortcuts(self) -> None:
        controller = Gtk.EventControllerKey()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(self, _controller: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            # si el foco no está ya en el entry, pegar y analizar
            focus = self.get_focus()
            if focus is not self.url_entry:
                self._on_paste_clicked()
                return True
            return False
        if ctrl and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self.media is not None:
                self._on_download_clicked()
                return True
            self._on_analyze_clicked()
            return True
        if keyval == Gdk.KEY_Escape:
            if self.active_item is not None and self.active_item.status == "running":
                self._cancel_item(self.active_item)
                return True
            self.url_entry.set_text("")
            self.url_entry.grab_focus()
            return True
        if ctrl and keyval in (Gdk.KEY_l, Gdk.KEY_L):
            self.url_entry.grab_focus()
            self.url_entry.select_region(0, -1)
            return True
        return False

    def _setup_drop_target(self) -> None:
        drop = Gtk.DropTarget.new(str, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

    def _on_drop(self, _target: Gtk.DropTarget, value: Any, _x: float, _y: float) -> bool:
        text = str(value or "").strip()
        # puede venir con texto extra; buscamos URL
        url = None
        for part in text.replace("\r", " ").replace("\n", " ").split():
            if part.startswith(("http://", "https://", "www.")):
                url = part
                break
        if not url and ("." in text and " " not in text):
            url = text
        if not url:
            return False
        self.url_entry.set_text(url)
        self._on_analyze_clicked()
        return True

    # ------------------------------------------------------------------ #
    # Arranque
    # ------------------------------------------------------------------ #
    def _on_map(self, *_args: Any) -> None:
        self.url_entry.grab_focus()
        GLib.timeout_add(900, self._startup_checks)

    def _startup_checks(self) -> bool:
        missing = []
        if not have_ffmpeg():
            missing.append("ffmpeg (necesario para unir/convertir)")
        if not shutil.which("deno"):
            missing.append("deno (recomendado para YouTube)")
        if missing:
            self.ffmpeg_banner.set_title("Falta " + " y ".join(missing) + ".")
            self.ffmpeg_banner.set_revealed(True)
        self._check_updates_async(announce=False)
        return False

    # ------------------------------------------------------------------ #
    # Utilidades de UI
    # ------------------------------------------------------------------ #
    def _toast(self, message: str, button_label: str | None = None, on_button: Any = None) -> None:
        toast = Adw.Toast(title=message, timeout=3)
        if button_label:
            toast.set_button_label(button_label)
            if on_button:
                toast.connect("button-clicked", lambda *_: on_button())
        self.toast_overlay.add_toast(toast)

    def _alert(self, heading: str, body: str) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("close", "Entendido")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.present(self)

    def _download_dir_for_mode(self, mode: str | None = None) -> str:
        mode = mode or self._mode
        if mode == "audio":
            return str(self.cfg.get("download_dir_audio") or self.cfg.get("download_dir") or str(DEFAULT_DOWNLOAD_DIR))
        return str(self.cfg.get("download_dir_video") or self.cfg.get("download_dir") or str(DEFAULT_DOWNLOAD_DIR))

    def _set_download_dir_for_mode(self, path: str, mode: str | None = None) -> None:
        mode = mode or self._mode
        if mode == "audio":
            self.cfg["download_dir_audio"] = path
        else:
            self.cfg["download_dir_video"] = path
        self.cfg["download_dir"] = path
        save_config(self.cfg)
        self._update_folder_row()

    def _update_folder_row(self) -> None:
        pretty = _pretty_path(self._download_dir_for_mode())
        self.dir_row.set_subtitle(pretty)
        title = "Carpeta de destino (audio)" if self._mode == "audio" else "Carpeta de destino (vídeo)"
        self.dir_row.set_title(title)
        if getattr(self, "_pref_folder_row_video", None) is not None:
            try:
                self._pref_folder_row_video.set_subtitle(_pretty_path(self.cfg.get("download_dir_video","")))
            except Exception:
                pass
        if getattr(self, "_pref_folder_row_audio", None) is not None:
            try:
                self._pref_folder_row_audio.set_subtitle(_pretty_path(self.cfg.get("download_dir_audio","")))
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Entrada de URL
    # ------------------------------------------------------------------ #
    def _on_url_changed(self, entry: Gtk.Entry) -> None:
        has_text = bool(entry.get_text().strip())
        entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY, "edit-clear-symbolic" if has_text else None
        )
        if has_text:
            entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY, "Borrar")

    def _on_entry_icon_press(self, entry: Gtk.Entry, position: Gtk.EntryIconPosition) -> None:
        if position == Gtk.EntryIconPosition.SECONDARY and not self._analyzing:
            entry.set_text("")

    def _on_paste_clicked(self, *_args: Any) -> None:
        if self._analyzing:
            return
        clipboard = self.get_clipboard()

        def done(clip: Gdk.Clipboard, result: Gio.AsyncResult) -> None:
            try:
                text = clip.read_text_finish(result) or ""
            except GLib.Error:
                text = ""
            text = text.strip()
            if not text:
                self._toast("El portapapeles está vacío o no contiene texto")
                return
            self.url_entry.set_text(text)
            self.url_entry.set_position(-1)
            if text.lower().startswith(("http://", "https://")) or "." in text:
                self._on_analyze_clicked()

        clipboard.read_text_async(None, done)

    def _on_analyze_clicked(self, *_args: Any) -> None:
        if self._analyzing:
            return
        raw = self.url_entry.get_text()
        try:
            url = normalize_url(raw)
        except UserFacingError as exc:
            if not raw.strip():
                self._toast(str(exc))
                self.url_entry.grab_focus()
            else:
                self._alert("Enlace no válido", str(exc))
            return
        self._begin_analysis(url)

    def _begin_analysis(self, url: str) -> None:
        self._analyzing = True
        self._analysis_seq += 1
        seq = self._analysis_seq
        self.media = None
        self._set_analyze_busy(True)
        self._set_empty_loading(True, analyzing=True)
        self.stack.set_visible_child_name("empty")

        cookies_browser = self.cfg.get("cookies_browser", "")
        cookies_file = self.cfg.get("cookies_file", "")

        def worker() -> None:
            try:
                media = analyze(url, cookies_browser=cookies_browser, cookies_file=cookies_file)
                GLib.idle_add(self._finish_analysis, seq, media, None)
            except UserFacingError as exc:
                GLib.idle_add(self._finish_analysis, seq, None, str(exc))
            except Exception as exc:  # pragma: no cover - salvaguarda
                message, detail = friendly_error(exc)
                text = f"{message}\n\n{detail}" if detail else message
                GLib.idle_add(self._finish_analysis, seq, None, text)

        threading.Thread(target=worker, name="zumo-analyze", daemon=True).start()

    def _finish_analysis(self, seq: int, media: MediaInfo | None, error: str | None) -> bool:
        if seq != self._analysis_seq:
            return False
        self._analyzing = False
        self._set_analyze_busy(False)
        self._set_empty_loading(False)
        if error is not None or media is None:
            self._alert("No se pudo analizar el enlace", error or "Error desconocido.")
            return False
        self._populate_media(media)
        return False



    def _set_empty_loading(self, loading: bool, analyzing: bool = False) -> None:
        self.empty_icon_stack.set_visible_child_name("loading" if loading else "icon")
        if loading:
            self.empty_title.set_label("Analizando enlace…")
            self.empty_desc.set_label("Consultando las calidades y formatos disponibles.")
        else:
            self.empty_title.set_label("¿Qué quieres descargar?")
            self.empty_desc.set_label(
                "Pega el enlace de un vídeo o una playlist.\n"
                "Elige la calidad, el formato y si quieres solo el audio."
            )
        self.empty_hint.set_visible(not loading)

    def _populate_media(self, media: MediaInfo) -> None:
        self.media = media
        self.title_label.set_label(media.title)
        self.meta_label.set_label(media.subtitle_line)
        duration = human_duration(media.duration)
        if duration and not media.is_playlist:
            self.duration_badge.set_label(duration)
            self.duration_badge.set_visible(True)
        else:
            self.duration_badge.set_visible(False)
        self._load_thumbnail_async(media.thumbnail_url)

        # Calidades disponibles
        self._quality_opts = quality_choices(media.heights)
        self._setting_widgets = True
        self.quality_row.set_model(Gtk.StringList.new([label for _, label in self._quality_opts]))
        want_q = str(self.cfg.get("last_quality", "best"))
        sel = 0
        for i,(v,_) in enumerate(self._quality_opts):
            if v == want_q: sel = i; break
        self.quality_row.set_selected(sel)
        self._setting_widgets = False

        # Playlist
        if media.is_playlist and (media.playlist_count or 1) > 1:
            self.playlist_row.set_subtitle(f"{media.playlist_count} vídeos")
            self.playlist_row.set_visible(True)
            self.playlist_row.set_active(True)
        else:
            self.playlist_row.set_visible(False)
            self.playlist_row.set_active(False)

        # Modo y formato
        self._setting_widgets = True
        self.mode_group.set_active_name(self._mode)
        self._setting_widgets = False
        self._refresh_format_options(reset=True)
        self._apply_mode_visibility()
        self._update_download_label()
        self._set_progress_state("hidden")
        self.stack.set_visible_child_name("result")

    # ------------------------------------------------------------------ #
    # Miniatura
    # ------------------------------------------------------------------ #
    def _load_thumbnail_async(self, url: str | None) -> None:
        self._thumb_seq += 1
        seq = self._thumb_seq
        self.thumb_pic.set_paintable(None)
        if not url:
            return

        def worker() -> None:
            data: bytes | None = None
            try:
                request = urllib.request.Request(
                    url, headers={"User-Agent": f"Mozilla/5.0 Zumo/{APP_VERSION}"}
                )
                with urllib.request.urlopen(request, timeout=15) as response:
                    data = response.read(4_000_000)
            except Exception:
                data = None
            GLib.idle_add(self._apply_thumbnail, seq, data)

        threading.Thread(target=worker, name="zumo-thumb", daemon=True).start()

    def _apply_thumbnail(self, seq: int, data: bytes | None) -> bool:
        if seq != self._thumb_seq or not data:
            return False
        try:
            texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            self.thumb_pic.set_paintable(texture)
        except Exception:
            pass
        return False

    # ------------------------------------------------------------------ #
    # Opciones de formato
    # ------------------------------------------------------------------ #
    def _apply_mode_visibility(self) -> None:
        mode = self._mode
        self.quality_row.set_visible(mode != "audio")
        if hasattr(self, "subs_row") and self.subs_row is not None:
            self.subs_row.set_visible(mode != "audio")

    def _refresh_format_options(self, reset: bool = False) -> None:
        self._format_opts = container_choices(self._mode)
        self._setting_widgets = True
        self.format_row.set_model(Gtk.StringList.new([label for _, label in self._format_opts]))
        want = str(self.cfg.get("last_audio_format" if self._mode == "audio" else "last_video_container", ""))
        sel = 0
        for i,(v,_) in enumerate(self._format_opts):
            if v == want: sel = i; break
        self.format_row.set_selected(sel)
        self._setting_widgets = False
        self._update_download_label()

    def _on_mode_changed(self, group: Adw.ToggleGroup, _pspec: Any) -> None:
        if self._setting_widgets:
            return
        name = group.get_active_name()
        if name not in {m for m, _ in MODES} or name == self._mode:
            return
        self._mode = name
        self.cfg["mode"] = name
        save_config(self.cfg)
        self._refresh_format_options(reset=True)
        self._apply_mode_visibility()
        self._update_folder_row()

    def _on_quality_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._setting_widgets:
            return
        self.cfg["last_quality"] = self._selected_quality()
        save_config(self.cfg)
        self._update_download_label()

    def _on_format_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._setting_widgets:
            return
        val = self._selected_container()
        if self._mode == "audio":
            self.cfg["last_audio_format"] = val
        else:
            self.cfg["last_video_container"] = val
        save_config(self.cfg)
        self._update_download_label()

    def _on_option_changed(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if hasattr(self, 'embed_row') and row is self.embed_row:
            self.cfg["embed_metadata"] = bool(row.get_active())
        elif hasattr(self, 'subs_row') and row is self.subs_row:
            self.cfg["subtitles"] = bool(row.get_active())
        elif hasattr(self, 'notify_row') and row is self.notify_row:
            self.cfg["notify_done"] = bool(row.get_active())
        elif hasattr(self, 'open_done_row') and row is self.open_done_row:
            self.cfg["open_folder_done"] = bool(row.get_active())
        save_config(self.cfg)

    def _on_choose_cookies_file(self) -> None:
        dialog = Gtk.FileDialog(title="Elegir archivo cookies.txt", modal=True)
        def done(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                f = dlg.open_finish(result)
            except GLib.Error:
                return
            if f is None:
                return
            path = f.get_path()
            if not path:
                return
            self.cfg["cookies_file"] = path
            save_config(self.cfg)
            if hasattr(self, "cookies_file_row"):
                self.cookies_file_row.set_subtitle(_pretty_path(path))
        dialog.open(self, None, done)

    def _clear_cookies_file(self) -> None:
        self.cfg["cookies_file"] = ""
        save_config(self.cfg)
        if hasattr(self, "cookies_file_row"):
            self.cookies_file_row.set_subtitle("Ninguno")

    def _on_speed_changed(self, row: Adw.EntryRow) -> None:
        self.cfg["speed_limit"] = row.get_text().strip()
        save_config(self.cfg)

    def _on_template_changed(self, row: Adw.EntryRow) -> None:
        self.cfg["filename_template"] = row.get_text().strip()
        save_config(self.cfg)

    def _on_quick_add(self) -> None:
        dialog = Adw.Dialog(title="Agregar varias URLs", content_width=560, content_height=420)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        box.append(Gtk.Label(label="Pega una URL por línea. Se agregarán a la cola con las opciones actuales.", xalign=0, wrap=True))
        sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True, min_content_height=220)
        tv = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        sw.set_child(tv)
        box.append(sw)
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="Cancelar")
        cancel.connect("clicked", lambda *_: dialog.close())
        add_btn = Gtk.Button(label="Agregar a la cola")
        add_btn.add_css_class("suggested-action")
        def do_add(*_):
            buf = tv.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            urls = []
            for line in text.replace("\r", "\n").split("\n"):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # take first token that looks like url
                for part in line.split():
                    if part.startswith(("http://", "https://", "www.")) or "." in part:
                        urls.append(part)
                        break
            if not urls:
                self._toast("No se encontraron URLs")
                return
            added = 0
            for u in urls:
                try:
                    nu = normalize_url(u)
                except Exception:
                    continue
                media = MediaInfo(url=nu, title=nu, single_url=nu)
                request = DownloadRequest(
                    media=media,
                    mode=self._mode,
                    quality=self._selected_quality() if self._mode != "audio" else "best",
                    container=self._selected_container(),
                    download_dir=self._download_dir_for_mode(mode),
                    playlist=False,
                    embed_metadata=bool(self.cfg.get("embed_metadata", True)),
                    subtitles=bool(self.cfg.get("subtitles", False) and self._mode != "audio"),
                    cookies_browser=str(self.cfg.get("cookies_browser", "")),
                    cookies_file=str(self.cfg.get("cookies_file", "")),
                    speed_limit=str(self.cfg.get("speed_limit", "")),
                    filename_template=str(self.cfg.get("filename_template", "")),
                )
                self._enqueue(request)
                added += 1
            dialog.close()
            self._toast(f"{added} URL(s) agregadas a la cola")
        add_btn.connect("clicked", do_add)
        btn_box.append(cancel)
        btn_box.append(add_btn)
        box.append(btn_box)
        dialog.set_child(box)
        dialog.present(self)

    def _on_export_config(self) -> None:
        dialog = Gtk.FileDialog(title="Exportar configuración", modal=True, initial_name="zumo-config.json")
        def done(dlg, result):
            try:
                f = dlg.save_finish(result)
            except GLib.Error:
                return
            if not f: return
            path = f.get_path()
            if not path: return
            try:
                Path(path).write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                self._toast("Configuración exportada")
            except Exception as e:
                self._alert("No se pudo exportar", str(e))
        dialog.save(self, None, done)

    def _on_import_config(self) -> None:
        dialog = Gtk.FileDialog(title="Importar configuración", modal=True)
        def done(dlg, result):
            try:
                f = dlg.open_finish(result)
            except GLib.Error:
                return
            if not f: return
            path = f.get_path()
            if not path: return
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("El archivo no contiene una configuración válida")
                for k, v in data.items():
                    if k in DEFAULT_CONFIG and isinstance(v, type(DEFAULT_CONFIG[k])):
                        self.cfg[k] = v
                save_config(self.cfg)
                self._toast("Configuración importada. Reinicia Zumo para aplicar todos los cambios.")
            except Exception as e:
                self._alert("No se pudo importar", str(e))
        dialog.open(self, None, done)

    def _selected_cookies_browser(self) -> str:
        row = getattr(self, "cookies_row", None)
        if row is None:
            return str(self.cfg.get("cookies_browser", ""))
        idx = row.get_selected()
        if 0 <= idx < len(self._cookie_opts):
            return self._cookie_opts[idx][0]
        return ""

    def _on_cookies_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._setting_widgets:
            return
        self.cfg["cookies_browser"] = self._selected_cookies_browser()
        save_config(self.cfg)

    def _on_parallel_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._setting_widgets:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._parallel_opts):
            self._max_parallel = int(self._parallel_opts[idx][0])
            self.cfg["max_parallel"] = self._max_parallel
            save_config(self.cfg)
            self._drain_queue()

    def _selected_quality(self) -> str:
        idx = self.quality_row.get_selected()
        if 0 <= idx < len(self._quality_opts):
            return self._quality_opts[idx][0]
        return "best"

    def _selected_container(self) -> str:
        idx = self.format_row.get_selected()
        if 0 <= idx < len(self._format_opts):
            return self._format_opts[idx][0]
        return self._format_opts[0][0] if self._format_opts else "mp4"

    def _update_download_label(self) -> None:
        mode = self._mode
        quality = self._selected_quality()
        container = self._selected_container()
        if mode == "audio":
            audio = AUDIO_FORMATS_BY_ID.get(container, AUDIO_FORMATS[0])
            short = audio.label.replace(" (recomendado)", "").replace(" · ", " ")
            text = f"Descargar audio · {short}"
        else:
            short = container.upper()
            if quality == "best":
                text = f"Descargar · {short} (mejor calidad)"
            else:
                text = f"Descargar · {short} {quality}p"
            if mode == "video_only":
                text = text.replace("Descargar · ", "Descargar solo vídeo · ")
        self.dl_label.set_label(text)

    # ------------------------------------------------------------------ #
    # Carpeta de destino
    # ------------------------------------------------------------------ #
    def _on_choose_folder(self, mode: str | None = None) -> None:
        mode = mode or self._mode
        current = Path(self._download_dir_for_mode(mode)).expanduser()
        start = current if current.is_dir() else Path.home()
        title = "Elegir carpeta para audio" if mode == "audio" else "Elegir carpeta para vídeos"
        dialog = Gtk.FileDialog(title=title, modal=True)
        dialog.set_initial_folder(Gio.File.new_for_path(str(start)))

        def done(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                folder = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            if folder is None:
                return
            path = folder.get_path()
            if not path:
                return
            self._set_download_dir_for_mode(path, mode)

        dialog.select_folder(self, None, done)

    def _on_open_download_folder(self) -> None:
        folder = Path(self._download_dir_for_mode()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._toast(f"No se pudo crear la carpeta: {exc}")
            return
        _open_uri(folder.as_uri())

    # ------------------------------------------------------------------ #
    # Configuración
    # ------------------------------------------------------------------ #
    def _show_preferences(self) -> None:
        dialog = Adw.PreferencesDialog(title="Configuración")
        dialog.set_content_width(640)
        dialog.set_content_height(560)

        page = Adw.PreferencesPage(title="General", icon_name="emblem-system-symbolic")
        dialog.add(page)

        # Descargas
        g_dl = Adw.PreferencesGroup(title="Descargas")
        page.add(g_dl)

        folder_video = Adw.ActionRow(title="Carpeta para vídeos", subtitle=_pretty_path(self.cfg.get("download_dir_video", self.cfg["download_dir"])))
        btn_v = Gtk.Button(label="Cambiar…", valign=Gtk.Align.CENTER)
        btn_v.add_css_class("flat")
        btn_v.connect("clicked", lambda *_: self._on_choose_folder("video"))
        folder_video.add_suffix(btn_v)
        folder_video.set_activatable_widget(btn_v)
        g_dl.add(folder_video)
        self._pref_folder_row_video = folder_video

        folder_audio = Adw.ActionRow(title="Carpeta para audio", subtitle=_pretty_path(self.cfg.get("download_dir_audio", self.cfg["download_dir"])))
        btn_a = Gtk.Button(label="Cambiar…", valign=Gtk.Align.CENTER)
        btn_a.add_css_class("flat")
        btn_a.connect("clicked", lambda *_: self._on_choose_folder("audio"))
        folder_audio.add_suffix(btn_a)
        folder_audio.set_activatable_widget(btn_a)
        g_dl.add(folder_audio)
        self._pref_folder_row_audio = folder_audio

        self._parallel_opts = [("1","1 (una a la vez)"),("2","2"),("3","3"),("4","4")]
        parallel_row = Adw.ComboRow(title="Descargas simultáneas", subtitle="Límite para la cola de descargas")
        parallel_row.set_model(Gtk.StringList.new([l for _,l in self._parallel_opts]))
        sel = 1
        for i,(v,_) in enumerate(self._parallel_opts):
            if int(v) == int(self._max_parallel): sel = i
        parallel_row.set_selected(sel)
        parallel_row.connect("notify::selected", self._on_parallel_changed)
        g_dl.add(parallel_row)
        self.parallel_row = parallel_row

        speed_row = Adw.EntryRow(title="Límite de velocidad (opcional, ej. 2M, 500K)")
        speed_row.set_text(str(self.cfg.get("speed_limit", "")))
        speed_row.connect("changed", self._on_speed_changed)
        g_dl.add(speed_row)
        self.speed_row = speed_row

        template_row = Adw.EntryRow(title="Plantilla de nombre (avanzado)")
        template_row.set_text(str(self.cfg.get("filename_template", "")))
        template_row.connect("changed", self._on_template_changed)
        g_dl.add(template_row)
        self.template_row = template_row

        template_help = Adw.ActionRow(
            title="Ayuda de nombrado",
            subtitle="Usa campos de yt-dlp entre %(... )s. Ej.: %(title).80B [%(id)s].%(ext)s\n"
                     "Útiles: %(title)s, %(id)s, %(uploader)s, %(upload_date)s, %(playlist_index)s, %(ext)s.\n"
                     "Si dejas vacío, Zumo usa un nombre seguro automático."
        )
        template_help.set_subtitle_lines(4)
        g_dl.add(template_help)

        notify_row = Adw.SwitchRow(title="Notificar al terminar", subtitle="Muestra una notificación del sistema",
                                   active=bool(self.cfg.get("notify_done", True)))
        notify_row.connect("notify::active", self._on_option_changed)
        g_dl.add(notify_row)
        self.notify_row = notify_row

        open_done_row = Adw.SwitchRow(title="Abrir carpeta al terminar", subtitle="Abre la carpeta cuando una descarga finaliza",
                                       active=bool(self.cfg.get("open_folder_done", False)))
        open_done_row.connect("notify::active", self._on_option_changed)
        g_dl.add(open_done_row)
        self.open_done_row = open_done_row

        # Contenido
        g_content = Adw.PreferencesGroup(title="Contenido")
        page.add(g_content)

        embed_row = Adw.SwitchRow(title="Incrustar miniatura y metadatos",
                                  subtitle="Añade carátula, título y capítulos al archivo",
                                  active=bool(self.cfg.get("embed_metadata", True)))
        embed_row.connect("notify::active", self._on_option_changed)
        g_content.add(embed_row)
        self.embed_row = embed_row

        subs_row = Adw.SwitchRow(title="Subtítulos en español",
                                 subtitle="Se incrustan en el vídeo cuando están disponibles",
                                 active=bool(self.cfg.get("subtitles", False)))
        subs_row.connect("notify::active", self._on_option_changed)
        g_content.add(subs_row)
        self.subs_row = subs_row

        # Herramientas
        g_tools = Adw.PreferencesGroup(title="Herramientas")
        page.add(g_tools)
        ytdlp_row = Adw.ActionRow(title="yt-dlp", subtitle=f"Versión instalada: {current_ytdlp_version()}")
        upd_btn = Gtk.Button(label="Buscar actualización", valign=Gtk.Align.CENTER)
        upd_btn.add_css_class("flat")
        upd_btn.connect("clicked", lambda *_: self._check_updates_async(announce=True))
        ytdlp_row.add_suffix(upd_btn)
        g_tools.add(ytdlp_row)

        clear_urls_row = Adw.ActionRow(title="Historial de URLs descargadas", subtitle="Quita el aviso de “ya descargado”")
        clear_urls_btn = Gtk.Button(label="Limpiar", valign=Gtk.Align.CENTER)
        clear_urls_btn.add_css_class("flat")
        clear_urls_btn.connect("clicked", lambda *_: self._clear_downloaded_urls())
        clear_urls_row.add_suffix(clear_urls_btn)
        g_tools.add(clear_urls_row)

        export_row = Adw.ActionRow(title="Configuración", subtitle="Exportar o importar ajustes")
        export_btn = Gtk.Button(label="Exportar", valign=Gtk.Align.CENTER)
        export_btn.add_css_class("flat")
        export_btn.connect("clicked", lambda *_: self._on_export_config())
        import_btn = Gtk.Button(label="Importar", valign=Gtk.Align.CENTER)
        import_btn.add_css_class("flat")
        import_btn.connect("clicked", lambda *_: self._on_import_config())
        export_row.add_suffix(import_btn)
        export_row.add_suffix(export_btn)
        g_tools.add(export_row)

        # Autenticación / cookies
        g_auth = Adw.PreferencesGroup(title="Autenticación (YouTube y otros)")
        page.add(g_auth)

        self._cookie_opts = list(COOKIE_BROWSERS)
        cookies_row = Adw.ComboRow(title="Cookies del navegador")
        cookies_row.set_subtitle("Úsalo si YouTube pide iniciar sesión o anti-bot")
        cookies_row.set_model(Gtk.StringList.new([label for _, label in self._cookie_opts]))
        current = str(self.cfg.get("cookies_browser", ""))
        selected = 0
        for i, (value, _) in enumerate(self._cookie_opts):
            if value == current:
                selected = i
                break
        cookies_row.set_selected(selected)
        cookies_row.connect("notify::selected", self._on_cookies_changed)
        g_auth.add(cookies_row)
        self.cookies_row = cookies_row

        cookies_file_row = Adw.ActionRow(title="Archivo cookies.txt (opcional)")
        cookies_file_row.set_subtitle(str(self.cfg.get("cookies_file") or "Ninguno"))
        cookies_file_btn = Gtk.Button(label="Elegir…", valign=Gtk.Align.CENTER)
        cookies_file_btn.add_css_class("flat")
        cookies_file_btn.connect("clicked", lambda *_: self._on_choose_cookies_file())
        cookies_file_clear = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Quitar archivo")
        cookies_file_clear.add_css_class("flat")
        cookies_file_clear.connect("clicked", lambda *_: self._clear_cookies_file())
        cookies_file_row.add_suffix(cookies_file_clear)
        cookies_file_row.add_suffix(cookies_file_btn)
        g_auth.add(cookies_file_row)
        self.cookies_file_row = cookies_file_row

        dialog.present(self)

    # ------------------------------------------------------------------ #
    # Descarga / cola
    # ------------------------------------------------------------------ #
    def _set_download_controls_sensitive(self, sensitive: bool) -> None:
        # Durante una descarga en cola mantenemos el formulario usable para
        # poder agregar más descargas; solo bloqueamos al analizar.
        widgets = (
            self.url_entry, self.paste_btn, self.analyze_btn, self.mode_group,
            self.quality_row, self.format_row, self.playlist_row, self.dir_btn,
        )
        for widget in widgets:
            widget.set_sensitive(sensitive)
        self.download_btn.set_sensitive(sensitive and self.media is not None)

    def _set_analyze_busy(self, busy: bool) -> None:
        self.analyze_spinner.set_visible(busy)
        self.analyze_label.set_label("Analizando…" if busy else "Analizar")
        self.url_entry.set_sensitive(not busy)
        self.paste_btn.set_sensitive(not busy)
        self.analyze_btn.set_sensitive(not busy)

    def _on_download_clicked(self, *_args: Any) -> None:
        if self.media is None:
            return
        mode = self._mode
        quality = self._selected_quality() if mode != "audio" else "best"
        container = self._selected_container()
        request = DownloadRequest(
            media=self.media,
            mode=mode,
            quality=quality,
            container=container,
            download_dir=self._download_dir_for_mode(mode),
            playlist=bool(self.media.is_playlist and self.playlist_row.get_active()),
            embed_metadata=bool(self.cfg.get("embed_metadata", True)),
            subtitles=bool(self.cfg.get("subtitles", False) and mode != "audio"),
            cookies_browser=str(self.cfg.get("cookies_browser", "")),
            cookies_file=str(self.cfg.get("cookies_file", "")),
            speed_limit=str(self.cfg.get("speed_limit", "")),
            filename_template=str(self.cfg.get("filename_template", "")),
        )
        self._enqueue(request)

    def _is_already_downloaded(self, url: str) -> bool:
        return url in set(self.cfg.get("downloaded_urls", []))

    def _mark_downloaded(self, url: str) -> None:
        urls = [u for u in self.cfg.get("downloaded_urls", []) if isinstance(u, str)]
        if url not in urls:
            urls.append(url)
        self.cfg["downloaded_urls"] = urls[-500:]
        save_config(self.cfg)

    def _enqueue(self, request: DownloadRequest, force: bool = False) -> None:
        if not force and self._is_already_downloaded(request.media.url):
            dialog = Adw.AlertDialog(
                heading="Esta descarga ya se realizó",
                body=f"“{request.media.title}” ya se descargó antes.\n\n¿Quieres volver a descargarla?",
            )
            dialog.add_response("cancel", "No descargar")
            dialog.add_response("download", "Descargar de nuevo")
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
            def on_resp(dlg, response):
                if response == "download":
                    self._enqueue(request, force=True)
            dialog.connect("response", on_resp)
            dialog.present(self)
            return

        # Si es playlist completa, expandir en trabajos individuales para paralelizar.
        if request.playlist and request.media.is_playlist:
            self._toast("Leyendo la playlist para agregarla a la cola…")
            def worker():
                try:
                    items = expand_playlist(request.media.url, request.cookies_browser, request.cookies_file)
                    GLib.idle_add(self._enqueue_playlist_items, request, items)
                except Exception as e:
                    msg = str(e)
                    GLib.idle_add(self._toast, f"No se pudo leer la playlist: {msg[:160]}")
            threading.Thread(target=worker, name="zumo-expand-playlist", daemon=True).start()
            return

        self._enqueue_single(request)

    def _enqueue_playlist_items(self, request: DownloadRequest, items: list[MediaInfo]) -> bool:
        count = 0
        skipped = 0
        for media in items:
            if self._is_already_downloaded(media.url):
                skipped += 1
                continue
            req = DownloadRequest(
                media=media,
                mode=request.mode,
                quality=request.quality,
                container=request.container,
                download_dir=request.download_dir,
                playlist=False,
                embed_metadata=request.embed_metadata,
                subtitles=request.subtitles,
                cookies_browser=request.cookies_browser,
                cookies_file=request.cookies_file,
                speed_limit=request.speed_limit,
                filename_template=request.filename_template,
            )
            self._enqueue_single(req, announce=False)
            count += 1
        if count:
            msg = f"{count} vídeos agregados a la cola"
            if skipped:
                msg += f" ({skipped} ya descargados, omitidos)"
            self._toast(msg)
        elif skipped:
            self._toast(f"Todos los vídeos ya estaban descargados ({skipped})")
        else:
            self._toast("No se encontraron vídeos para agregar")
        return False

    def _enqueue_single(self, request: DownloadRequest, announce: bool = True) -> None:
        item = QueueItem(request=request, title=request.media.title, subtitle=request.summary)
        item.row = self._make_queue_row(item)
        self.queue_items.append(item)
        self.queue_group.set_visible(True)
        self.queue_hint.set_visible(False)
        running = sum(1 for it in self.queue_items if it.status == "running")
        pending = sum(1 for it in self.queue_items if it.status == "pending")
        if announce:
            if running >= self._max_parallel:
                self._toast(f"Agregado a la cola ({pending} en espera)")
            else:
                self._toast("Descarga agregada")
        self._save_pending_queue()
        self._drain_queue()

    def _make_queue_row(self, item: QueueItem) -> Adw.ActionRow:
        row = Adw.ActionRow(title=item.title, subtitle=item.subtitle)
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        status = Gtk.Label(label="En cola", valign=Gtk.Align.CENTER)
        status.add_css_class("dim-label")
        item.status_label = status
        row.add_suffix(status)

        cancel_btn = Gtk.Button(icon_name="process-stop-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Cancelar")
        cancel_btn.add_css_class("flat")
        cancel_btn.connect("clicked", lambda *_: self._cancel_item(item))
        row.add_suffix(cancel_btn)
        item._cancel_btn = cancel_btn  # type: ignore[attr-defined]

        retry_btn = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Reintentar", visible=False)
        retry_btn.add_css_class("flat")
        retry_btn.connect("clicked", lambda *_: self._retry_item(item))
        row.add_suffix(retry_btn)
        item._retry_btn = retry_btn  # type: ignore[attr-defined]

        open_btn = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Abrir carpeta", visible=False)
        open_btn.add_css_class("flat")
        open_btn.connect("clicked", lambda *_: self._open_item_folder(item))
        row.add_suffix(open_btn)
        item._open_btn = open_btn  # type: ignore[attr-defined]

        self.queue_group.add(row)
        return row

    def _update_queue_row(self, item: QueueItem, status: str, subtitle: str | None = None) -> None:
        item.status = status
        labels = {
            "pending": "En cola",
            "running": "Descargando…",
            "done": "Completada",
            "error": "Error",
            "cancelled": "Cancelada",
        }
        if item.status_label is not None:
            item.status_label.set_label(labels.get(status, status))
        if subtitle is not None:
            item.subtitle = subtitle
            if item.row is not None:
                item.row.set_subtitle(subtitle)
        if hasattr(item, "_cancel_btn"):
            item._cancel_btn.set_visible(status in ("pending", "running"))
        if hasattr(item, "_retry_btn"):
            item._retry_btn.set_visible(status in ("error", "cancelled"))
        if hasattr(item, "_open_btn"):
            item._open_btn.set_visible(status == "done")

    def _drain_queue(self) -> None:
        running = sum(1 for it in self.queue_items if it.status == "running")
        for item in self.queue_items:
            if running >= self._max_parallel:
                break
            if item.status == "pending":
                self._start_queue_item(item)
                running += 1

    def _start_queue_item(self, item: QueueItem) -> None:
        job = DownloadJob(item.request, lambda kind, payload, it=item: self._on_job_event(it, kind, payload))
        item.job = job
        self.active_item = item
        self.job = job
        self._update_queue_row(item, "running", "Preparando la descarga…")
        self._show_active_item(item)
        job.start()

    def _show_active_item(self, item: QueueItem) -> None:
        self._set_progress_state("active")
        self.prog_title.set_label(item.title)
        self.prog_phase.set_label("Preparando la descarga…")
        self.progress_bar.set_fraction(0.0)
        self.stats_left.set_label("")
        self.stats_right.set_label("")
        self.cancel_btn.set_sensitive(True)

    def _on_job_event(self, item: QueueItem, kind: str, payload: dict[str, Any]) -> None:
        GLib.idle_add(self._handle_job_event, item, kind, payload)

    def _handle_job_event(self, item: QueueItem, kind: str, payload: dict[str, Any]) -> bool:
        # Solo actualiza la tarjeta principal si este ítem es el activo mostrado.
        show = (self.active_item is item) or (self.active_item is None)
        if kind == "started":
            self._update_queue_row(item, "running", payload.get("phase", "Preparando la descarga…"))
            if show:
                self.active_item = item
                self._show_active_item(item)
                self.prog_phase.set_label(payload.get("phase", "Preparando la descarga…"))
        elif kind == "progress":
            phase = payload.get("phase", "Descargando…")
            fraction = payload.get("fraction")
            percent = int(payload.get("percent") or 0)
            speed = payload.get("speed") or 0
            eta = payload.get("eta")
            downloaded = payload.get("downloaded") or 0
            total = payload.get("total") or 0
            playlist_index = payload.get("playlist_index")
            playlist_count = payload.get("playlist_count")
            if playlist_index and playlist_count and playlist_count > 1:
                phase = f"{phase} (elemento {playlist_index} de {playlist_count})"
            detail_parts = []
            if speed:
                detail_parts.append(human_speed(speed))
            if eta and eta > 0:
                detail_parts.append(f"faltan {human_eta(eta)}")
            if total:
                detail_parts.append(f"{human_size(downloaded)} de {human_size(total)}")
            elif downloaded:
                detail_parts.append(human_size(downloaded))
            row_sub = phase
            if fraction is not None:
                row_sub = f"{phase} {percent}%"
            if detail_parts:
                row_sub += " · " + " · ".join(detail_parts[:2])
            self._update_queue_row(item, "running", row_sub)
            if show:
                self.active_item = item
                self._stop_pulse()
                self.prog_phase.set_label(phase)
                if fraction is None:
                    self.progress_bar.set_fraction(0.0)
                    self._start_pulse()
                    self.stats_left.set_label("")
                else:
                    self.progress_bar.set_fraction(float(fraction))
                    self.stats_left.set_label(f"{percent} %")
                self.stats_right.set_label("  ·  ".join(detail_parts))
        elif kind == "phase":
            self._update_queue_row(item, "running", payload.get("phase", "Procesando…"))
            if show:
                self.active_item = item
                self._stop_pulse()
                self.prog_phase.set_label(payload.get("phase", "Procesando…"))
                self.stats_left.set_label("")
                self.stats_right.set_label("")
                self.progress_bar.set_fraction(0.0)
                self._start_pulse()
                self.cancel_btn.set_sensitive(False)
        elif kind == "done":
            self._finish_item_success(item, payload)
        elif kind == "cancelled":
            self._finish_item_failure(item, "cancelled", "Descarga cancelada", "Puedes volver a intentarlo cuando quieras.", "")
        elif kind == "error":
            self._finish_item_failure(
                item, "error", "No se pudo completar la descarga",
                payload.get("message", "Error desconocido."), payload.get("detail", ""),
            )
        return False

    def _finish_item_success(self, item: QueueItem, payload: dict[str, Any]) -> None:
        paths = [p for p in payload.get("paths") or [] if os.path.exists(p)]
        item.paths = paths
        summary = payload.get("summary", item.request.summary)
        size = int(payload.get("size") or 0)
        title = payload.get("title") or item.request.media.title
        name = ", ".join(Path(p).name for p in paths[:2]) if paths else title
        if len(paths) > 2:
            name += f" y {len(paths) - 2} más"
        sub = f"{summary} · {human_size(size)}" if size else summary
        warnings = payload.get("warnings") or []
        done_label = "Completada con avisos" if warnings else "Completada"
        self._update_queue_row(item, "done", f"{done_label} · {sub}" if sub else done_label)

        if self.active_item is item:
            self._stop_pulse()
            self._set_progress_state("done")
            self.prog_title.set_label("¡Descarga completada!" if not warnings else "Descarga completada con avisos")
            phase_text = f"{name}\n{sub}" if sub else name
            if warnings:
                phase_text += "\n\nAlgunos elementos fallaron y se omitieron:\n" + "\n".join(warnings[:3])
            self.prog_phase.set_label(phase_text)
            self.stats_left.set_label("")
            self.stats_right.set_label("")
            self._last_paths = paths
        self._add_history(title, paths, summary, size, url=item.request.media.url, status="done")
        self._mark_downloaded(item.request.media.url)
        self._notify_done(title)
        if self.cfg.get("open_folder_done") and paths:
            self._open_file(str(Path(paths[0]).parent))
        self._item_finished(item)

    def _finish_item_failure(self, item: QueueItem, state: str, title: str, message: str, detail: str) -> None:
        self._update_queue_row(item, state, message)
        if self.active_item is item:
            self._stop_pulse()
            self._set_progress_state(state)
            self.prog_title.set_label(title)
            self.prog_phase.set_label(message)
            self.stats_left.set_label("")
            self.stats_right.set_label("")
            self.cancel_btn.set_sensitive(True)
            if detail:
                self.prog_detail.set_label(detail)
                self.prog_detail.set_visible(True)
                self.prog_detail.set_tooltip_text(detail)
            else:
                self.prog_detail.set_visible(False)
        # guardar en historial (fallo/cancelado) para poder reintentar luego
        err = message if not detail else f"{message} — {detail[:180]}"
        self._add_history(item.title, [], item.request.summary, 0,
                          url=item.request.media.url, status="error", error=err)
        self._item_finished(item)

    def _item_finished(self, item: QueueItem) -> None:
        if self.job is item.job:
            self.job = None
        # elegir siguiente activo para mostrar
        next_running = next((it for it in self.queue_items if it.status == "running"), None)
        if next_running is not None:
            self.active_item = next_running
            self._show_active_item(next_running)
        else:
            self.active_item = None
        self._save_pending_queue()
        self._drain_queue()
        # si no queda nada corriendo ni pendiente, dejar la última tarjeta visible (done/error)

    def _cancel_item(self, item: QueueItem) -> None:
        if item.status == "pending":
            self._update_queue_row(item, "cancelled", "Cancelada antes de iniciar")
            if self.active_item is item:
                self.active_item = None
            self._drain_queue()
            return
        if item.status == "running" and item.job is not None:
            item.job.cancel()
            if hasattr(item, "_cancel_btn"):
                item._cancel_btn.set_sensitive(False)
            if self.active_item is item:
                self.cancel_btn.set_sensitive(False)
                self.prog_phase.set_label("Cancelando…")

    def _open_item_folder(self, item: QueueItem) -> None:
        if item.paths:
            target = Path(item.paths[0]).parent
            if target.exists():
                self._open_file(str(target))
                return
        self._on_open_download_folder()

    def _retry_item(self, item: QueueItem) -> None:
        if item.status not in ("error", "cancelled"):
            return
        item.job = None
        item.paths = []
        self._update_queue_row(item, "pending", "Reintentando…")
        self._toast("Reintentando la misma descarga…")
        self._drain_queue()

    def _clear_finished_queue(self) -> None:
        remaining = []
        for item in self.queue_items:
            if item.status in ("done", "error", "cancelled"):
                if item.row is not None:
                    self.queue_group.remove(item.row)
            else:
                remaining.append(item)
        self.queue_items = remaining
        if not self.queue_items:
            self.queue_hint.set_visible(True)
            self.queue_group.set_visible(False)

    def _clear_downloaded_urls(self) -> None:
        self.cfg["downloaded_urls"] = []
        save_config(self.cfg)
        self._toast("Historial de URLs descargadas limpiado")

    def _set_progress_state(self, state: str) -> None:
        """state: hidden | active | done | error | cancelled"""
        self._progress_state = state
        if state == "hidden":
            self._stop_pulse()
            self.progress_card.set_visible(False)
            return
        self.progress_card.set_visible(True)
        active = state == "active"
        self.cancel_btn.set_visible(active)
        self.cancel_btn.set_sensitive(active)
        self.progress_bar.set_visible(active)
        self.stats_row.set_visible(active)
        self.prog_detail.set_visible(False)
        self.retry_btn.set_visible(state in ("error", "cancelled"))
        self.open_file_btn.set_visible(state == "done" and len(self._last_paths) == 1)
        self.open_folder_btn.set_visible(state == "done")
        self.result_actions.set_visible(state in ("done", "error", "cancelled"))
        icon = {"active": "spinner", "done": "ok", "error": "error", "cancelled": "stop"}.get(state, "spinner")
        self.prog_state_stack.set_visible_child_name(icon)
        if active:
            self.cancel_btn.set_sensitive(True)

    def _on_cancel_clicked(self, *_args: Any) -> None:
        if self.active_item is not None:
            self._cancel_item(self.active_item)

    def _start_pulse(self) -> None:
        self._stop_pulse()
        self._pulse_id = GLib.timeout_add(120, self._pulse_tick)

    def _stop_pulse(self) -> None:
        if self._pulse_id is not None:
            try:
                GLib.source_remove(self._pulse_id)
            except Exception:
                pass
            self._pulse_id = None

    def _pulse_tick(self) -> bool:
        if self._progress_state != "active" or self.active_item is None or self.active_item.status != "running":
            self._pulse_id = None
            return False
        self.progress_bar.pulse()
        return True

    # ------------------------------------------------------------------ #
    # Historial y apertura de archivos
    # ------------------------------------------------------------------ #
    def _load_history(self) -> None:
        for h in reversed(self.cfg.get("history", [])[-40:]):
            if not isinstance(h, dict):
                continue
            entry = HistoryEntry(
                title=str(h.get("title", "")),
                path=str(h.get("path", "")),
                summary=str(h.get("summary", "")),
                size=int(h.get("size", 0) or 0),
                url=str(h.get("url", "")),
                status=str(h.get("status", "done") or "done"),
                error=str(h.get("error", "")),
            )
            self._history.insert(0, entry)
            self._append_history_row(entry)
        if self._history_rows:
            self.history_group.set_visible(True)

    def _append_history_row(self, entry: HistoryEntry) -> None:
        if entry.status == "error":
            title = entry.title or entry.url or "Descarga fallida"
            subtitle = entry.error or "Falló"
        else:
            title = Path(entry.path).name or entry.title or "Descarga"
            subtitle = f"{entry.summary}  ·  {human_size(entry.size)}" if entry.size else (entry.summary or "Completada")
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        row.set_title_lines(1)
        row.set_subtitle_lines(2)

        if entry.status == "error":
            retry_btn = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Reintentar / cambiar configuración")
            retry_btn.add_css_class("flat")
            retry_btn.connect("clicked", lambda *_, e=entry: self._retry_from_history(e))
            row.add_suffix(retry_btn)
        else:
            if entry.path:
                open_btn = Gtk.Button(icon_name="media-playback-start-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Abrir archivo")
                open_btn.add_css_class("flat")
                open_btn.connect("clicked", lambda *_, p=entry.path: self._open_file(p))
                folder_btn = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Abrir carpeta")
                folder_btn.add_css_class("flat")
                folder_btn.connect("clicked", lambda *_, p=entry.path: self._open_file(str(Path(p).parent)))
                row.add_suffix(open_btn)
                row.add_suffix(folder_btn)
                row.set_activatable_widget(open_btn)
        if entry.url:
            again_btn = Gtk.Button(icon_name="edit-redo-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Cargar URL para volver a descargar / cambiar configuración")
            again_btn.add_css_class("flat")
            again_btn.connect("clicked", lambda *_, e=entry: self._retry_from_history(e))
            row.add_suffix(again_btn)

        self.history_group.add(row)
        self._history_rows.insert(0, row)

    def _retry_from_history(self, entry: HistoryEntry) -> None:
        if not entry.url:
            self._toast("Esta entrada no tiene URL guardada")
            return
        self.url_entry.set_text(entry.url)
        self.url_entry.set_position(-1)
        self._toast("URL cargada. Ajusta la configuración y pulsa Descargar.")
        self._on_analyze_clicked()

    def _save_history(self) -> None:
        self.cfg["history"] = [
            {"title": e.title, "path": e.path, "summary": e.summary, "size": e.size,
             "url": e.url, "status": e.status, "error": e.error}
            for e in self._history[:40]
        ]
        save_config(self.cfg)

    def _save_pending_queue(self) -> None:
        pending = []
        for item in self.queue_items:
            if item.status in ("pending", "running"):
                r = item.request
                pending.append({
                    "url": r.media.url,
                    "title": r.media.title,
                    "mode": r.mode,
                    "quality": r.quality,
                    "container": r.container,
                    "download_dir": r.download_dir,
                    "playlist": bool(r.playlist),
                    "embed_metadata": bool(r.embed_metadata),
                    "subtitles": bool(r.subtitles),
                    "cookies_browser": r.cookies_browser,
                    "cookies_file": r.cookies_file,
                    "speed_limit": r.speed_limit,
                    "filename_template": r.filename_template,
                })
        self.cfg["pending_queue"] = pending[-200:]
        save_config(self.cfg)

    def _restore_pending_queue(self) -> None:
        items = self.cfg.get("pending_queue", []) or []
        if not items:
            return
        # Convertir en entradas de historial interrumpidas para reanudar manualmente.
        for it in items:
            if not isinstance(it, dict):
                continue
            url = str(it.get("url", ""))
            if not url:
                continue
            title = str(it.get("title") or url)
            entry = HistoryEntry(
                title=title, path="", summary="Descarga interrumpida", size=0,
                url=url, status="error", error="Interrumpida al cerrar la app. Puedes reintentar."
            )
            self._history.insert(0, entry)
            self._append_history_row(entry)
        self.cfg["pending_queue"] = []
        save_config(self.cfg)
        if self._history_rows:
            self.history_group.set_visible(True)
            self._save_history()

    def _clear_recent_history(self) -> None:
        for row in list(self._history_rows):
            try:
                self.history_group.remove(row)
            except Exception:
                pass
        self._history_rows.clear()
        self._history.clear()
        self.cfg["history"] = []
        save_config(self.cfg)
        self.history_group.set_visible(False)
        self._toast("Historial reciente limpiado")

    def _add_history(self, title: str, paths: list[str], summary: str, size: int, url: str = "", status: str = "done", error: str = "") -> None:
        path = paths[0] if paths else ""
        entry = HistoryEntry(title=title, path=path, summary=summary, size=size, url=url, status=status, error=error)
        self._history.insert(0, entry)
        self._append_history_row(entry)
        while len(self._history_rows) > 15:
            oldr = self._history_rows.pop()
            try:
                self.history_group.remove(oldr)
            except Exception:
                pass
            self._history = self._history[:15]
        self.history_group.set_visible(True)
        self._save_history()
        return

    def _add_history_legacy(self, title: str, paths: list[str], summary: str, size: int) -> None:
        if not paths:
            return
        entry = HistoryEntry(title=title, path=paths[0], summary=summary, size=size)
        self._history.insert(0, entry)
        row = Adw.ActionRow(title=Path(entry.path).name, subtitle=f"{summary}  ·  {human_size(size)}")
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        open_btn = Gtk.Button(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Abrir archivo")
        open_btn.add_css_class("flat")
        open_btn.connect("clicked", lambda *_: self._open_file(entry.path))
        folder_btn = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Abrir carpeta")
        folder_btn.add_css_class("flat")
        folder_btn.connect("clicked", lambda *_: self._open_file(str(Path(entry.path).parent)))
        row.add_suffix(open_btn)
        row.add_suffix(folder_btn)
        row.set_activatable_widget(open_btn)
        self.history_group.add(row)
        self._history_rows.insert(0, row)
        while len(self._history_rows) > 10:
            oldr = self._history_rows.pop()
            self.history_group.remove(oldr)
            self._history = self._history[:10]
        self.history_group.set_visible(True)
        self._save_history()

    def _open_file(self, path: str) -> None:
        try:
            _open_uri(Path(path).as_uri())
        except Exception as exc:
            self._toast(f"No se pudo abrir: {exc}")

    def _on_open_last_file(self) -> None:
        if self._last_paths:
            self._open_file(self._last_paths[0])

    def _on_open_last_folder(self) -> None:
        if self._last_paths:
            target = Path(self._last_paths[0]).parent
            if target.exists():
                self._open_file(str(target))
                return
        self._on_open_download_folder()

    def _notify_done(self, title: str) -> None:
        if not self.cfg.get("notify_done", True):
            return
        _spawn_quiet(["notify-send", "-a", APP_NAME, "-i", APP_ID, "Descarga completada", title])

    # ------------------------------------------------------------------ #
    # Actualizaciones de yt-dlp
    # ------------------------------------------------------------------ #
    def _check_updates_async(self, announce: bool = False) -> None:
        if self._update_checking:
            return
        self._update_checking = True

        def worker() -> None:
            try:
                current, latest, has_update = check_ytdlp_update()
            except Exception:
                current, latest, has_update = current_ytdlp_version(), None, False
            GLib.idle_add(self._apply_update_check, current, latest, has_update, announce)

        threading.Thread(target=worker, name="zumo-update-check", daemon=True).start()

    def _apply_update_check(
        self, current: str, latest: str | None, has_update: bool, announce: bool
    ) -> bool:
        self._update_checking = False
        if has_update and latest:
            self._update_latest = latest
            self.banner.set_title(f"Nueva versión de yt-dlp disponible: {latest} (tienes {current})")
            self.banner.set_button_label("Actualizar")
            self.banner.set_revealed(True)
            if announce:
                self._toast(f"yt-dlp {latest} está disponible")
        elif announce:
            if latest:
                self._toast(f"yt-dlp está actualizado ({current})")
            else:
                self._toast("No se pudo comprobar si hay actualizaciones")
        return False

    def _start_update(self) -> None:
        if self._update_running:
            return
        self._update_running = True
        dialog = Adw.Dialog(title="Actualizar yt-dlp", content_width=440)
        dialog.set_can_close(False)
        self._update_dialog = dialog

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=26, margin_bottom=24, margin_start=28, margin_end=28,
            halign=Gtk.Align.FILL,
        )
        icon_stack = Gtk.Stack(
            halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
            width_request=40, height_request=40,
            hhomogeneous=True, vhomogeneous=True,
        )
        spinner = Adw.Spinner(width_request=34, height_request=34)
        icon_stack.add_named(spinner, "spinner")
        ok_icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
        ok_icon.add_css_class("icon-ok")
        ok_icon.set_pixel_size(34)
        icon_stack.add_named(ok_icon, "ok")
        err_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        err_icon.add_css_class("icon-error")
        err_icon.set_pixel_size(34)
        icon_stack.add_named(err_icon, "error")
        box.append(icon_stack)

        title = Gtk.Label(label="Actualizando yt-dlp…", wrap=True, justify=Gtk.Justification.CENTER)
        title.add_css_class("title-4")
        box.append(title)

        detail = Gtk.Label(
            label="Instalando la última versión en tu perfil de usuario.\nNo hace falta contraseña.",
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=44, selectable=False,
        )
        detail.add_css_class("dim-label")
        box.append(detail)

        close_btn = Gtk.Button(label="Cerrar", halign=Gtk.Align.CENTER, visible=False)
        close_btn.connect("clicked", lambda *_: self._close_update_dialog())
        box.append(close_btn)
        dialog.set_child(box)

        self._upd_icon_stack = icon_stack
        self._upd_title = title
        self._upd_detail = detail
        self._upd_close = close_btn
        dialog.connect("closed", self._on_update_dialog_closed)
        dialog.present(self)

        def worker() -> None:
            ok, info = update_ytdlp_via_pip()
            GLib.idle_add(self._on_update_finished, ok, info)

        threading.Thread(target=worker, name="zumo-update", daemon=True).start()

    def _on_update_finished(self, ok: bool, info: str) -> bool:
        dialog = self._update_dialog
        if dialog is None:
            return False
        if ok:
            self._upd_icon_stack.set_visible_child_name("ok")
            self._upd_title.set_label("yt-dlp actualizado")
            self._upd_detail.set_label(f"Versión {info} instalada. Reiniciando Zumo…")
            GLib.timeout_add(1500, self._restart_app)
        else:
            self._update_running = False
            self._upd_icon_stack.set_visible_child_name("error")
            self._upd_title.set_label("No se pudo actualizar")
            self._upd_detail.set_label(
                f"{info}\n\nTambién puedes actualizar el yt-dlp del sistema con:\n"
                "sudo pacman -Syu yt-dlp"
            )
            self._upd_detail.set_selectable(True)
            self._upd_close.set_visible(True)
            dialog.set_can_close(True)
        return False

    def _close_update_dialog(self) -> None:
        if self._update_dialog is not None:
            self._update_dialog.close()

    def _on_update_dialog_closed(self, *_args: Any) -> None:
        if not self._update_running:
            self._update_dialog = None

    def _restart_app(self) -> bool:
        if self._update_dialog is not None:
            self._update_dialog.set_can_close(True)
        try:
            os.execv(sys.executable, [sys.executable, *sys.argv])
        except Exception as exc:
            self._toast(f"No se pudo reiniciar: {exc}")
            self._update_running = False
            self._upd_close.set_visible(True)
        return False

    # ------------------------------------------------------------------ #
    # Acerca de
    # ------------------------------------------------------------------ #
    def _on_about(self) -> None:
        dialog = Adw.Dialog(content_width=520, content_height=520)
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Acerca de Zumo"))
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        icon = Gtk.Image.new_from_icon_name(APP_ID)
        icon.set_pixel_size(96)
        icon.set_halign(Gtk.Align.CENTER)
        box.append(icon)

        name = Gtk.Label(label=f"{APP_NAME} {APP_VERSION}")
        name.add_css_class("title-1")
        box.append(name)

        desc = Gtk.Label(
            label="Descarga vídeos y audio con yt-dlp.\nElige calidad, formato y modo (vídeo/audio) de forma sencilla.",
            justify=Gtk.Justification.CENTER, wrap=True)
        desc.add_css_class("dim-label")
        box.append(desc)

        # GitHub link
        gh_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER, margin_top=4)
        gh_icon_path = ASSETS_DIR / "github-mark.svg"
        if gh_icon_path.exists():
            try:
                gh_img = Gtk.Image.new_from_file(str(gh_icon_path))
                gh_img.set_pixel_size(20)
                gh_box.append(gh_img)
            except Exception:
                pass
        gh_btn = Gtk.Button(label="GitHub")
        gh_btn.add_css_class("pill")
        gh_btn.connect("clicked", lambda *_: _open_uri("https://github.com/carlosyoan99/zumo"))
        gh_box.append(gh_btn)
        box.append(gh_box)

        # Info
        info_group = Adw.PreferencesGroup(title="Información", margin_top=8)
        box.append(info_group)
        version_row = Adw.ActionRow(title="Versión de Zumo", subtitle=APP_VERSION)
        info_group.add(version_row)
        ytdlp_row = Adw.ActionRow(title="Versión de yt-dlp", subtitle=current_ytdlp_version())
        info_group.add(ytdlp_row)
        ffmpeg_row = Adw.ActionRow(title="ffmpeg", subtitle=("Disponible" if have_ffmpeg() else "No encontrado"))
        info_group.add(ffmpeg_row)
        deno_row = Adw.ActionRow(title="deno", subtitle=("Disponible" if shutil.which("deno") else "No encontrado (recomendado para YouTube)"))
        info_group.add(deno_row)

        # Debug info visible directly
        debug_group = Adw.PreferencesGroup(title="Información de depuración", margin_top=8)
        box.append(debug_group)
        debug_text = (
            f"Zumo {APP_VERSION}\n"
            f"yt-dlp {current_ytdlp_version()}\n"
            f"GTK {Gtk.MAJOR_VERSION}.{Gtk.MINOR_VERSION}.{Gtk.MICRO_VERSION}\n"
            f"libadwaita {Adw.MAJOR_VERSION}.{Adw.MINOR_VERSION}.{Adw.MICRO_VERSION}\n"
            f"Python {sys.version.split()[0]}\n"
            f"ffmpeg: {'sí' if have_ffmpeg() else 'no'}\n"
            f"deno: {'sí' if shutil.which('deno') else 'no'}\n"
            f"Carpeta vídeos: {self.cfg.get('download_dir_video','')}\n"
            f"Carpeta audio: {self.cfg.get('download_dir_audio','')}"
        )
        dbg_label = Gtk.Label(label=debug_text, xalign=0, selectable=True, wrap=True)
        dbg_label.add_css_class("monospace")
        dbg_label.add_css_class("dim-label")
        debug_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        debug_box.append(dbg_label)
        debug_group.add(debug_box)

        scrolled = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scrolled.set_child(box)
        toolbar.set_content(scrolled)
        dialog.set_child(toolbar)
        dialog.present(self)


class ZumoApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window: ZumoWindow | None = None
        self.connect("window-removed", self._on_window_removed)

    def do_activate(self) -> None:
        try:
            if self.window is None:
                self.window = ZumoWindow(self)
            self.window.present()
        except Exception:
            # Si la ventana quedó en mal estado, recrearla.
            try:
                self.window = ZumoWindow(self)
                self.window.present()
            except Exception as e:
                # No dejar proceso zombie sin ventana.
                print(f"Zumo: no se pudo crear la ventana: {e}", flush=True)
                self.quit()

    def _on_window_removed(self, _app: Adw.Application, _win: Gtk.Window) -> None:
        # Si no quedan ventanas, salir de verdad.
        if not self.get_windows():
            self.quit()


def main(argv: list[str] | None = None) -> int:
    Adw.init()
    try:
        Gtk.Window.set_default_icon_name(APP_ID)
    except Exception:
        pass
    app = ZumoApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
