"""assets.py: pinned downloads, refused on any mismatch, never fetched again once verified."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import tarfile

import pytest

from unkernel_backend import assets


def _tarball(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def fake_release(monkeypatch):
    """A version 'test' whose tarball and image are served from memory, with download counting."""
    tgz = _tarball({"package/dist/node.mjs": b"export {}", "package/dist/unkernel.wasm": b"\0asm",
                    "package/package.json": b'{"version":"test"}'})
    image = b"erofs" * 1000
    served = {"tgz": tgz, "img": image}
    downloads = []

    def download(url, dest):
        downloads.append(url)
        with open(dest, "wb") as f:
            f.write(served["tgz"] if url.endswith(".tgz") else served["img"])

    monkeypatch.setattr(assets, "_download", download)
    monkeypatch.setitem(assets.PINS, "test", {
        "package": "sha512-" + base64.b64encode(hashlib.sha512(tgz).digest()).decode(),
        "distros": {"debian": {"file": "debian.erofs", "size": len(image),
                               "sha256": hashlib.sha256(image).hexdigest()}},
    })
    assets._verified_images.clear()
    return served, downloads


def test_fetch_verifies_and_is_not_repeated(tmp_path, fake_release):
    _, downloads = fake_release
    pkg = assets.package_dir("test", cache_dir=str(tmp_path))
    img = assets.distro_image("test", "debian", cache_dir=str(tmp_path))
    assert os.path.isfile(os.path.join(pkg, "dist", "node.mjs")) and os.path.isfile(img)
    assert len(downloads) == 2
    assert assets.package_dir("test", cache_dir=str(tmp_path)) == pkg
    assert assets.distro_image("test", "debian", cache_dir=str(tmp_path)) == img
    assert len(downloads) == 2, "verified copies are reused"


def test_a_tampered_tarball_is_refused(tmp_path, fake_release):
    served, _ = fake_release
    served["tgz"] = _tarball({"package/dist/node.mjs": b"evil", "package/dist/unkernel.wasm": b"x"})
    with pytest.raises(assets.AssetError, match="integrity"):
        assets.package_dir("test", cache_dir=str(tmp_path))
    assert not os.path.exists(os.path.join(tmp_path, "test", "package"))


def test_a_tampered_or_replaced_image_is_refused(tmp_path, fake_release):
    served, _ = fake_release
    img = assets.distro_image("test", "debian", cache_dir=str(tmp_path))
    with open(img, "r+b") as f:          # same size, different bytes, after verification
        f.seek(10)
        f.write(b"X")
    os.utime(img, ns=(1, 1))
    with pytest.raises(assets.AssetError):
        assets.distro_image("test", "debian", cache_dir=str(tmp_path), fetch=False)
    served["img"] = b"not the image"
    os.unlink(img)
    with pytest.raises(assets.AssetError, match="sha256"):
        assets.distro_image("test", "debian", cache_dir=str(tmp_path))
    assert not os.path.exists(img)


def test_assets_dir_is_read_first_and_never_written(tmp_path, fake_release):
    _, downloads = fake_release
    prepared = tmp_path / "prepared"
    assets.package_dir("test", cache_dir=str(prepared))
    assets.distro_image("test", "debian", cache_dir=str(prepared))
    downloads.clear()
    os.chmod(prepared, 0o555)
    try:
        cache = tmp_path / "cache"
        assert assets.package_dir("test", cache_dir=str(cache), assets_dir=str(prepared)).startswith(str(prepared))
        assert assets.distro_image("test", "debian", cache_dir=str(cache), assets_dir=str(prepared)).startswith(str(prepared))
        assert downloads == [] and not cache.exists()
    finally:
        os.chmod(prepared, 0o755)


def test_unknown_versions_and_distros_are_refused(tmp_path, fake_release):
    with pytest.raises(assets.AssetError, match="no recorded hashes"):
        assets.package_dir("0.0.0-unknown", cache_dir=str(tmp_path))
    with pytest.raises(assets.AssetError, match="no distro"):
        assets.distro_image("test", "ubuntu", cache_dir=str(tmp_path))


def test_tar_paths_cannot_escape(tmp_path, fake_release):
    served, _ = fake_release
    evil = _tarball({"package/dist/node.mjs": b"x", "package/dist/unkernel.wasm": b"x", "../../escape": b"x"})
    served["tgz"] = evil
    assets.PINS["test"]["package"] = "sha512-" + base64.b64encode(hashlib.sha512(evil).digest()).decode()
    with pytest.raises(Exception):
        assets.package_dir("test", cache_dir=str(tmp_path / "c"))
    assert not (tmp_path / "escape").exists()


def test_the_default_version_is_pinned():
    pins = assets.PINS[next(iter(assets.PINS))]
    assert pins["package"].startswith("sha512-")
    assert set(pins["distros"]) == {"alpine", "debian"}


def test_downloads_are_readable_by_another_uid(tmp_path, monkeypatch):
    """A builder prepares assets_dir as one uid and the bot reads it as another."""
    import http.server, threading, functools
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "file.bin").write_bytes(b"data")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path / "srv"))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        dest = tmp_path / "out" / "file.bin"
        os.makedirs(dest.parent)
        assets._download(f"http://127.0.0.1:{server.server_port}/file.bin", str(dest))
        assert dest.read_bytes() == b"data"
        assert dest.stat().st_mode & 0o777 == 0o644
    finally:
        server.shutdown()
