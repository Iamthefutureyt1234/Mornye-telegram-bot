"""An in-memory fake of the MornyeAdapter contract used by the test suite.

No network, no real downloads, no real provider - but the same protocol,
error taxonomy and observable behaviours the real adapter exhibits, so the
whole bot can be exercised deterministically.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlparse

from bot.models import DownloadOutcome, Resolution, ResolvedItem
from bot.mornye import (
    DownloadError,
    ItemDownloadRequest,
    LinkCheck,
    NoMatchError,
)

TRACK_URL = "https://open.spotify.com/track/good1"
TRACK_TITLE = "Test <Track>"
TRACK_ARTIST = "Artist & Co"
NO_MATCH_URL = "https://open.spotify.com/track/nomatch"
ALBUM_URL = "https://open.spotify.com/album/album1"
ALBUM_PARTIAL_FAIL_URL = "https://open.spotify.com/album/album2"
PLAYLIST_URL = "https://open.spotify.com/playlist/pl1"
HANG_URL = "https://open.spotify.com/track/hang1"
SHIELD_URL = "https://open.spotify.com/track/shield1"
TIDAL_URL = "https://tidal.com/browse/track/55"
UNSUPPORTED_URL = "https://random.example.com/nothing"
AMAZON_URL = "https://music.amazon.com/albums/b09flhc2zv"
BIG_ALBUM_URL = "https://open.spotify.com/album/big51"
UNKNOWN_URL = "https://open.spotify.com/track/unknownmeta"

_DOWNLOAD_ERROR = DownloadError("The provider could not deliver this track.")


def _track(url: str, title: str, artist: str, duration: float = 180.0) -> ResolvedItem:
    return ResolvedItem(ref=url, title=title, performer=artist, duration_s=duration)


class FakeMornye:
    """Deterministic Mornye adapter double."""

    def __init__(self, temp_dir: Path) -> None:
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[tuple[str, str]] = []
        self.hang_release = asyncio.Event()
        self.hang_started = asyncio.Event()
        self.file_size_override: dict[str, int] = {}
        self.progress_samples: list = []  # TransferProgress samples to emit
        self._resolutions: dict[str, Resolution] = {
            TRACK_URL: Resolution(
                kind="track",
                title=TRACK_TITLE,
                items=(_track(TRACK_URL, TRACK_TITLE, TRACK_ARTIST),),
            ),
            TIDAL_URL: Resolution(
                kind="track",
                title="Tidal Track",
                items=(_track(TIDAL_URL, "Tidal Track", "Tidal Artist", 200.0),),
            ),
            ALBUM_URL: Resolution(
                kind="album",
                title="Fake Album",
                items=tuple(
                    _track(
                        f"{ALBUM_URL}/#{index}",
                        f"Album <Track {index}>",
                        "Album Artist",
                        100.0 + index,
                    )
                    for index in range(1, 4)
                ),
            ),
            ALBUM_PARTIAL_FAIL_URL: Resolution(
                kind="album",
                title="Partly Broken Album",
                items=tuple(
                    _track(
                        f"{ALBUM_PARTIAL_FAIL_URL}/#{index}",
                        f"Album2 Track {index}",
                        "Album2 Artist",
                        90.0 + index,
                    )
                    for index in range(1, 4)
                ),
            ),
            PLAYLIST_URL: Resolution(
                kind="playlist",
                title="Fake Playlist",
                items=tuple(
                    _track(
                        f"{PLAYLIST_URL}/#{index}",
                        f"Playlist Track {index}",
                        "Playlist Artist",
                        120.0 + index,
                    )
                    for index in range(1, 6)
                ),
            ),
            HANG_URL: Resolution(
                kind="track",
                title="Hanging Track",
                items=(_track(HANG_URL, "Hanging Track", "Slow Artist", 999.0),),
            ),
            BIG_ALBUM_URL: Resolution(
                kind="album",
                title="Huge Album",
                items=tuple(
                    _track(f"{BIG_ALBUM_URL}/#{index}", f"Big Track {index}", "Big Artist", 60.0)
                    for index in range(1, 52)
                ),
            ),
            UNKNOWN_URL: Resolution(
                kind="track",
                title="Unknown",
                items=(_track(UNKNOWN_URL, "Unknown", "Unknown Artist", 0.0),),
            ),
            SHIELD_URL: Resolution(
                kind="track",
                title="Unstoppable Track",
                items=(_track(SHIELD_URL, "Unstoppable Track", "Focused Artist", 999.0),),
            ),
        }
        self._fail_refs: set[str] = {f"{ALBUM_PARTIAL_FAIL_URL}/#2"}
        self._shield_refs: set[str] = {SHIELD_URL}

    # ------------------------------------------------------------------
    # MornyeAdapter protocol
    # ------------------------------------------------------------------

    def check_link(self, url: str) -> LinkCheck:
        if url == TIDAL_URL:
            return LinkCheck(True, "track", "catalogue", "Tidal")
        if url == NO_MATCH_URL or url in self._resolutions:
            return LinkCheck(True, "unknown", "builtin", "Spotify")
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            return LinkCheck(False, "", "none", "")
        if host.endswith("spotify.com"):
            return LinkCheck(True, "unknown", "builtin", "Spotify")
        if host == "tidal.com" or host.endswith(".tidal.com"):
            return LinkCheck(True, "unknown", "catalogue", "Tidal")
        if host == "example.com" or host.endswith(".example.com"):
            return LinkCheck(False, "", "none", "")
        if host.endswith("amazon.com"):
            return LinkCheck(False, "", "none", "Amazon")
        return LinkCheck(False, "", "none", "")

    async def resolve(self, url: str) -> Resolution:
        self.calls.append(("resolve", url))
        if url == NO_MATCH_URL:
            raise NoMatchError("No matching track could be found for this link.")
        resolution = self._resolutions.get(url)
        if resolution is None:
            raise NoMatchError("The link resolved to no downloadable tracks.")
        return resolution

    async def download(self, request: ItemDownloadRequest) -> DownloadOutcome:
        self.calls.append(("download", request.ref))
        if request.on_progress is not None:
            for sample in self.progress_samples:
                request.on_progress(sample)
            if self.progress_samples:
                await asyncio.sleep(0.05)  # let percent card renders run
        if request.ref in self._fail_refs:
            raise _DOWNLOAD_ERROR

        path = self.temp_dir / f"item-{abs(hash(request.ref)) % 10**8}.flac"
        size = self.file_size_override.get(request.ref) or 4096
        path.write_bytes(b"\x00" * size)

        if request.ref == HANG_URL:
            self.hang_started.set()
            await self.hang_release.wait()  # cancellation point

        if request.ref in self._shield_refs:
            try:
                # Long enough that a cancel lands mid-download; the swallow
                # below models a provider operation that cannot be stopped.
                await asyncio.sleep(0.3)
            except asyncio.CancelledError:
                # Simulates an underlying provider call that cannot be
                # interrupted: the operation runs to completion anyway.
                pass

        return DownloadOutcome(
            ok=True,
            file_path=str(path),
            file_size=path.stat().st_size,
            file_format="flac",
            provider="fake-provider",
        )

    def supported_qualities(self) -> tuple[str, ...]:
        return (
            "HI_RES_LOSSLESS",
            "HI_RES",
            "LOSSLESS",
            "HIGH",
            "LOW",
            "DOLBY_ATMOS",
        )

    def supported_link_labels(self) -> tuple[str, ...]:
        return ("Spotify", "Tidal")

    def metadata_ready(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    # helpers for tests -----------------------------------------------

    def download_calls(self) -> list[str]:
        return [ref for kind, ref in self.calls if kind == "download"]

    def resolve_calls(self) -> list[str]:
        return [ref for kind, ref in self.calls if kind == "resolve"]

    def temp_files(self) -> list[Path]:
        if not self.temp_dir.exists():
            return []
        return [p for p in self.temp_dir.rglob("*") if p.is_file()]


# ---------------------------------------------------------------------------
# Fake mornye ExtensionManager (setup wizard + local extension installs)
# ---------------------------------------------------------------------------

import json
import zipfile


class FakeRegistryEntry:
    """Mimics mornye's RegistryEntry far enough for the wizard's listing."""

    def __init__(
        self, ext_id: str, display_name: str = "", version: str = "1.0.0",
        category: str = "download",
    ) -> None:
        self.id = ext_id
        self.display_name = display_name or ext_id
        self.version = version
        self.category = category


class FakeInstalledExtension:
    def __init__(self, name: str, version: str = "1.0.0") -> None:
        self.name = name
        self.version = version


class FakeExtensionManager:
    """Records what the wizard/adapter ask it to install; no network, no disk.

    ``fail_ids`` make install() raise for those ids; ``installed`` is the
    state get_installed()/list_installed() report back.
    """

    def __init__(
        self,
        *,
        entries: list[FakeRegistryEntry] | None = None,
        installed: dict[str, FakeInstalledExtension] | None = None,
        fail_ids: set[str] | None = None,
        fetch_error: Exception | None = None,
    ) -> None:
        self.entries = entries or []
        self.installed: dict[str, FakeInstalledExtension] = dict(installed or {})
        self.fail_ids = set(fail_ids or ())
        self.fetch_error = fetch_error
        self.install_calls: list[tuple[str, str | None]] = []
        self.install_from_file_calls: list[str] = []
        self.fetch_calls: list[str] = []

    def fetch_registry(self, url=None):
        self.fetch_calls.append(str(url))
        if self.fetch_error is not None:
            raise self.fetch_error
        return list(self.entries)

    def install(self, ext_id, registry_url=None, settings=None):
        self.install_calls.append((str(ext_id), registry_url))
        if ext_id in self.fail_ids:
            raise ValueError(f"cannot install {ext_id}")
        self.installed[ext_id] = FakeInstalledExtension(ext_id)
        return self.installed[ext_id]

    def install_from_file(self, path, settings=None):
        self.install_from_file_calls.append(str(path))
        with zipfile.ZipFile(path) as zf:
            manifest = json.loads(zf.read("manifest.json"))
        ext_id = manifest.get("id") or manifest.get("name")
        self.installed[ext_id] = FakeInstalledExtension(
            ext_id, manifest.get("version", "1.0.0")
        )
        return self.installed[ext_id]

    def list_installed(self):
        return [
            FakeInstalledExtension(name, ext.version)
            for name, ext in self.installed.items()
        ]

    def get_installed(self, ext_id):
        return self.installed.get(ext_id)
