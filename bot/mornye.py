"""Mornye adapter boundary: every provider-specific line of code lives here.

The rest of the bot talks to the :class:`MornyeAdapter` protocol only, so
tests inject a fake and future Mornye API changes stay localized to this
module.

Verified against the pinned ``mornye==2.3.7`` wheel (source inspected and
runtime-probed before this module was written):

- ``AsyncMornye(output_dir=..., services=..., quality=..., ...)`` constructor,
  ``async with`` / ``await aclose()`` lifecycle;
- ``await client.get_playlist(url) -> (info: dict, tracks: list[TrackMetadata])``
  as the link-resolution entry point (single tracks and collections both
  resolve through it);
- ``await client.download_request(DownloadRequest(...)) -> DownloadReport``
  with ``succeeded`` (``DownloadResult.file_path``/``provider``/``format``),
  ``failed`` (``DownloadFailure.reason``) and ``skipped`` lists;
- ``mornye.core.extension_metadata.parse_catalogue_url`` /
  ``site_for_url`` / ``SITES`` for offline link detection on the built-in
  catalogue sites;
- ``mornye.extensions.manager.ExtensionManager(auto_install_downloads=False)``
  with ``find_extension_for_url`` / ``list_installed`` / ``get_installed``
  for offline detection of operator-installed extensions;
- ``MORNYE_DATA_DIR`` / ``MORNYE_CACHE_DIR`` env vars for the library state
  directory;
- ``mornye.core.errors.MornyeError`` with ``ErrorKind`` for error mapping;
- ``mornye.core.progress.DownloadBroadcaster`` (internal, guarded import):
  subscribe an ``asyncio.Queue`` and receive stats dicts whose ``downloads``
  items carry ``progress`` / ``total_size`` in MiB, ``speed`` in MiB/s and
  ``eta_seconds``.  The stats do not distinguish an estimated total from an
  exact one, so the bot shows a plain percent capped at 99 while a transfer
  is in flight.  If the import or subscription fails, percent silently
  degrades to stage-only cards;
- canonical quality tiers: HI_RES_LOSSLESS, HI_RES, LOSSLESS, HIGH, LOW,
  DOLBY_ATMOS (``mornye.core.quality`` - passed as the client-level
  ``quality`` constructor argument);
- the ``registries=[...]`` client constructor argument (mornye's documented
  Python-API way to add extension registry URLs) and the ``sync_extensions``
  switch that installs/updates download-provider extensions from those
  registries when the client starts;
- ``ExtensionManager.install_from_file(path)`` for offline installs of local
  ``.sflx`` / ``.mornye-ext`` / ``.zip`` archives (e.g. a clone of an
  extensions repository such as mornyeapp/Mornye-Extension).

Notes discovered during verification that shape this adapter:

- The wheel ships no built-in providers: metadata modules such as
  ``mornye.core.spotify_metadata`` are supplied by the operator-installed
  ``utilities.sflx`` extension.  Without it, resolution raises a RuntimeError
  naming the extension; we map that to a clear operator-facing hint instead
  of a raw traceback.
- The operator picks the extension source (``MORNYE_REGISTRIES`` URLs and/or
  ``MORNYE_LOCAL_EXTENSIONS`` folders - the ``setup.py`` wizard writes them):
  * registry URLs are handed to every Mornye client via ``registries=[...]``
    with ``sync_extensions=True`` so Mornye itself installs/updates download
    providers at client start - exactly the library's documented behavior;
  * local archives are installed offline by :meth:`prepare_extensions` via
    ``install_from_file`` before any client exists, which is why the bot
    itself still creates managers with ``auto_install_downloads=False`` and
    (when no registries are configured) clients with ``sync_extensions=False``.
- Quality is a client-constructor setting, so one client per quality tier is
  kept open lazily; all of them are closed on shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from bot.models import DownloadOutcome, ErrorCategory, Resolution, ResolvedItem, TransferProgress

logger = logging.getLogger(__name__)

#: Where operator-supplied extension archives are looked for (local installs).
ARCHIVE_SUFFIXES = (".sflx", ".mornye-ext", ".zip")

#: Canonical quality tiers as documented by mornye's quality module.
SUPPORTED_QUALITIES: tuple[str, ...] = (
    "HI_RES_LOSSLESS",
    "HI_RES",
    "LOSSLESS",
    "HIGH",
    "LOW",
    "DOLBY_ATMOS",
)

#: Hosts the verified Mornye resolution chain routes itself; mirrors the
#: host checks in MornyeDownloader._resolve_metadata_async().  Links on any
#: other host are rejected before a job is persisted (no arbitrary fetch).
_TENTATIVE_HOSTS: tuple[str, ...] = (
    "open.spotify.com",
    "play.spotify.com",
    "music.apple.com",
    "soundcloud.com",
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "pandora.com",
    "pandora.app.link",
)

_SPOTIFY_URI = re.compile(r"^spotify:[a-z]+:", re.IGNORECASE)


class AdapterError(Exception):
    """Base adapter failure carrying a safe, user-facing category+message."""

    def __init__(self, category: ErrorCategory, safe_message: str, *, detail: str = "") -> None:
        super().__init__(safe_message)
        self.category = category
        self.safe_message = safe_message
        self.detail = detail or safe_message


class UnsupportedLinkError(AdapterError):
    def __init__(self, safe_message: str, detail: str = "") -> None:
        super().__init__(
            ErrorCategory.UNSUPPORTED_LINK, safe_message, detail=detail
        )


class NoMatchError(AdapterError):
    def __init__(self, safe_message: str, detail: str = "") -> None:
        super().__init__(ErrorCategory.NO_MATCH, safe_message, detail=detail)


class ProviderError(AdapterError):
    def __init__(self, safe_message: str, detail: str = "") -> None:
        super().__init__(ErrorCategory.PROVIDER_ERROR, safe_message, detail=detail)


class DownloadError(AdapterError):
    def __init__(self, safe_message: str, detail: str = "") -> None:
        super().__init__(ErrorCategory.DOWNLOAD_ERROR, safe_message, detail=detail)


@dataclass(frozen=True)
class LinkCheck:
    supported: bool
    kind: str  # track | album | playlist | unknown
    source: str  # catalogue | extension | builtin | none
    label: str


@dataclass(frozen=True)
class ItemDownloadRequest:
    """Everything the adapter needs to download one resolved item.

    ``on_progress`` (optional) receives real transfer samples while the
    download runs; it must be cheap and non-blocking.
    """

    ref: str
    title: str = ""
    performer: str = ""
    quality: str = "LOSSLESS"
    on_progress: Callable[[TransferProgress], None] | None = None


class MornyeAdapter(Protocol):
    """The boundary contract the rest of the bot depends on."""

    def check_link(self, url: str) -> LinkCheck: ...

    async def resolve(self, url: str) -> Resolution: ...

    async def download(self, request: ItemDownloadRequest) -> DownloadOutcome: ...

    def supported_qualities(self) -> tuple[str, ...]: ...

    def supported_link_labels(self) -> tuple[str, ...]: ...

    def metadata_ready(self) -> bool: ...

    async def aclose(self) -> None: ...


def _host_matches(url: str, domain: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == domain or host.endswith("." + domain)


def _host_has_label(url: str, label: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return label in host.split(".")


def _clean_meta(value: object) -> str:
    """Provider metadata, with "Unknown" placeholders turned into empty."""
    text = str(value or "").strip()
    return "" if text.lower() in ("unknown", "unknown artist", "unknown title") else text


class RealMornyeAdapter:
    """Adapter over the installed ``mornye`` package (verified surface only)."""

    def __init__(
        self,
        *,
        output_dir: Path,
        config_dir: Path,
        services: tuple[str, ...] = (),
        registries: tuple[str, ...] = (),
        local_extensions: tuple[Path, ...] = (),
        timeout_s: int | None = None,
        manager_factory: Callable[[], object] | None = None,
        broadcaster_factory: Callable[[], object] | None = None,
    ) -> None:
        self._output_dir = Path(output_dir)
        self._services = tuple(services)
        self._registries = tuple(registries)
        self._local_extensions = tuple(Path(p) for p in local_extensions)
        self._timeout_s = timeout_s
        self._clients: dict[str, object] = {}
        self._metadata: dict[str, object] = {}
        self._mornye = None
        self._manager = None
        self._manager_factory = manager_factory or self._default_manager_factory
        self._broadcaster_factory = broadcaster_factory

        # Mornye state must live under our configured directory.  These env
        # vars are read by mornye.core.paths at call time, but parts of the
        # extensions package compute paths at import time, so they are set
        # before the first mornye import happens anywhere in this process.
        os.environ["MORNYE_DATA_DIR"] = str(Path(config_dir).expanduser())
        os.environ.setdefault(
            "MORNYE_CACHE_DIR", str(Path(config_dir).expanduser() / ".cache")
        )

    # ------------------------------------------------------------------
    # lazy import helpers
    # ------------------------------------------------------------------

    def _mornye_module(self):
        if self._mornye is None:
            try:
                import mornye as mornye_module
            except ImportError as exc:  # pragma: no cover - dependency missing
                raise ProviderError(
                    "The 'mornye' Python package is not installed in this "
                    "environment (see the README setup section).",
                    detail=str(exc),
                ) from exc
            self._mornye = mornye_module
        return self._mornye

    def _extension_manager(self):
        if self._manager is None:
            self._manager = self._manager_factory()
        return self._manager

    def _default_manager_factory(self):
        from mornye.extensions.manager import ExtensionManager

        # auto_install_downloads=False: registry-driven auto-install happens
        # only through the mornye client's documented sync (see _client_for).
        return ExtensionManager(auto_install_downloads=False)

    # ------------------------------------------------------------------
    # operator-supplied extension sources
    # ------------------------------------------------------------------

    def _local_archives(self) -> list[Path]:
        """Expand configured local paths to concrete archive files (sorted)."""
        archives: list[Path] = []
        for path in self._local_extensions:
            if path.is_file():
                archives.append(path)
                continue
            if not path.is_dir():
                logger.warning("configured extension path vanished: %s", path)
                continue
            found = (
                p for p in path.iterdir() if p.is_file() and p.suffix.lower() in ARCHIVE_SUFFIXES
            )
            archives.extend(sorted(found, key=lambda p: p.name.lower()))
        # Deduplicate while keeping order.
        seen: set[Path] = set()
        unique = [a for a in archives if not (a in seen or seen.add(a))]
        return unique

    @staticmethod
    def _archive_identity(path: Path) -> tuple[str, str] | None:
        """Read (id, version) from the archive's manifest.json without installing.

        Returns None when the archive is not readable; installation then
        simply proceeds and lets Mornye's own validation complain.
        """
        try:
            with zipfile.ZipFile(path) as zf:
                if "manifest.json" not in zf.namelist():
                    return None
                manifest = json.loads(zf.read("manifest.json"))
            ext_id = str(manifest.get("id") or manifest.get("name") or "").strip()
            version = str(manifest.get("version") or "").strip()
            if not ext_id:
                return None
            return ext_id, version
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            return None

    def prepare_extensions(self) -> list[str]:
        """Install operator-supplied local extension archives offline.

        Called once at startup, before any Mornye client exists.  Archives
        whose extension id is already installed at the same version are
        skipped; one failing archive never aborts the rest.  Returns the ids
        that were (re-)installed.
        """
        if not self._local_extensions:
            return []
        try:
            manager = self._extension_manager()
        except Exception as exc:  # pragma: no cover - mornye not installed
            logger.warning(
                "mornye extension manager unavailable, local extensions not "
                "installed: %s: %s",
                type(exc).__name__,
                str(exc)[:200],
            )
            return []
        installed_ids: list[str] = []
        for archive in self._local_archives():
            identity = self._archive_identity(archive)
            if identity is not None:
                ext_id, version = identity
                existing = manager.get_installed(ext_id)
                if existing is not None and not version:
                    # No version in the manifest: keep whatever is installed.
                    logger.debug("local extension %s kept as installed", ext_id)
                    continue
                if existing is not None and str(existing.version) == version:
                    logger.debug(
                        "local extension %s already at version %s - skipping",
                        ext_id,
                        version,
                    )
                    continue
            try:
                ext = manager.install_from_file(archive)
            except Exception as exc:  # one bad archive must not kill the rest
                logger.warning(
                    "could not install local extension archive %s: %s: %s",
                    archive.name,
                    type(exc).__name__,
                    str(exc)[:200],
                )
                continue
            ext_id = str(getattr(ext, "name", "") or "").strip()
            if ext_id:
                installed_ids.append(ext_id)
                logger.info("installed local extension %s from %s", ext_id, archive.name)
        return installed_ids

    # ------------------------------------------------------------------
    # capability probes
    # ------------------------------------------------------------------

    def supported_qualities(self) -> tuple[str, ...]:
        return SUPPORTED_QUALITIES

    def supported_link_labels(self) -> tuple[str, ...]:
        labels: list[str] = ["Spotify", "Apple Music", "SoundCloud", "YouTube", "Pandora"]
        try:
            from mornye.core.extension_metadata import SITES

            labels.extend(site.label for site in SITES)
        except Exception:  # pragma: no cover - defensive
            logger.warning("could not list Mornye catalogue sites")
        try:
            for ext in self._extension_manager().list_installed():
                labels.append(ext.display_name or ext.name)
        except Exception:  # pragma: no cover - defensive
            logger.debug("could not list installed Mornye extensions", exc_info=True)
        seen: set[str] = set()
        unique = []
        for label in labels:
            if label and label.lower() not in seen:
                seen.add(label.lower())
                unique.append(label)
        return tuple(unique)

    def metadata_ready(self) -> bool:
        """True when at least one metadata source is available offline.

        Without the operator-installed utilities extension (or any other
        installed metadata-bearing extension) link resolution can only fail;
        this probe lets startup log an actionable hint instead.
        """
        try:
            manager = self._extension_manager()
            if manager.get_installed("utilities") is not None:
                return True
            return bool(manager.list_installed())
        except Exception:  # pragma: no cover - defensive
            return False

    def check_link(self, url: str) -> LinkCheck:
        """Offline pre-check: is this a link the Mornye chain would route?

        Catalogue sites are detected with Mornye's own parser; URLs claimed
        by an installed extension via its ``urlHandler`` patterns; the
        remaining hosts mirror exactly the built-ins Mornye's resolver
        routes.  Anything else is rejected before any job or network call.
        """
        self._mornye_module()  # fail fast if the package is missing
        try:
            from mornye.core.extension_metadata import parse_catalogue_url

            link = parse_catalogue_url(url)
            if link is not None:
                if link.kind in ("track", "album", "playlist"):
                    return LinkCheck(True, link.kind, "catalogue", link.site.label)
                return LinkCheck(
                    False, "", "catalogue-non-item", link.site.label
                )
        except Exception:  # pragma: no cover - defensive
            logger.warning("catalogue URL check failed", exc_info=True)

        if _host_has_label(url, "amazon"):
            return LinkCheck(False, "", "none", "Amazon")

        try:
            ext = self._extension_manager().find_extension_for_url(url)
        except Exception:
            ext = None
        if ext is not None:
            return LinkCheck(True, "unknown", "extension", ext.display_name or ext.name)

        if _SPOTIFY_URI.match(url.strip()):
            return LinkCheck(True, "unknown", "builtin", "Spotify")
        for domain in _TENTATIVE_HOSTS:
            if _host_matches(url, domain):
                return LinkCheck(True, "unknown", "builtin", domain)
        return LinkCheck(False, "", "none", "")

    # ------------------------------------------------------------------
    # link resolution (worker expansion phase)
    # ------------------------------------------------------------------

    async def resolve(self, url: str) -> Resolution:
        # Cheap, offline pre-checks using Mornye's own catalogue parser:
        # a page on a known catalogue site that is not a track/album/playlist
        # link, and Amazon links, are unsupported before any network call.
        from mornye.core.extension_metadata import parse_catalogue_url, site_for_url

        site = site_for_url(url or "")
        if site is not None:
            link = parse_catalogue_url(url)
            if link is None or link.kind not in ("track", "album", "playlist"):
                raise UnsupportedLinkError(
                    f"That {site.label} page is not a track, album or playlist link."
                )
        if _host_has_label(url or "", "amazon"):
            raise UnsupportedLinkError("Amazon links are not supported by Mornye.")

        client = await self._client_for("LOSSLESS")
        try:
            info, tracks = await client.get_playlist(url)
        except Exception as exc:
            raise self._translate(exc, context="resolve") from exc

        kind = str((info or {}).get("type") or "").strip().lower()
        if not kind:
            kind = "track" if len(tracks) == 1 else "playlist"
        if kind not in ("track", "album", "playlist"):
            kind = "playlist"
        title = str((info or {}).get("name") or "").strip()
        if not tracks:
            raise NoMatchError(
                "The link resolved to no downloadable tracks.",
                detail=f"kind={kind}",
            )
        items: list[ResolvedItem] = []
        for track in tracks:
            ref = str(getattr(track, "external_url", "") or "").strip() or url
            items.append(
                ResolvedItem(
                    ref=ref,
                    title=_clean_meta(getattr(track, "title", "")),
                    performer=_clean_meta(getattr(track, "artists", "")),
                    duration_s=float(getattr(track, "duration_seconds", 0.0) or 0.0),
                )
            )
            self._metadata[ref] = track
        return Resolution(kind=kind, title=title, items=tuple(items))

    # ------------------------------------------------------------------
    # item download (worker item phase)
    # ------------------------------------------------------------------

    async def download(self, request: ItemDownloadRequest) -> DownloadOutcome:
        mornye = self._mornye_module()
        client = await self._client_for(request.quality)
        source = request.ref or ""
        prefetched = None
        meta = self._metadata.get(source)
        if meta is not None:
            prefetched = {source: meta}
        progress_feed = await self._subscribe_progress(request.on_progress)
        try:
            config = client.application_config()
            report = await client.download_request(
                mornye.DownloadRequest(
                    sources=[source], config=config, prefetched=prefetched
                )
            )
        except Exception as exc:
            self._metadata.pop(source, None)
            raise self._translate(exc, context="download") from exc
        finally:
            await self._unsubscribe_progress(progress_feed)

        if report.succeeded:
            result = report.succeeded[0]
            outcome = self._outcome_from_result(result)
            if outcome.ok:
                return outcome
            raise DownloadError(outcome.error_message)
        if report.skipped and report.skipped[0].file_path:
            outcome = self._outcome_from_result_path(
                report.skipped[0].file_path, provider=report.skipped[0].provider or "mornye"
            )
            if outcome.ok:
                return outcome
            raise DownloadError(outcome.error_message)
        if report.failed:
            failure = report.failed[0]
            reason = str(failure.reason or "download failed")[:200]
            raise DownloadError(
                self._safe_reason(reason), detail=f"provider={failure.provider}"
            )
        raise DownloadError("Mornye reported no result for this item.")

    # ------------------------------------------------------------------
    # real download percent via Mornye's internal broadcaster (guarded)
    # ------------------------------------------------------------------

    async def _subscribe_progress(self, on_progress):
        """Subscribe to DownloadBroadcaster stats; None when unavailable.

        Any failure (import, construction, subscribe) degrades silently to
        stage-only cards - percent is an enhancement, never a dependency.
        """
        if on_progress is None:
            return None
        try:
            if self._broadcaster_factory is not None:
                broadcaster = self._broadcaster_factory()
            else:
                from mornye.core.progress import DownloadBroadcaster

                broadcaster = DownloadBroadcaster()
            queue: asyncio.Queue = asyncio.Queue()
            await broadcaster.subscribe(queue)
        except Exception:
            logger.debug("download progress broadcaster unavailable", exc_info=True)
            return None

        async def listen() -> None:
            while True:
                stats = await queue.get()
                sample = self._sample_from_stats(stats)
                if sample is None:
                    continue
                try:
                    on_progress(sample)
                except Exception:
                    logger.debug("progress callback failed", exc_info=True)

        task = asyncio.create_task(listen())
        return broadcaster, queue, task

    @staticmethod
    async def _unsubscribe_progress(feed) -> None:
        if feed is None:
            return
        broadcaster, queue, task = feed
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await broadcaster.unsubscribe(queue)
        except Exception:
            logger.debug("progress unsubscribe failed", exc_info=True)

    @staticmethod
    def _sample_from_stats(stats: object) -> TransferProgress | None:
        """Translate one broadcaster stats dict to a transfer sample.

        Single-concurrency downloads mean the (first) ``downloading`` item
        is ours.  ``progress``/``total_size`` are MiB; a total of 0 means
        unknown size (megabytes only, no percent).  Estimated vs exact
        totals are indistinguishable in these stats.
        """
        if not isinstance(stats, dict):
            return None
        items = stats.get("downloads") or stats.get("queue") or []
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict) or item.get("status") != "downloading":
                continue
            try:
                progress = float(item.get("progress") or 0.0)
                total = float(item.get("total_size") or 0.0)
                speed = float(item.get("speed") or 0.0) or None
                eta_raw = item.get("eta_seconds")
                eta = float(eta_raw) if eta_raw is not None else None
            except (TypeError, ValueError):
                return None
            return TransferProgress(
                progress_mb=progress,
                total_mb=total,
                speed_mbps=speed,
                eta_s=eta,
                stage="downloading",
            )
        return None

    def _outcome_from_result(self, result) -> DownloadOutcome:
        path = str(getattr(result, "file_path", "") or "")
        return self._outcome_from_result_path(
            path,
            provider=str(getattr(result, "provider", "") or "mornye"),
            fmt=str(getattr(result, "format", "") or "") or None,
        )

    def _outcome_from_result_path(
        self, path: str, *, provider: str, fmt: str | None = None
    ) -> DownloadOutcome:
        if not path:
            return DownloadOutcome(
                ok=False,
                error_category=ErrorCategory.DOWNLOAD_ERROR,
                error_message="No file was produced.",
            )
        resolved = Path(path).expanduser().resolve()
        root = self._output_dir.expanduser().resolve()
        try:
            inside = resolved.is_relative_to(root)
        except OSError:  # pragma: no cover - defensive
            inside = False
        if not inside:
            # Provider returned a path outside our temp dir: refuse it.
            return DownloadOutcome(
                ok=False,
                error_category=ErrorCategory.INTERNAL_ERROR,
                error_message="Downloaded file landed outside the allowed directory.",
            )
        if not resolved.is_file():
            return DownloadOutcome(
                ok=False,
                error_category=ErrorCategory.DOWNLOAD_ERROR,
                error_message="The downloaded file disappeared before upload.",
            )
        return DownloadOutcome(
            ok=True,
            file_path=str(resolved),
            file_size=resolved.stat().st_size,
            file_format=fmt,
            provider=provider,
        )

    @staticmethod
    def _safe_reason(reason: str) -> str:
        text = " ".join(reason.split())
        return text[:200] or "Download failed."

    # ------------------------------------------------------------------
    # error translation
    # ------------------------------------------------------------------

    def _translate(self, exc: Exception, *, context: str) -> AdapterError:
        from mornye.core.errors import ErrorKind, MornyeError

        if isinstance(exc, MornyeError):
            kind = exc.kind
            if kind is ErrorKind.INVALID_URL:
                return UnsupportedLinkError(
                    "Mornye rejected this link as unsupported or invalid.",
                    detail=str(exc),
                )
            if kind in (ErrorKind.UNAVAILABLE, ErrorKind.TRACK_NOT_FOUND):
                return NoMatchError(
                    "No matching track could be found for this link.",
                    detail=str(exc),
                )
            if kind is ErrorKind.FILE_IO:
                return DownloadError(
                    "The download could not be written to disk.",
                    detail=str(exc),
                )
            return ProviderError(
                "The music provider failed to serve this item.",
                detail=str(exc),
            )
        message = str(exc)
        if (
            "utilities extension is not installed" in message
            or "utilities.sflx" in message
            # Any unexpected startup/resolve failure on a bare install (no
            # metadata extension at all) is most usefully reported as the
            # missing-extensions operator hint, not as generic backend
            # noise: without extensions nothing can resolve anyway, and the
            # raw exception (proxy parsing, import quirks, ...) misleads.
            or (context in ("startup", "resolve") and not self.metadata_ready())
        ):
            return ProviderError(
                "Mornye metadata extensions are not installed on this server. "
                "Ask the operator to install the extensions they trust (see "
                "the README section on Mornye setup).",
                detail=f"{type(exc).__name__}: {message[:300]}",
            )
        logger.warning("mornye %s failure: %s: %s", context, type(exc).__name__, message)
        return ProviderError(
            "The music backend failed while processing this item.",
            detail=f"{type(exc).__name__}: {message[:300]}",
        )

    # ------------------------------------------------------------------
    # client lifecycle (one client per quality tier, lazily)
    # ------------------------------------------------------------------

    async def _client_for(self, quality: str):
        tier = quality if quality in SUPPORTED_QUALITIES else "LOSSLESS"
        client = self._clients.get(tier)
        if client is not None:
            return client
        mornye = self._mornye_module()
        import logging as _logging

        client = mornye.AsyncMornye(
            output_dir=str(self._output_dir),
            services=list(self._services) or None,
            quality=tier,
            filename_format="{title} - {artist}",
            use_track_numbers=False,
            use_artist_subfolders=False,
            use_album_subfolders=False,
            create_playlist_subfolders=False,
            max_concurrent_downloads=1,
            timeout_s=self._timeout_s,
            registries=list(self._registries) or None,
            # Only sync when the operator configured registries: that is the
            # documented way Mornye installs download providers at startup.
            sync_extensions=bool(self._registries),
            save_lrc=False,  # no .lrc sidecars in the temp dir
            save_canvas=False,  # no canvas sidecars in the temp dir
            save_animated_artwork=False,  # no artwork sidecars either
            log_level=_logging.WARNING,
        )
        try:
            await client.__aenter__()
        except Exception as exc:
            raise self._translate(exc, context="startup") from exc
        self._clients[tier] = client
        logger.info("mornye client ready (quality=%s)", tier)
        return client

    async def aclose(self) -> None:
        self._metadata.clear()
        while self._clients:
            tier, client = self._clients.popitem()
            try:
                await client.aclose()
            except Exception:  # pragma: no cover - defensive
                logger.warning("error closing mornye client %s", tier, exc_info=True)
