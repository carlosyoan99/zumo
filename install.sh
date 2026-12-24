#!/usr/bin/env bash
# Instala Zumo para el usuario actual: icono, lanzador en ~/.local/bin y archivo .desktop.
# No necesita sudo y no toca nada del sistema.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ID="com.carlosyoan.Zumo"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_DIR="$HOME/.local/bin"
DOWNLOADS_DIR="${ZUMO_DOWNLOAD_DIR:-$HOME/Videos/Descargas}"

mkdir -p "$DATA_HOME/icons/hicolor/scalable/apps" "$DATA_HOME/applications" "$DATA_HOME/zumo" "$BIN_DIR" "$DOWNLOADS_DIR"

# Icono
install -Dm644 "$PROJECT_DIR/assets/$APP_ID.svg" "$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg"

# Lanzador de terminal
cat > "$BIN_DIR/zumo" <<LAUNCHER
#!/usr/bin/env bash
exec python3 "$PROJECT_DIR/zumo.py" "\$@"
LAUNCHER
chmod +x "$BIN_DIR/zumo"

# Acceso de escritorio (para lanzadores de aplicaciones)
cat > "$DATA_HOME/applications/$APP_ID.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Zumo
GenericName=Descargador de vídeo y audio
Comment=Descarga vídeos, audio y playlists con yt-dlp
Exec=$BIN_DIR/zumo
Icon=$APP_ID
Terminal=false
Categories=AudioVideo;Video;Network;
Keywords=video;audio;descargar;download;yt-dlp;playlist;
StartupNotify=true
StartupWMClass=$APP_ID
DESKTOP

update-desktop-database "$DATA_HOME/applications" >/dev/null 2>&1 || true
gtk-update-icon-cache -q -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true

echo "Zumo instalado."
echo "  Lánzalo con: zumo   (o desde el menú de aplicaciones: Zumo)"
echo "  Proyecto:    $PROJECT_DIR"
echo "  Descargas:   $DOWNLOADS_DIR"
