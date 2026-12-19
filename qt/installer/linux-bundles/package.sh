#!/usr/bin/env bash
# Package the regular Briefcase archive. Run on a native Linux runner.
set -euo pipefail

format=$1
tag=$2
commit=$3
arch=$(uname -m)
id=io.github.JSchoreels.AnkiFSRS7
src=$(realpath "$(dirname "$0")")
name="anki-$tag-linux-$arch"
archive=$(realpath "out/installer/dist/$name.tar.zst")
dest="$PWD/out/linux-bundles"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
app=prefix/lib/anki
mkdir -p "$app" prefix/bin prefix/share/applications "$dest"
tar --zstd -xf "$archive" -C "$app" --strip-components=1 --no-same-owner
test -x "$app/anki"
test ! -e "$app/anki-portable"
"$app/python/bin/python3" -I -c '
import runpy, sys
info = runpy.run_path(sys.argv[1])
if info["artifact_version"] != sys.argv[2] or not sys.argv[3].startswith(info["buildhash"]) or len(info["buildhash"]) < 8:
    sys.exit("Linux archive version or commit mismatch")
' "$app/app_packages/anki/buildinfo.pyc" "$tag" "$commit"

# Keep the release's app intact except for its installer-only update handler.
test -f "$app/app_packages/aqt/update.pyc"
rm "$app/app_packages/aqt/update.pyc" "$app/install.sh" "$app/uninstall.sh"
install -m644 "$src/update.py" "$app/app_packages/aqt/update.py"
install -m755 "$src/launch" prefix/bin/anki-fsrs7
cat > "prefix/share/applications/$id.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Anki FSRS7 ($format)
Exec=anki-fsrs7 %f
Icon=$id
Categories=Education;Languages;Qt;
Terminal=false
EOF
desktop-file-validate "prefix/share/applications/$id.desktop"
icon="prefix/share/icons/hicolor/176x176/apps/$id.png"
install -Dm644 "$app/anki.png" "$icon"

case "$format" in
    AppImage)
        # Ship the less common Qt dependencies with their distribution notices.
        # Leave graphics drivers, libc and the audio players to the desktop.
        for pkg in libwebpdemux2 libsharpyuv0 libwebp7 libminizip1t64 \
            libxcb-cursor0 libxcb-image0 libxcb-keysyms1 libxcb-icccm4 \
            libxcb-xinerama0 libxcb-render-util0 libxcb-util1; do
            library=$(dpkg-query -L "$pkg" | grep -E '/lib[^/]*\.so\.[0-9]+$')
            cp -L "$library" prefix/lib/
            install -Dm644 "/usr/share/doc/$pkg/copyright" "prefix/share/doc/$pkg/copyright"
        done
        case "$arch" in
            x86_64) sha=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d ;;
            aarch64) sha=00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444 ;;
            *) exit 1 ;;
        esac
        curl -fLsS --retry 3 "https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-$arch" -o runtime
        echo "$sha  runtime" | sha256sum -c -
        cp "prefix/share/applications/$id.desktop" prefix/
        cp "$icon" prefix/
        ln -s "$id.png" prefix/.DirIcon
        ln -s bin/anki-fsrs7 prefix/AppRun
        mksquashfs prefix filesystem -noappend -all-root -comp zstd -no-progress
        cat runtime filesystem > "$name.AppImage"
        chmod +x "$name.AppImage"
        ;;
    flatpak)
        # Use the runtime's matching Qt and Flatpak-aware Chromium sandbox.
        rm -r "$app/app_packages/PyQt6/Qt6"
        install -m755 "$src/mpv" prefix/bin/mpv
        cp "$src/flatpak.yml" .
        flatpak-builder --user --install-deps-from=flathub --disable-rofiles-fuse \
            --repo=repo build flatpak.yml
        flatpak build-bundle --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo \
            repo "$name.flatpak" "$id" stable
        ;;
    *) exit 1 ;;
esac
mv "$name.$format" "$dest/"
