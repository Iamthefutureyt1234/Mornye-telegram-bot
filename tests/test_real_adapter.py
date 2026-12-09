"""Offline contract tests for the real Mornye adapter.

These exercise the pinned ``mornye==2.0.6`` package WITHOUT credentials and
WITHOUT provider network traffic:

- ``check_link`` uses Mornye's own offline catalogue parser,
- the capability probes are offline,
- ``resolve`` on a bare install (no operator-installed extensions) maps the
  library's "utilities extension is not installed" RuntimeError to the
  operator-facing ProviderError instead of leaking a traceback.

No real downloads happen here.
"""

from __future__ import annotations

import pytest

from bot.mornye import ProviderError, RealMornyeAdapter, UnsupportedLinkError


@pytest.fixture
def adapter(tmp_path):
    return RealMornyeAdapter(
        output_dir=tmp_path / "tmp",
        config_dir=tmp_path / "mornye",
    )


def test_check_link_catalogue_detection(adapter) -> None:
    check = adapter.check_link("https://tidal.com/browse/track/12345")
    assert check.supported and check.kind == "track" and check.source == "catalogue"

    check = adapter.check_link("https://tidal.com/browse/playlist/99")
    assert check.supported and check.kind == "playlist"

    check = adapter.check_link("https://www.deezer.com/track/1111")
    assert check.supported and check.kind == "track"

    # A known site page that is not a track/album/playlist is not accepted.
    check = adapter.check_link("https://tidal.com/browse/artist/7")
    assert not check.supported


def test_check_link_spotify_shape(adapter) -> None:
    check = adapter.check_link("https://open.spotify.com/track/4uLU6hMC")
    assert check.supported and check.source == "builtin"
    check = adapter.check_link("spotify:track:4uLU6hMCjELv3ViQtBDjxl")
    assert check.supported


def test_check_link_rejects_unknown_and_amazon(adapter) -> None:
    assert not adapter.check_link("https://example.com/whatever").supported
    assert not adapter.check_link("https://random.example.org/track/1").supported
    assert not adapter.check_link("https://music.amazon.com/albums/b09xyz").supported


def test_supported_qualities_are_the_verified_tiers(adapter) -> None:
    assert adapter.supported_qualities() == (
        "HI_RES_LOSSLESS",
        "HI_RES",
        "LOSSLESS",
        "HIGH",
        "LOW",
        "DOLBY_ATMOS",
    )


def test_supported_link_labels_listed_offline(adapter) -> None:
    labels = adapter.supported_link_labels()
    assert "Spotify" in labels
    assert "Tidal" in labels


def test_metadata_ready_returns_bool_offline(adapter) -> None:
    assert isinstance(adapter.metadata_ready(), bool)


async def test_resolve_without_extensions_maps_to_operator_hint(adapter) -> None:
    """A bare Mornye install cannot resolve anything (extensions are
    operator-installed).  The adapter must translate that into a clear
    operator-facing ProviderError, never a raw traceback."""
    with pytest.raises(ProviderError) as excinfo:
        await adapter.resolve("https://open.spotify.com/track/4uLU6hMC")
    assert "metadata extensions" in excinfo.value.safe_message
    assert "Traceback" not in excinfo.value.safe_message
    await adapter.aclose()


async def test_invalid_url_kind_is_reported_not_swallowed(adapter) -> None:
    """Unsupported hosts must fail as UnsupportedLink, not as provider noise."""
    with pytest.raises(UnsupportedLinkError):
        # The catalogue parser rejects a known-site non-item link.
        await adapter.resolve("https://tidal.com/browse/artist/7")
    await adapter.aclose()
