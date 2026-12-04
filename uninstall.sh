#!/usr/bin/env bash
set -euo pipefail

APP_SHARE_DIR="$HOME/.local/share/wayv"
BIN_PATH="$HOME/.local/bin/wayv"
AUTOSTART_FILE="$HOME/.config/autostart/wayv.desktop"
EXT_UUID="wayv-bridge@wayv.local"
EXT_DEST="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/wayv"

echo "==> [1/4] Encerrando processos WayV em execução..."
pkill -f "wayv/src/main.py" >/dev/null 2>&1 || true
pkill -f "wayv/src/main.py" >/dev/null 2>&1 || true

echo "==> [2/4] Removendo extensão GNOME Shell ($EXT_UUID)..."
if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions disable "$EXT_UUID" >/dev/null 2>&1 || true
fi
rm -rf "$EXT_DEST" "$RUNTIME_DIR"

echo "==> [3/4] Removendo arquivos instalados e autostart..."
rm -rf "$APP_SHARE_DIR" "$BIN_PATH" "$AUTOSTART_FILE"

echo "==> [4/4] Restaurando atalhos GNOME..."
if command -v gsettings >/dev/null 2>&1; then
    CUSTOM_PATH="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/wayv/"
    CURRENT_CUSTOM="$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings)"
    UPDATED_CUSTOM="$(python3 - "$CURRENT_CUSTOM" "$CUSTOM_PATH" <<'PY'
import ast, sys
raw = sys.argv[1].strip()
target = sys.argv[2]
if raw.startswith("@as"):
    raw = raw[3:].strip()
paths = ast.literal_eval(raw) if raw else []
filtered = [p for p in paths if p != target]
print("@as []" if not filtered else repr(filtered))
PY
)"
    gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$UPDATED_CUSTOM"
    gsettings reset-recursively "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$CUSTOM_PATH" >/dev/null 2>&1 || true

    CURRENT_TRAY="$(gsettings get org.gnome.shell.keybindings toggle-message-tray)"
    RESTORED_TRAY="$(python3 - "$CURRENT_TRAY" <<'PY'
import ast, sys
raw = sys.argv[1].strip()
if raw.startswith("@as"):
    raw = raw[3:].strip()
bindings = ast.literal_eval(raw) if raw else []
if "<Super>v" not in bindings:
    bindings.insert(0, "<Super>v")
print(repr(bindings))
PY
)"
    gsettings set org.gnome.shell.keybindings toggle-message-tray "$RESTORED_TRAY"
fi

echo "WayV removido com sucesso."
