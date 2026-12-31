#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .runtime/tmp
export TMPDIR="$PWD/.runtime/tmp"
if [[ ! -x .venv/bin/uvicorn ]]; then
    interpreter="${PYTHON_BIN:-python3}"
    "$interpreter" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "请设置 PYTHON_BIN 为 Python 3.10 或更高版本的路径")'
    "$interpreter" -m venv .venv
fi
if [[ ! -x .venv/bin/uvicorn ]] || ! .venv/bin/python -c 'import httpx, numpy; from sherpa_onnx import ForcedAligner' 2>/dev/null; then
    PIP_CACHE_DIR="$PWD/.runtime/pip-cache" .venv/bin/python -m pip install -r requirements.txt
fi
if [[ ! -s .runtime/models/zh-aishell3-pinyin/final.alimdl ]]; then
    mkdir -p .runtime/models
    (
        flock 9
        [[ ! -s .runtime/models/zh-aishell3-pinyin/final.alimdl ]] || exit 0
        staging=$(mktemp -d .runtime/models/.download-XXXXXX)
        trap 'rm -rf "$staging"' EXIT
        curl -fLsS --retry 2 --max-time 120 -o "$staging/model.tar.bz2" https://github.com/k2-fsa/sherpa-onnx/releases/download/fa-models/zh-aishell3-pinyin.tar.bz2
        echo "ed74fc6ab0bd051c24765dd79f5b28e83b95684e98940a3c42c86713c699d333  $staging/model.tar.bz2" | sha256sum -c -
        tar xjf "$staging/model.tar.bz2" -C "$staging"
        mv "$staging/zh-aishell3-pinyin" .runtime/models/
    ) 9>.runtime/models/.install.lock
fi
case "${1:-http}" in
    http)
        exec .venv/bin/uvicorn app:app --host "${DEMO_HOST:-127.0.0.1}" --port "${DEMO_PORT:-8796}" --ws-max-size 65536 --timeout-graceful-shutdown 8 ;;
    https)
        address=${DEMO_IP:-$(hostname -I | awk '{print $1}')}
        crt=.runtime/demo.crt
        key=.runtime/demo.key
        if [[ ! -s "$key" || ! -s "$crt" ]] || ! openssl x509 -in "$crt" -checkend 86400 -noout >/dev/null || ! openssl x509 -in "$crt" -checkip "$address" -noout | grep -q 'does match'; then
            openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj '/CN=FD Front Demo' -addext "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:$address" -keyout "$key" -out "$crt"
        fi
        echo "https://$address:${DEMO_HTTPS_PORT:-9446}/"
        exec .venv/bin/uvicorn app:app --host "${DEMO_HOST:-0.0.0.0}" --port "${DEMO_HTTPS_PORT:-9446}" --ws-max-size 65536 --timeout-graceful-shutdown 8 --ssl-keyfile "$key" --ssl-certfile "$crt" ;;
    *) echo "用法：./run.sh [http|https]" >&2; exit 2 ;;
esac
