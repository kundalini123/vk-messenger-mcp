"""Reproduce the isolated arm64 build. Does not launch VK or sign in."""
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp"
SDK = TEMP / "dotnet"
LIB = TEMP / "lib"
CSPROJ = ROOT / "execution/bridge/Bridge.csproj"
SOURCE = "https://api.github.com/repos/t3chn0pr13st/VKBrowserClient/tarball/v0.10.8"
SOURCE_SHA256 = "3e8bd3e40b8a8d536b0b148e6f23ebb43244f3c63ada2cee77d05295696dc876"
RUNTIME = "https://builds.dotnet.microsoft.com/dotnet/Sdk/10.0.405/dotnet-sdk-10.0.405-osx-arm64.tar.gz"
SDK_SHA512 = "4930fde3d05c805ea811953d18fdad639dc5b06d865a24a5cbfa19552ec136b5cd30795d73c9cac5df4ec7e3f8c9236df154d2edb3ee3adbee0156f674cf4543"


def obtain(path, url, algorithm, expected):
    def matches(file):
        with file.open("rb") as stream:
            return hashlib.file_digest(stream, algorithm).hexdigest() == expected
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=TEMP) as work:
            part = Path(work) / "download"
            with urllib.request.urlopen(url, timeout=150) as remote, part.open("xb") as out:
                if not remote.geturl().startswith("https://"):
                    raise ValueError("Ожидался HTTPS")
                shutil.copyfileobj(remote, out)
            if not matches(part):
                raise ValueError(f"Контрольная сумма {path.name} не совпала")
            part.replace(path)
    elif not matches(path):
        raise ValueError(f"Контрольная сумма {path.name} не совпала")
    return path


def build():
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise SystemExit("Требуется macOS на Apple Silicon")
    os.umask(0o077)
    TEMP.mkdir(exist_ok=True)
    if not (SDK / "dotnet").is_file():
        bundle = obtain(TEMP / "dotnet-sdk.tar.gz", RUNTIME, "sha512", SDK_SHA512)
        with tarfile.open(bundle) as archive:
            archive.extractall(SDK, filter="data")
    source = obtain(TEMP / "sdk-source.tar.gz", SOURCE, "sha256", SOURCE_SHA256)
    with tarfile.open(source) as archive:
        for member in archive:
            path = member.name.partition("/")[2]
            if not member.isfile() or not (path in ("LICENSE", "README.md") or
                    (path.startswith("src/VkBrowserClient/") and path.endswith((".cs", ".csproj")))):
                continue
            member.name = path
            archive.extract(member, LIB, filter="data")
    shutil.copyfile(ROOT/"execution/MessengerExtension.cs", LIB/"src/VkBrowserClient/MessengerExtension.cs")
    env = dict(os.environ, DOTNET_ROOT=str(SDK), DOTNET_CLI_TELEMETRY_OPTOUT="1",
               DOTNET_NOLOGO="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false",
               DOTNET_CLI_HOME=str(TEMP / "cli-home"), NUGET_PACKAGES=str(TEMP / "nuget"),
               DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false")
    def dotnet(*args):
        subprocess.run([SDK / "dotnet", *args], cwd=ROOT, env=env, check=True)
    dotnet("restore", CSPROJ, "--source", "https://api.nuget.org/v3/index.json", "--locked-mode")
    dotnet("build", CSPROJ, "--no-restore", "-c", "Release", "-v", "quiet")
    install_runtime()


def install_runtime():
    # Keep runtime dependencies usable when the SDK build cache is evicted.
    destination = ROOT / ".runtime"
    destination.mkdir(mode=0o700, exist_ok=True)
    for name in ("host", "shared/Microsoft.NETCore.App"):
        shutil.copytree(SDK / name, destination / name, dirs_exist_ok=True, symlinks=True)
    for name in ("LICENSE.txt","ThirdPartyNotices.txt"):
        if (SDK/name).exists():
            shutil.copyfile(SDK/name,destination/name)
    shutil.copyfile(LIB/"LICENSE",destination/"VkBrowserClient-LICENSE")


if __name__ == "__main__":
    build()
