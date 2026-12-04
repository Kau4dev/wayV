#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_SHARE_DIR="$HOME/.local/share/wayv"
BIN_DIR="$HOME/.local/bin"
BIN_PATH="$BIN_DIR/wayv"
AUTOSTART_DIR="$HOME/.config/autostart"
AUTOSTART_FILE="$AUTOSTART_DIR/wayv.desktop"
EXT_UUID="wayv-bridge@wayv.local"
EXT_SRC="$PROJECT_DIR/extension/$EXT_UUID"
EXT_DEST="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

echo "==> [1/6] Verificando dependências do sistema (GTK4, libadwaita, PyGObject, wl-clipboard)..."
if command -v dpkg >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
    REQUIRED_PKGS=(python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 wl-clipboard)
    MISSING_PKGS=()
    for pkg in "${REQUIRED_PKGS[@]}"; do
        if ! dpkg -s "$pkg" >/dev/null 2>&1; then
            MISSING_PKGS+=("$pkg")
        fi
    done

    if (( ${#MISSING_PKGS[@]} > 0 )); then
        echo "Instalando pacotes ausentes: ${MISSING_PKGS[*]}"
        sudo apt-get update
        sudo apt-get install -y "${MISSING_PKGS[@]}"
    else
        echo "Todas as dependências já estão instaladas."
    fi
else
    echo "Aviso: dpkg/apt-get não encontrados; certifique-se de ter Python 3.12+, PyGObject, GTK4, libadwaita e wl-clipboard instalados."
fi

echo "==> [2/6] Instalando código da aplicação em $APP_SHARE_DIR..."
rm -rf "$APP_SHARE_DIR"
mkdir -p "$APP_SHARE_DIR"
cp -a --no-preserve=ownership "$PROJECT_DIR/src" "$APP_SHARE_DIR/src"
find "$APP_SHARE_DIR" -type d -exec chmod 755 {} +
find "$APP_SHARE_DIR" -type f -exec chmod 644 {} +

echo "==> [3/6] Criando launcher seguro em $BIN_PATH..."
mkdir -p "$BIN_DIR"
MAIN_PY="$APP_SHARE_DIR/src/main.py"
printf -v QUOTED_MAIN '%q' "$MAIN_PY"
{
    printf '#!/usr/bin/env bash\n'
    printf 'exec python3 %s "$@"\n' "$QUOTED_MAIN"
} > "$BIN_PATH"
chmod 700 "$BIN_PATH"

echo "==> [4/6] Instalando autostart em $AUTOSTART_FILE..."
mkdir -p "$AUTOSTART_DIR"
python3 - "$PROJECT_DIR/packaging/wayv.desktop" "$AUTOSTART_FILE" "$BIN_PATH" <<'PY'
import sys

src, dst, bin_path = sys.argv[1:4]
escaped = (
    bin_path.replace("\\", "\\\\")
    .replace('"', '\\"')
    .replace("`", "\\`")
    .replace("$", "\\$")
    .replace("%", "%%")
)
with open(src, "r", encoding="utf-8") as f:
    content = f.read().replace("__WAYV_BIN__", f'"{escaped}"')
with open(dst, "w", encoding="utf-8") as f:
    f.write(content)
PY
chmod 644 "$AUTOSTART_FILE"

echo "==> [5/6] Instalando extensão GNOME Shell ($EXT_UUID)..."
mkdir -p "$(dirname "$EXT_DEST")"
rm -rf "$EXT_DEST"
cp -a --no-preserve=ownership "$EXT_SRC" "$EXT_DEST"
find "$EXT_DEST" -type d -exec chmod 755 {} +
find "$EXT_DEST" -type f -exec chmod 644 {} +

if command -v gnome-extensions >/dev/null 2>&1; then
    if gnome-extensions enable "$EXT_UUID" >/dev/null 2>&1; then
        echo "Extensão $EXT_UUID habilitada."
    else
        echo "Aviso: o GNOME Shell só reconhecerá a nova extensão após encerrar a sessão e entrar novamente."
        echo "Depois de entrar novamente, execute (se necessário): gnome-extensions enable $EXT_UUID"
    fi
fi

echo "==> [6/6] Configurando atalho global Super + V no GNOME..."
if command -v gsettings >/dev/null 2>&1; then
    # Remove <Super>v do toggle-message-tray preservando <Super>m e demais atalhos
    CURRENT_TRAY="$(gsettings get org.gnome.shell.keybindings toggle-message-tray)"
    UPDATED_TRAY="$(python3 - "$CURRENT_TRAY" <<'PY'
import ast, sys
raw = sys.argv[1].strip()
if raw.startswith("@as"):
    raw = raw[3:].strip()
bindings = ast.literal_eval(raw) if raw else []
filtered = [b for b in bindings if b != "<Super>v"]
if not filtered:
    filtered = ["<Super>m"]
print(repr(filtered))
PY
)"
    gsettings set org.gnome.shell.keybindings toggle-message-tray "$UPDATED_TRAY"

    # Registra atalho personalizado apontando para ~/.local/bin/wayv --toggle
    CUSTOM_PATH="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/wayv/"
    CURRENT_CUSTOM="$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings)"
    UPDATED_CUSTOM="$(python3 - "$CURRENT_CUSTOM" "$CUSTOM_PATH" <<'PY'
import ast, sys
raw = sys.argv[1].strip()
target = sys.argv[2]
if raw.startswith("@as"):
    raw = raw[3:].strip()
paths = ast.literal_eval(raw) if raw else []
if target not in paths:
    paths.append(target)
print(repr(paths))
PY
)"
    gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$UPDATED_CUSTOM"

    GSETTINGS_CMD="$(python3 -c 'import shlex, sys; print(f"{shlex.quote(sys.argv[1])} --toggle")' "$BIN_PATH")"
    SCHEMA="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$CUSTOM_PATH"
    gsettings set "$SCHEMA" name "WayV"
    gsettings set "$SCHEMA" command "$GSETTINGS_CMD"
    gsettings set "$SCHEMA" binding "<Super>v"
    echo "Atalho Super + V configurado para: $GSETTINGS_CMD"
else
    echo "Aviso: gsettings não encontrado; configure o atalho manualmente para \"$BIN_PATH\" --toggle."
fi

echo
echo "Instalação concluída!"
echo "Próximos passos:"
echo "  1. Encerre a sessão (logout) e entre novamente no Ubuntu para ativar a extensão atualizada e o autostart."
echo "  2. Para testar imediatamente nesta sessão sem reiniciar:"
echo "     \"$BIN_PATH\" --daemon &"
echo "     \"$BIN_PATH\" --toggle"
