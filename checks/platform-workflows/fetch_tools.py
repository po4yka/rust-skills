#!/usr/bin/env python3
"""Install pinned public WASI test tools into --output, with release-asset SHA-256 checks."""
import argparse
import hashlib
import io
from pathlib import Path
import platform
import shutil
import tarfile
import tempfile
import urllib.request

PINS = {
    ("Linux", "aarch64"): [
        ("wasmtime", "v51.0.2", "wasmtime-v51.0.2-aarch64-linux.tar.xz", "fdf4d72d805860fe370c1f97d4ff92558525f817a58d0f0020add8479bc6f875"),
        ("wasm-tools", "v1.264.0", "wasm-tools-1.264.0-aarch64-linux.tar.gz", "1646cc35fb7c740c466595608588ee82e98b09f46b3976c6c79340c942df5bda"),
    ],
    ("Darwin", "arm64"): [
        ("wasmtime", "v51.0.2", "wasmtime-v51.0.2-aarch64-macos.tar.xz", "69412c86047507c7d450f50e225f2ef5225b1b6488243e028d82e20a7445e601"),
        ("wasm-tools", "v1.264.0", "wasm-tools-1.264.0-aarch64-macos.tar.gz", "d62e818727b3ee2d7c90835ab8cf6f0c5aea3eb14e02ea883dc8332b8ee6a3f1"),
    ],
    ("Linux", "x86_64"): [
        ("wasmtime", "v51.0.2", "wasmtime-v51.0.2-x86_64-linux.tar.xz", "e612cc8230a5c48671944e35d5f49ebe485c4280ab5caed201ec52b6e5f6ebfe"),
        ("wasm-tools", "v1.264.0", "wasm-tools-1.264.0-x86_64-linux.tar.gz", "cd8f0476b2cf39b5ea938b1617cfd26b288323049ba623db111b49da718fd4a1"),
    ],
}


def release_asset(url: str, checksum: str, cache: Path | None) -> bytes:
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
        local = cache / checksum
        if local.is_file():
            data = local.read_bytes()
            if hashlib.sha256(data).hexdigest() == checksum:
                return data
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != checksum:
        raise RuntimeError(f"SHA-256 mismatch: {url}")
    if cache:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as pending:
            pending.write(data)
        Path(pending.name).replace(local)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, help="reuse release archives after checking their SHA-256")
    args = parser.parse_args()
    key = (platform.system(), platform.machine())
    if key not in PINS:
        parser.error(f"no reviewed asset for {key}")
    args.output.mkdir(parents=True, exist_ok=True)
    for name, version, asset, checksum in PINS[key]:
        url = f"https://github.com/bytecodealliance/{name}/releases/download/{version}/{asset}"
        data = release_asset(url, checksum, args.cache)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            members = [m for m in archive.getmembers() if m.isfile() and Path(m.name).name == name]
            if len(members) != 1:
                raise RuntimeError(f"expected one {name} executable")
            with archive.extractfile(members[0]) as source, (args.output / name).open("wb") as dest:
                shutil.copyfileobj(source, dest)
        (args.output / name).chmod(0o755)
        print(f"verified {asset}: {checksum}")


if __name__ == "__main__":
    main()
