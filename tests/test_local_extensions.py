"""Tests for the adapter's operator-supplied extension sources.

- ``prepare_extensions`` installs local ``.sflx`` archives offline through a
  fake ExtensionManager (no network, no real installs),
- archives already installed at the same version are skipped,
- one broken archive never aborts the rest,
- ``_client_for`` passes the configured registries and the matching
  ``sync_extensions`` switch to Mornye clients (captured with a stub class).
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Self

import pytest

from bot.mornye import RealMornyeAdapter
from tests.fakes import FakeExtensionManager, FakeInstalledExtension


def make_archive(path: Path, ext_id: str, version: str) -> Path:
    manifest = {
        "id": ext_id,
        "name": ext_id,
        "version": version,
        "runtime": "python",
        "entryPoint": "main.py",
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("main.py", "# placeholder\n")
    return path


def build_adapter(
    tmp_path: Path,
    local: tuple[Path, ...],
    manager: FakeExtensionManager,
) -> RealMornyeAdapter:
    return RealMornyeAdapter(
        output_dir=tmp_path / "tmp",
        config_dir=tmp_path / "mornye",
        local_extensions=local,
        manager_factory=lambda: manager,
    )


def test_prepare_extensions_installs_all_archives_in_folder(tmp_path: Path) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    make_archive(folder / "utilities.sflx", "utilities", "0.3.1")
    make_archive(folder / "tidal-web.sflx", "tidal-web", "1.2.14")
    manager = FakeExtensionManager()

    adapter = build_adapter(tmp_path, (folder,), manager)
    installed = adapter.prepare_extensions()

    assert sorted(installed) == ["tidal-web", "utilities"]
    assert sorted(Path(c).name for c in manager.install_from_file_calls) == [
        "tidal-web.sflx",
        "utilities.sflx",
    ]


def test_prepare_extensions_accepts_single_file_and_skips_other_suffixes(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    archive = make_archive(folder / "one.sflx", "one", "1.0.0")
    (folder / "notes.txt").write_text("not an archive")
    (folder / "photo.jpg").write_bytes(b"jpg")
    manager = FakeExtensionManager()

    adapter = build_adapter(tmp_path, (archive,), manager)
    assert adapter.prepare_extensions() == ["one"]
    assert manager.install_from_file_calls == [str(archive)]


def test_prepare_extensions_skips_current_versions(tmp_path: Path) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    make_archive(folder / "one.sflx", "one", "1.0.0")
    manager = FakeExtensionManager(
        installed={"one": FakeInstalledExtension("one", "1.0.0")}
    )

    adapter = build_adapter(tmp_path, (folder,), manager)
    assert adapter.prepare_extensions() == []
    assert manager.install_from_file_calls == []


def test_prepare_extensions_reinstalls_when_version_differs(tmp_path: Path) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    make_archive(folder / "one.sflx", "one", "2.0.0")
    manager = FakeExtensionManager(
        installed={"one": FakeInstalledExtension("one", "1.0.0")}
    )

    adapter = build_adapter(tmp_path, (folder,), manager)
    assert adapter.prepare_extensions() == ["one"]


def test_prepare_extensions_one_broken_archive_does_not_abort_rest(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    broken = folder / "broken.sflx"
    broken.write_bytes(b"this is not a zip file at all")
    make_archive(folder / "good.sflx", "good", "1.0.0")

    class PickyManager(FakeExtensionManager):
        def install_from_file(self, path, settings=None):
            if Path(path).name == "broken.sflx":
                raise ValueError("corrupt archive")
            return super().install_from_file(path, settings=settings)

    adapter = build_adapter(tmp_path, (folder,), PickyManager())
    installed = adapter.prepare_extensions()

    assert installed == ["good"]


def test_prepare_extensions_without_local_paths_is_a_noop(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    adapter = build_adapter(tmp_path, (), manager)
    assert adapter.prepare_extensions() == []
    assert manager.install_from_file_calls == []


def test_local_archives_deduplicates_and_scans_multiple_folders(
    tmp_path: Path,
) -> None:
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    for folder in (folder_a, folder_b):
        folder.mkdir()
    make_archive(folder_a / "one.sflx", "one", "1.0.0")
    make_archive(folder_b / "two.mornye-ext", "two", "1.0.0")
    manager = FakeExtensionManager()

    adapter = build_adapter(tmp_path, (folder_a, folder_a, folder_b), manager)
    adapter.prepare_extensions()

    assert len(manager.install_from_file_calls) == 2  # deduplicated


def test_prepare_extensions_survives_manager_failure(tmp_path: Path) -> None:
    def broken_factory() -> object:
        raise ImportError("mornye is not installed")

    adapter = RealMornyeAdapter(
        output_dir=tmp_path / "tmp",
        config_dir=tmp_path / "mornye",
        local_extensions=(tmp_path,),
        manager_factory=broken_factory,
    )
    assert adapter.prepare_extensions() == []


async def test_client_for_receives_registries_and_sync_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wiring the README documents: registries -> mornye client kwargs."""
    captured: dict = {}

    class StubClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

        async def __aenter__(self) -> Self:
            return self

        async def aclose(self) -> None:
            return None

    import mornye as real_mornye

    monkeypatch.setattr(real_mornye, "AsyncMornye", StubClient)

    adapter = RealMornyeAdapter(
        output_dir=tmp_path / "tmp",
        config_dir=tmp_path / "mornye",
        registries=("https://reg.example/registry.json",),
    )
    try:
        await adapter._client_for("LOSSLESS")
    finally:
        await adapter.aclose()

    assert captured["registries"] == ["https://reg.example/registry.json"]
    assert captured["sync_extensions"] is True


async def test_client_for_without_registries_keeps_sync_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    class StubClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

        async def __aenter__(self) -> Self:
            return self

        async def aclose(self) -> None:
            return None

    import mornye as real_mornye

    monkeypatch.setattr(real_mornye, "AsyncMornye", StubClient)

    adapter = RealMornyeAdapter(
        output_dir=tmp_path / "tmp",
        config_dir=tmp_path / "mornye",
    )
    try:
        await adapter._client_for("LOSSLESS")
    finally:
        await adapter.aclose()

    assert captured["registries"] is None
    assert captured["sync_extensions"] is False


def test_archive_identity_reads_manifest(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "x.sflx", "x", "3.2.1")
    assert RealMornyeAdapter._archive_identity(archive) == ("x", "3.2.1")

    not_a_zip = tmp_path / "plain.sflx"
    not_a_zip.write_bytes(b"junk")
    assert RealMornyeAdapter._archive_identity(not_a_zip) is None
