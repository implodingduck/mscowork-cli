#!/bin/sh
set -eu

app_dir=$(CDPATH= cd -P "$(dirname "$0")" && pwd)

if [ "$#" -gt 0 ]; then
    case "$1" in
        -*) ;;
        *) set -- --har "$@" ;;
    esac
fi

if [ -x "$app_dir/.venv/bin/python" ]; then
    python="$app_dir/.venv/bin/python"
else
    python=python3
fi

if [ -z "${PLAYWRIGHT_NODEJS_PATH:-}" ] && command -v node >/dev/null 2>&1; then
    driver=$("$python" -c 'from playwright._impl._driver import compute_driver_executable; print(compute_driver_executable()[0])' 2>/dev/null || true)
    if [ -n "$driver" ] && ! "$driver" --version >/dev/null 2>&1; then
        PLAYWRIGHT_NODEJS_PATH=$(command -v node)
        export PLAYWRIGHT_NODEJS_PATH
    fi
fi

exec "$python" "$app_dir/cowork_tui.py" "$@"
