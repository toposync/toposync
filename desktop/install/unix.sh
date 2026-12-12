#!/bin/sh
set -eu
umask 077
case "$(uname -s)-$(uname -m)" in
 Darwin-arm64) platform=mac ;;
 Linux-x86_64) platform=linux ;;
 *) echo 'Unsupported platform / Sistema incompatível'; exit 1 ;;
esac
[ "$platform" = "@PLATFORM@" ] || exit 1
base="$HOME/.local/opt/toposync-desktop"
mkdir -p "$base"
stage=$(mktemp -d "$base/@STAGE@.XXXXXXXX")
echo 'Preparing Toposync / Preparando Toposync'
tail -n +@LINE@ "$0" >"$stage/payload.tgz"
if [ "$platform" = mac ]; then sum=$(shasum -a 256 <"$stage/payload.tgz")
else sum=$(sha256sum <"$stage/payload.tgz"); fi
[ "${sum%% *}" = "@DIGEST@" ] || { echo 'Invalid download / Download inválido'; exit 1; }
tar -xzf "$stage/payload.tgz" -C "$stage"
rm "$stage/payload.tgz"
python="$stage/python/bin/python3"
"$python" -I -B -m toposync_desktop.check
"$python" -I -B "$stage/setup.py"
if [ "${1:-}" != --no-open ]; then
    if [ "$platform" = mac ]; then open "$HOME/Applications/Toposync Desktop.app"
    else nohup "$base/current/start" </dev/null >/dev/null 2>&1 & fi
fi
exit 0
