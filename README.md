# Zumo

Aplicación de escritorio (GTK 4 + libadwaita) para descargar vídeo y audio con [yt-dlp](https://github.com/yt-dlp/yt-dlp).

## Funciones

- Pegar enlace y analizar información del vídeo (título, miniatura, duración, calidades reales).
- Modos: **Vídeo + audio**, **Solo audio**, **Solo vídeo**.
- Calidad: mejor disponible + resoluciones detectadas (incluye 1440p/2160p cuando existen).
- Formatos: vídeo `MP4`/`MKV`; audio `MP3`, `M4A`, `Opus`, `FLAC`.
- Playlists (completa o solo el primer vídeo).
- Cola de descargas con límite de descargas simultáneas.
- Progreso real (%, velocidad, ETA), cancelar, abrir archivo/carpeta.
- Opciones de día a día: recordar última calidad/formato, notificación al terminar, abrir carpeta al terminar, limpiar completadas.
- Metadatos/miniatura incrustados y subtítulos en español (opcional).
- Cookies del navegador o archivo `cookies.txt` (útil cuando YouTube pide verificación anti-bot).
- Aviso de actualizaciones de yt-dlp y actualización desde la app (sin sudo, en el perfil del usuario).

## Requisitos (Linux)

- Python 3.10+
- GTK 4 y libadwaita (`python3-gobject`, `gtk4`, `libadwaita`)
- `yt-dlp`
- `ffmpeg` (para unir vídeo/audio y convertir formatos)
- `deno` recomendado (lo usa yt-dlp para YouTube)

### Arch Linux / CachyOS

```bash
sudo pacman -S python-gobject gtk4 libadwaita yt-dlp ffmpeg deno
```

### Debian / Ubuntu

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 ffmpeg
python3 -m pip install -U "yt-dlp[default]"
```

> Los nombres de paquetes pueden variar según la distro. El requisito clave es tener PyGObject con GTK4/Adw y `yt-dlp` + `ffmpeg` en el sistema.

## Instalar (usuario actual)

```bash
git clone https://github.com/carlosyoan99/zumo.git
cd zumo
./install.sh
```

Esto instala el lanzador en `~/.local/bin/zumo`, el icono y el acceso `.desktop` en `~/.local/share/applications/`.

## Ejecutar sin instalar

```bash
python3 zumo.py
```

## Cómo compartirlo / compilarlo para otra plataforma

Zumo es una app Python + GTK4/libadwaita (no es un binario nativo). La forma más fiable de compartirla es:

1. **Compartir el código** (este repositorio) y que la otra persona instale las dependencias de su distro (ver arriba). Funciona en Linux con GTK4/libadwaita.
2. **Flatpak** (recomendado para distribución Linux): empaquetaría dependencias y sería lo más “instalable”, pero requiere crear un manifiesto Flatpak.
3. **PyInstaller**: puede generar un ejecutable, pero con GTK4/libadwaita suele ser frágil y depende de bibliotecas del sistema; no es la opción recomendada para esta app.

No hay soporte nativo para Windows/macOS tal cual (depende de GTK4/libadwaita). Para esas plataformas lo ideal sería un port específico.

## Estructura

- `zumo.py` — punto de entrada (prefiere la copia privada de yt-dlp si es más nueva).
- `zumo_core.py` — análisis, formatos, descargas, cola de trabajo, actualización de yt-dlp.
- `zumo_ui.py` — interfaz GTK4/libadwaita.
- `install.sh` — instalación por usuario.

## Seguridad y dependencias

- Zumo no usa `shell=True` ni ejecuta comandos construidos desde la URL; las llamadas externas se hacen con argumentos separados (`yt-dlp`, `ffmpeg`, `ffprobe`, `notify-send`, `xdg-open`).
- La plantilla de nombre es avanzada: se valida para evitar rutas absolutas y `..`.
- La actualización de yt-dlp desde la app se instala en el perfil del usuario (`~/.local/share/zumo/pylibs`), sin `sudo`.
- Dependencias del sistema: Python 3 + PyGObject/GTK4/libadwaita, `yt-dlp`, `ffmpeg` (y `deno` recomendado para YouTube). Mantén `yt-dlp` actualizado.

## Nota legal

Usa esta herramienta solo para contenido que tengas derecho a descargar y respetando los términos de cada plataforma.
