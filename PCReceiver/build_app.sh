#!/usr/bin/env bash
# Builds a standalone app for macOS / Linux:  dist/USBKeyboardReceiver (+ platform-tools)
set -euo pipefail
cd "$(dirname "$0")"

python3 -m pip install -r requirements.txt pyinstaller

if [ ! -x platform-tools/adb ]; then
  case "$(uname -s)" in
    Darwin) OS=darwin ;;
    *)      OS=linux ;;
  esac
  curl -L -o platform-tools.zip "https://dl.google.com/android/repository/platform-tools-latest-${OS}.zip"
  unzip -oq platform-tools.zip && rm platform-tools.zip
fi

python3 -m PyInstaller --noconfirm --clean --onefile --windowed --name USBKeyboardReceiver pc_keyboard_receiver.py
cp -R platform-tools dist/platform-tools
echo "DONE -> $(pwd)/dist  (keep platform-tools next to the app)"
