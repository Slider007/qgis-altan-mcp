#!/bin/sh
# Собирает dist/altan_mcp-<версия>.zip для «Модули → Установить из ZIP».
set -e
cd "$(dirname "$0")"
VERSION=$(sed -n 's/^version=//p' altan_mcp/metadata.txt)
mkdir -p dist
ZIP="dist/altan_mcp-$VERSION.zip"
rm -f "$ZIP"
zip -qr "$ZIP" altan_mcp -x '*__pycache__*' '*.pyc' '*.DS_Store'
echo "$ZIP"
