"""unkernel's runtime files, fetched once and checked against hashes recorded here.

The backend needs two things from outside: the ``unkernel`` npm package (its kernel and Node SDK)
and a guest image (``debian.erofs``, ``alpine.erofs``). unkernel's own CLI resolves both at run
time: ``npx`` asks the registry, and every boot downloads the release's ``distros.json`` and
checks the image against whatever that file says that day. Here both are pinned: the package's
npm integrity (sha512) and each image's size and sha256 are recorded per version in ``PINS``, a
download that does not match is refused, and a verified copy needs no network again.

Lookups try a read-only ``assets_dir`` first (prepared ahead of time, e.g. by an image build, with
``python3 assets.py fetch``), then a writable cache, where anything missing is downloaded.

Standard library only, and no imports from this package, so it also runs as a script where Hermes
is not installed::

    python3 -I assets.py fetch --dest DIR [--version V] [--distro debian ...]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request

NPM_TARBALL = "https://registry.npmjs.org/unkernel/-/unkernel-{version}.tgz"
NPM_METADATA = "https://registry.npmjs.org/unkernel/{version}"
RELEASE_FILE = "https://github.com/pithings/unkernel/releases/download/v{version}/{file}"

#: Recorded from the npm registry and the GitHub release, and matched against copies fetched
#: separately weeks earlier (2026-11-28 → 2026-12-25).
PINS: dict[str, dict] = {
    "0.2.0-261127-3b71fa5": {
        "package": "sha512-GoHaEnhdJkK9JNU2q8uy1VYjhdnZrolQxPPpQIPr4wQQzK0PjICIOkvwSBo/PuEj8J0r4ygMHTKFEvJKsTRi8A==",
        "distros": {
            "alpine": {"file": "alpine.erofs", "size": 4046848,
                       "sha256": "2b4d5ce3a4eaec57d772bce26d15647b1fd9fd48d52eeb2563b3a1bd66735115"},
            "debian": {"file": "debian.erofs", "size": 77819904,
                       "sha256": "18e863fd85a63b26f1b017ad76f560f169e8dde74619f0378f72bfaae22db30d"},
        },
    },
}

#: The longest a download may take; the debian image is 78 MB.
DOWNLOAD_TIMEOUT = 600
_STAMP = ".verified.json"


class AssetError(RuntimeError):
    """A runtime file is missing, does not match its recorded hash, or cannot be fetched."""


def _fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 (fixed https URLs)
        return json.load(r)


def pins_for(version: str, *, allow_unpinned: bool = False) -> dict:
    """The recorded hashes for *version*; for another version only with *allow_unpinned*, which
    takes npm's integrity and the release's ``distros.json`` as they are today."""
    if version in PINS:
        return PINS[version]
    if not allow_unpinned:
        raise AssetError(
            f"unkernel {version} has no recorded hashes in this plugin (known: {', '.join(PINS)}). "
            "Use a pinned version, or set allow_unpinned to trust npm's integrity and the "
            "release's own distros.json for it.")
    try:
        integrity = _fetch_json(NPM_METADATA.format(version=version))["dist"]["integrity"]
        index = _fetch_json(RELEASE_FILE.format(version=version, file="distros.json"))
    except Exception as exc:
        raise AssetError(f"cannot look up unkernel {version}'s hashes: {exc}") from exc
    distros = {d["name"]: {"file": d["file"], "size": int(d["size"]), "sha256": d["sha256"]}
               for d in index.get("distros", [])}
    return {"package": integrity, "distros": distros}


def _download(url: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, part = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as r:  # noqa: S310
            shutil.copyfileobj(r, out, 1 << 20)
        # mkstemp makes the file owner-only; these are public files another uid may serve (a
        # builder prepares assets_dir for the bot to read).
        os.chmod(part, 0o644)
        os.replace(part, dest)
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _npm_integrity(path: str, integrity: str) -> bool:
    algo, _, expected = integrity.partition("-")
    if algo not in ("sha512", "sha384", "sha256") or not expected:
        raise AssetError(f"unsupported npm integrity {integrity!r}")
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return base64.b64encode(h.digest()).decode() == expected


def _stamped(directory: str, key: str) -> bool:
    try:
        with open(os.path.join(directory, _STAMP)) as f:
            return json.load(f).get("key") == key
    except (OSError, ValueError):
        return False


#: Images this process already hashed, by (path, sha256) → the file's identity then, so a new
#: environment does not re-read 78 MB; a replaced or touched file is hashed again.
_verified_images: dict[tuple[str, str], tuple[int, int, int]] = {}


def _image_ok(path: str, pin: dict) -> bool:
    """Size first (cheap), then sha256; a copy that fails is never used."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if st.st_size != pin["size"]:
        return False
    identity = (st.st_ino, st.st_size, st.st_mtime_ns)
    if _verified_images.get((path, pin["sha256"])) == identity:
        return True
    if _sha256(path) != pin["sha256"]:
        return False
    _verified_images[(path, pin["sha256"])] = identity
    return True


def _package_ok(directory: str, integrity: str) -> bool:
    return (_stamped(directory, integrity)
            and os.path.isfile(os.path.join(directory, "dist", "node.mjs"))
            and os.path.isfile(os.path.join(directory, "dist", "unkernel.wasm")))


def package_dir(version: str, *, cache_dir: str, assets_dir: str = "", allow_unpinned: bool = False,
                fetch: bool = True) -> str:
    """A verified, unpacked copy of the ``unkernel`` package for *version* (its ``package/``)."""
    integrity = pins_for(version, allow_unpinned=allow_unpinned)["package"]
    for root in (assets_dir, cache_dir):
        if root:
            candidate = os.path.join(root, version, "package")
            if _package_ok(candidate, integrity):
                return candidate
    if not fetch:
        raise AssetError(f"the unkernel {version} package is not in {assets_dir or cache_dir}")
    if not cache_dir:
        raise AssetError("no writable cache_dir to fetch the unkernel package into")
    dest = os.path.join(cache_dir, version, "package")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(dest), prefix=".fetch-") as work:
        tgz = os.path.join(work, "unkernel.tgz")
        try:
            _download(NPM_TARBALL.format(version=version), tgz)
        except Exception as exc:
            raise AssetError(f"cannot download unkernel {version} from npm: {exc}") from exc
        if not _npm_integrity(tgz, integrity):
            raise AssetError(f"the unkernel {version} tarball does not match its recorded integrity; "
                             "refusing to use it")
        unpacked = os.path.join(work, "x")
        with tarfile.open(tgz) as tar:
            tar.extractall(unpacked, filter="data")
        staged = os.path.join(unpacked, "package")
        if not os.path.isfile(os.path.join(staged, "dist", "node.mjs")):
            raise AssetError(f"the unkernel {version} tarball has no package/dist/node.mjs")
        with open(os.path.join(staged, _STAMP), "w") as f:
            json.dump({"key": integrity}, f)
        old = dest + ".old"
        shutil.rmtree(old, ignore_errors=True)
        if os.path.exists(dest):
            os.replace(dest, old)
        os.replace(staged, dest)
        shutil.rmtree(old, ignore_errors=True)
    return dest


def distro_image(version: str, name: str, *, cache_dir: str, assets_dir: str = "",
                 allow_unpinned: bool = False, fetch: bool = True) -> str:
    """A verified guest image for distro *name* of unkernel *version*: its path."""
    distros = pins_for(version, allow_unpinned=allow_unpinned)["distros"]
    pin = distros.get(name)
    if pin is None:
        raise AssetError(f"unkernel {version} has no distro {name!r} (it has: {', '.join(distros)})")
    for root in (assets_dir, cache_dir):
        if root:
            candidate = os.path.join(root, version, pin["file"])
            if _image_ok(candidate, pin):
                return candidate
    if not fetch:
        raise AssetError(f"the {name} image for unkernel {version} is not in {assets_dir or cache_dir}")
    if not cache_dir:
        raise AssetError("no writable cache_dir to fetch the guest image into")
    dest = os.path.join(cache_dir, version, pin["file"])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        _download(RELEASE_FILE.format(version=version, file=pin["file"]), dest + ".new")
    except Exception as exc:
        raise AssetError(f"cannot download the {name} image for unkernel {version}: {exc}") from exc
    if not _image_ok(dest + ".new", pin):
        os.unlink(dest + ".new")
        raise AssetError(f"the downloaded {name} image does not match its recorded sha256; refusing it")
    os.replace(dest + ".new", dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    fetch = sub.add_parser("fetch", help="download and verify the package and images into DEST")
    fetch.add_argument("--dest", required=True)
    fetch.add_argument("--version", default=next(iter(PINS)))
    fetch.add_argument("--distro", action="append", default=None)
    args = parser.parse_args(argv)
    dest = os.path.abspath(args.dest)
    pkg = package_dir(args.version, cache_dir=dest)
    print(f"package: {pkg}")
    for name in args.distro or ["debian"]:
        print(f"{name}: {distro_image(args.version, name, cache_dir=dest)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
