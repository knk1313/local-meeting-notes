#!/bin/bash
set -euo pipefail

install=0
if [ "$#" -eq 1 ] && [ "$1" = "--install" ]; then
    install=1
elif [ "$#" -ne 0 ]; then
    echo "使い方: ./build.sh [--install]" >&2
    exit 1
fi

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
app="$here/build/Local Meeting Notes.app"

cd "$here"
swift build -c release
binary="$(swift build -c release --show-bin-path)/LocalMeetingNotes"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp "$binary" "$app/Contents/MacOS/LocalMeetingNotes"
# swift build はSDKの版に最低動作環境の版を書くため、ボタンやスイッチが古いmacOSの見た目になる。使ったSDKの版に直す
MIN_OS="$(vtool -show-build "$app/Contents/MacOS/LocalMeetingNotes" | awk '$1 == "minos" { print $2; exit }')"
vtool -set-build-version macos "$MIN_OS" "$(xcrun --sdk macosx --show-sdk-version)" -replace -output "$app/Contents/MacOS/LocalMeetingNotes" "$app/Contents/MacOS/LocalMeetingNotes"
cp "$here/Info.plist" "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :LMNProjectRoot \"$root\"" "$app/Contents/Info.plist"
codesign --force -s "${CODESIGN_IDENTITY:--}" "$app"
echo "作成しました: $app"

if [ "$install" -eq 1 ]; then
    rm -rf "/Applications/Local Meeting Notes.app"
    cp -R "$app" "/Applications/"
    echo "インストールしました: /Applications/Local Meeting Notes.app"
fi
