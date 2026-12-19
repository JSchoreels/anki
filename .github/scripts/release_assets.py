# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Desktop packages shared by release downloads and local draft verification."""

from typing import NamedTuple


class LinuxBundle(NamedTuple):
    artifact: str
    filename: str
    label: str


def linux_bundles(tag: str) -> list[LinuxBundle]:
    return [
        LinuxBundle(
            f"experimental-{key}-{extension}",
            f"anki-{tag}-{platform.target}.{extension}",
            f"{label} ({platform.target.removeprefix('linux-')})",
        )
        for key, platform in PLATFORMS.items()
        if platform.system == "Linux"
        for extension, label in (("AppImage", "AppImage"), ("flatpak", "Flatpak"))
    ]


class Platform(NamedTuple):
    system: str
    processor: str
    job: str
    target: str
    installer: str
    portable: str

    def filenames(self, tag: str) -> tuple[str, str]:
        return (
            f"anki-{tag}-{self.target}.{self.installer}",
            f"anki-{tag}-portable-{self.target}.{self.portable}",
        )


# Keys match the installer-* and portable-* Actions artifacts.
PLATFORMS = {
    "windows": Platform(
        "Windows",
        "Intel / AMD (x64)",
        "build-and-sign-windows",
        "win-x64",
        "msi",
        "zip",
    ),
    "windows-arm": Platform(
        "Windows", "ARM64", "sign-msi-windows-arm", "win-arm64", "msi", "zip"
    ),
    "macos": Platform(
        "macOS",
        "Apple Silicon (M1 and newer)",
        "build-and-sign-mac",
        "mac-apple",
        "dmg",
        "zip",
    ),
    "macos-intel": Platform(
        "macOS", "Intel", "build-and-sign-mac-intel", "mac-intel", "dmg", "zip"
    ),
    "linux-x86": Platform(
        "Linux",
        "Intel / AMD (x86_64)",
        "build-linux-x86",
        "linux-x86_64",
        "tar.zst",
        "tar.zst",
    ),
    "linux-arm": Platform(
        "Linux",
        "ARM64 (aarch64)",
        "build-linux-arm-installer",
        "linux-aarch64",
        "tar.zst",
        "tar.zst",
    ),
}
