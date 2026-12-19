#!/usr/bin/env bash
# Only run in a disposable, unprivileged Linux CI account under Xvfb.
set -euo pipefail
format=$1
tag=$2
id=io.github.JSchoreels.AnkiFSRS7
package="$PWD/out/linux-bundles/anki-$tag-linux-$(uname -m).$format"
case "$format" in
    AppImage)
        export XDG_DATA_HOME="$(mktemp -d "$RUNNER_TEMP/Anki Data.XXXXXXXX")"
        data="$XDG_DATA_HOME/AnkiFSRS7-AppImage"
        run=("$package" --appimage-extract-and-run)
        ;;
    flatpak)
        flatpak install --user -y --noninteractive --bundle "$package"
        flatpak run --command=mpv "$id" --version
        flatpak run --command=lame "$id" --version
        data="$HOME/.var/app/$id/data/AnkiFSRS7-Flatpak"
        run=(flatpak run "$id")
        ;;
    *) exit 1 ;;
esac
test ! -e "$data"
# Keep first-run network prompts out of this disposable profile.
export https_proxy=http://127.0.0.1:9
"${run[@]}" --version | grep -Fx "Anki ${tag%%.build.*}"
mkdir -p "$data/addons21/package_smoke"
cp "$(dirname "$0")/smoke_addon.py" "$data/addons21/package_smoke/__init__.py"
"${run[@]}" --lang en > "$RUNNER_TEMP/anki.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; cat "$RUNNER_TEMP/anki.log"' EXIT
# Select English in the first-run dialog and confirm the selection.
language=$(xdotool search --sync --onlyvisible --limit 1 --name '^Anki$')
xdotool windowfocus "$language" key Return
while kill -0 "$pid" 2>/dev/null; do
    confirm=$(xdotool search --onlyvisible --name '^Anki$' | grep -vx "$language" | head -1 || true)
    if [[ -n "$confirm" ]]; then
        xdotool windowfocus "$confirm" key Left Return
        break
    fi
    sleep 0.2
done
wait "$pid"
trap - EXIT
cat "$RUNNER_TEMP/anki.log"
if grep -q '^Traceback' "$RUNNER_TEMP/anki.log"; then exit 1; fi
grep -Fx "$tag" "$data/smoke-ok"
sha256sum "$package"
