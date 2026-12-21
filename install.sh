#!/bin/bash
# Установка Smart Overlay на macOS: Python, виртуальное окружение, зависимости и Smart Overlay.app
# в ~/Applications (после этого программа находится через Spotlight).
#
#   ./install.sh               — установить или обновить
#   ./install.sh --uninstall   — убрать Smart Overlay.app (настройки в ~/Library/Application Support/SmartOverlay остаются)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/Applications/Smart Overlay.app"
BUNDLE_ID="io.github.rostislav-kuparo.smart-overlay"
MLX_WHISPER="mlx-whisper==0.4.3"

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf "$APP"
    tccutil reset ScreenCapture "$BUNDLE_ID" >/dev/null 2>&1 || true
    echo "Smart Overlay.app удалён. Настройки остались в ~/Library/Application Support/SmartOverlay"
    exit 0
fi

if [ "$(sw_vers -productVersion | cut -d. -f1)" -lt 14 ]; then
    echo "Нужна macOS 14 или новее." >&2
    exit 1
fi
if ! xcode-select -p >/dev/null 2>&1; then
    echo "Нужны инструменты командной строки Apple. Выполните: xcode-select --install — и запустите установку снова." >&2
    exit 1
fi

python_is_suitable() {
    "$1" -c 'import sys; sys.exit(not (3, 11) <= sys.version_info[:2] <= (3, 13))' 2>/dev/null
}

# Python 3.11–3.13 из системы, а если его нет — свой 3.12 внутри папки проекта (ничего не ставим в систему)
find_python() {
    local candidate
    for candidate in python3.12 python3.13 python3.11 python3; do
        if command -v "$candidate" >/dev/null && python_is_suitable "$candidate"; then
            command -v "$candidate"
            return
        fi
    done
    echo "Подходящего Python нет — скачиваю Python 3.12 в папку проекта..." >&2
    /usr/bin/python3 -m venv "$ROOT/.python/bootstrap" >&2
    "$ROOT/.python/bootstrap/bin/python" -m pip install --quiet --disable-pip-version-check uv >&2
    UV_PYTHON_INSTALL_DIR="$ROOT/.python" "$ROOT/.python/bootstrap/bin/python" -m uv python install --no-bin 3.12 >&2
    UV_PYTHON_INSTALL_DIR="$ROOT/.python" "$ROOT/.python/bootstrap/bin/python" -m uv python find --managed-python 3.12
}

PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    echo "Создаю виртуальное окружение..."
    "$(find_python)" -m venv "$ROOT/.venv"
fi

echo "Устанавливаю зависимости (в первый раз около 1 ГБ)..."
"$PYTHON" -m pip install --quiet --disable-pip-version-check --upgrade pip
"$PYTHON" -m pip install --quiet --disable-pip-version-check --editable "$ROOT"
if [ "$(uname -m)" = "arm64" ]; then
    # Без зависимостей: mlx-whisper тянет torch (~600 МБ) только ради конвертации моделей, а она здесь не нужна.
    # Всё остальное, что ему нужно, перечислено в pyproject.toml.
    "$PYTHON" -m pip install --quiet --disable-pip-version-check --no-deps "$MLX_WHISPER"
fi

# Окна рисует Electron. Node.js нужен только для установки: берём из системы (22.12 или новее), иначе — свой в папке проекта
node_is_suitable() {
    command -v npm >/dev/null && node -e 'const [a, b] = process.versions.node.split(".").map(Number); process.exit(a > 22 || (a === 22 && b >= 12) ? 0 : 1)' 2>/dev/null
}
if ! node_is_suitable; then
    if [ ! -x "$ROOT/.node/bin/npm" ]; then
        echo "Подходящего Node.js нет — скачиваю в папку проекта..."
        "$PYTHON" -m pip install --quiet --disable-pip-version-check nodeenv setuptools
        "$PYTHON" -m nodeenv --prebuilt --node=lts "$ROOT/.node"
    fi
    export PATH="$ROOT/.node/bin:$PATH"
fi
echo "Устанавливаю Electron (в первый раз около 120 МБ)..."
(cd "$ROOT/electron" && npm ci --no-audit --no-fund --loglevel=error && node node_modules/electron/install.js)

echo "Собираю Smart Overlay.app..."
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
mkdir -p "$BUILD/Smart Overlay.app/Contents/MacOS" "$BUILD/Smart Overlay.app/Contents/Resources"
CONTENTS="$BUILD/Smart Overlay.app/Contents"

clang -fobjc-arc -O2 -mmacosx-version-min=14.0 -framework Cocoa "$ROOT/macos/launcher.m" -o "$CONTENTS/MacOS/SmartOverlay"

mkdir "$BUILD/icon.iconset"
for size in 16 32 128 256; do
    sips -s format png -z "$size" "$size" "$ROOT/smart_overlay/assets/icon.png" \
        --out "$BUILD/icon.iconset/icon_${size}x${size}.png" >/dev/null
done
for size in 32 64 256 512; do
    half=$((size / 2))
    sips -s format png -z "$size" "$size" "$ROOT/smart_overlay/assets/icon.png" \
        --out "$BUILD/icon.iconset/icon_${half}x${half}@2x.png" >/dev/null
done
iconutil -c icns "$BUILD/icon.iconset" -o "$CONTENTS/Resources/icon.icns"

cat > "$CONTENTS/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>Smart Overlay</string>
    <key>CFBundleDisplayName</key><string>Smart Overlay</string>
    <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
    <key>CFBundleExecutable</key><string>SmartOverlay</string>
    <key>CFBundleIconFile</key><string>icon</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>0.2.0</string>
    <key>CFBundleLocalizations</key><array><string>en</string><string>ru</string><string>uk</string></array>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
plutil -insert SmartOverlayRoot -string "$ROOT" "$CONTENTS/Info.plist"
codesign --force --sign - --identifier "$BUNDLE_ID" "$BUILD/Smart Overlay.app" 2>/dev/null

# macOS привязывает разрешение к подписи этой сборки. Если сборка изменилась, старая запись остаётся в настройках,
# но к новой не относится: галочка стоит, а доступа нет и повторного запроса тоже. Поэтому такую запись убираем.
if [ -d "$APP" ] && [ "$(codesign -dr - "$APP" 2>&1 | tail -1)" != "$(codesign -dr - "$BUILD/Smart Overlay.app" 2>&1 | tail -1)" ]; then
    tccutil reset ScreenCapture "$BUNDLE_ID" >/dev/null 2>&1 || true
    echo "Приложение изменилось: при следующем запуске macOS снова попросит разрешение на запись."
fi

mkdir -p "$HOME/Applications"
rm -rf "$APP"
mv "$BUILD/Smart Overlay.app" "$APP"

echo
echo "Готово: $APP"
echo "Наберите «Smart Overlay» в Spotlight (⌘ + пробел). При первом запуске macOS попросит разрешение"
echo "«Запись экрана и системного звука» — без него программа не слышит звук и не делает скриншоты."
