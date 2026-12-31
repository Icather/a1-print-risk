"""Curated public releases. Browsing and loading the desktop never fetch code."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from time import monotonic

from . import plugins
from .plugin_offers import OFFERS


@dataclass(frozen=True)
class Release:
    manifest: dict
    repository: str
    filename: str
    digest: str
    bundled: Path | None = None

    @property
    def key(self):
        return self.manifest["id"]

    @property
    def source(self):
        if self.bundled:
            return "https://github.com/" + self.repository
        return "https://github.com/" + self.repository + "/releases/tag/v" + self.manifest["version"]

    @property
    def url(self):
        return self.source.replace("/tag/", "/download/") + "/" + self.filename

    def status(self, entry):
        if entry is None:
            return "安装"
        info, on, digest = entry
        if on is None:
            return "修复"
        if digest == self.digest:
            return "已安装" if on else "启用"
        pinned = tuple(map(int, self.manifest["version"].split(".")))
        current = tuple(map(int, info["version"].split(".")))
        if current > pinned:
            return "已装更高版本"
        if current == pinned:
            return "替换同版"
        return "更新"

    def verify(self, raw):
        package = plugins.parse(raw)
        if package.digest != self.digest or package.manifest != self.manifest:
            raise ValueError("下载文件与本版内置清单不匹配")
        return package


def catalog():
    board = Path(__file__).resolve().parent / "bundled" / "a1_print_board.a1plugin"
    if board.is_file():
        try:
            package = plugins.inspect_package(board)
            if package.key == "a1_print_board" and package.manifest["api"] == 2:
                return [Release(package.manifest, "Icather/a1-farm-plugin", board.name, package.digest, board)]
        except (ValueError, OSError):
            pass
        return []  # A damaged bundled board must not silently offer the old controller.
    releases = []
    for record in OFFERS:
        offer = Release(**record)
        path = Path(__file__).resolve().parent / "bundled" / (offer.key + ".a1plugin")
        if path.is_file():
            try:
                pkg = plugins.inspect_package(path)
                if pkg.key == offer.key and pkg.manifest["api"] == 2:
                    offer = Release(pkg.manifest, offer.repository, path.name, pkg.digest, path)
            except (ValueError, OSError):
                pass
        releases.append(offer)
    return releases


def _validate(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in (
        "github.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
    ):
        raise ValueError("下载地址不是 GitHub 的公开发布地址")


class _ReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(release):
    """Keep the package in memory until its digest is verified and the user approves installation."""
    if release.bundled:
        return release.verify(plugins.inspect_package(release.bundled).raw)
    _validate(release.url)
    req = Request(
        release.url, headers={"Accept": "application/octet-stream", "User-Agent": "A1PrintRisk-Desktop"}
    )
    start = monotonic()
    with build_opener(_ReleaseRedirects()).open(req, timeout=15) as response:
        _validate(response.geturl())
        if int(response.headers.get("Content-Length", 0)) > plugins.MAX_SIZE:
            raise ValueError("插件包过大")
        data = bytearray()
        while len(data) <= plugins.MAX_SIZE:
            if monotonic() - start > 60:
                raise TimeoutError
            block = response.read(min(65536, plugins.MAX_SIZE + 1 - len(data)))
            if not block:
                return release.verify(bytes(data))
            data.extend(block)
        raise ValueError("插件包过大")
