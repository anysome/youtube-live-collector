#!/bin/sh
# 构建「解压即用」可运行包：把 requirements.txt 的生产依赖离线装进 vendor/，
# 与源码、manifest、文档一起打进 dist/。构建期需要 wheels/，运行期不联网、不 pip install。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

WHEELS="$ROOT/wheels"
if [ ! -d "$WHEELS" ]; then
    echo "缺少 wheels/；请先同步离线依赖：python3 -m pip download -r requirements.txt -d wheels" >&2
    exit 1
fi

rm -rf vendor dist
mkdir -p vendor dist/youtube-live-collector

python3 -m pip install --no-compile --no-index --find-links="$WHEELS" --target vendor -r requirements.txt

cp manifest.json collector.py requirements.txt README.md dist/youtube-live-collector/
cp -R docs dist/youtube-live-collector/docs
cp -R tests dist/youtube-live-collector/tests
cp -R vendor dist/youtube-live-collector/vendor

tar -czf dist/youtube-live-collector.tar.gz -C dist youtube-live-collector
echo "release package: dist/youtube-live-collector.tar.gz"
