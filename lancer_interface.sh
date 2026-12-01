#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if command -v python3 >/dev/null 2>&1; then
    exec python3 unchk_offline.py --gui
elif command -v python >/dev/null 2>&1; then
    exec python unchk_offline.py --gui
else
    echo "Erreur : Python 3 n'est pas installé. Installe Python 3 puis relance ce script."
    exit 1
fi
