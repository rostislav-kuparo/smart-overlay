#!/bin/bash
# Запуск с журналом в терминале — для отладки. Разрешения macOS в этом случае выдаются самому терминалу.
# Обычный запуск — Smart Overlay через Spotlight или из папки «Программы» в домашней папке.
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    echo "Run ./install.sh first."
    exit 1
fi
exec .venv/bin/python -m smart_overlay "$@"
