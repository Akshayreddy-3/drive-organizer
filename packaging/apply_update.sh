#!/bin/sh
# The current process has already verified the disk image against GitHub's release digest.
set -eu
while kill -0 "$DO_PID" 2>/dev/null; do sleep 1; done
work=$(dirname "$DO_UPDATE")
mount="$work/mount"
stage=""
cleanup() {
    status=$?
    /usr/bin/hdiutil detach "$mount" >/dev/null 2>&1 || true
    if [ -n "$stage" ] && [ -d "$stage/old.app" ] && [ ! -e "$DO_APP" ]; then
        mv "$stage/old.app" "$DO_APP"
    fi
    if [ -n "$stage" ] && [ ! -e "$stage/old.app" ]; then rm -rf "$stage"; fi
    rm -f "$DO_UPDATE"
    if [ "$status" -ne 0 ]; then /usr/bin/open "$DO_APP" || true; fi
}
trap cleanup EXIT
mkdir "$mount"
/usr/bin/hdiutil attach -readonly -nobrowse -mountpoint "$mount" "$DO_UPDATE"
source="$mount/Drive Organizer.app"
plist="$source/Contents/Info.plist"
[ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$plist")" = com.driveorganizer.app ]
[ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "$plist")" = "$DO_VERSION" ]
stage=$(mktemp -d "$(dirname "$DO_APP")/.drive-organizer-update.XXXXXX")
/usr/bin/ditto "$source" "$stage/new.app"
mv "$DO_APP" "$stage/old.app"
mv "$stage/new.app" "$DO_APP"
if /usr/bin/open "$DO_APP"; then
    rm -rf "$stage/old.app"
else
    mv "$DO_APP" "$stage/new.app"
    exit 1
fi
