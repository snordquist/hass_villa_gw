"""Tests for the villa_gw combined doorbell-recordings media source.

Mirrors the repo's stub-and-importlib harness (no real Home Assistant install):
homeassistant.* is stubbed, the module is loaded by path, and async_browse_media
is monkeypatched per test.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "villa_gw"


# ──────────────────────────────────────────── stub homeassistant.*

def _stub(name, **attrs):
    mod = sys.modules.get(name) or types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


class _BrowseMediaSource:
    def __init__(self, *, domain=None, identifier=None, media_class=None,
                 media_content_type=None, title=None, can_play=False,
                 can_expand=False, children=None, children_media_class=None,
                 thumbnail=None):
        self.domain = domain
        self.identifier = identifier
        self.media_class = media_class
        self.media_content_type = media_content_type
        self.title = title
        self.can_play = can_play
        self.can_expand = can_expand
        self.children = children
        self.children_media_class = children_media_class
        self.thumbnail = thumbnail


class _MediaSource:
    def __init__(self, domain):
        self.domain = domain


class _Unresolvable(Exception):
    pass


_stub("homeassistant")
_stub("homeassistant.core", HomeAssistant=type("HomeAssistant", (), {}))
_stub("homeassistant.components")
_stub(
    "homeassistant.components.media_player",
    MediaClass=type(
        "MediaClass", (),
        {"VIDEO": "video", "DIRECTORY": "directory", "IMAGE": "image"},
    ),
)
_stub(
    "homeassistant.components.media_source",
    async_browse_media=lambda *a, **k: None,  # patched per test
)
_stub("homeassistant.components.media_source.error", Unresolvable=_Unresolvable)
_stub(
    "homeassistant.components.media_source.models",
    BrowseMediaSource=_BrowseMediaSource,
    MediaSource=_MediaSource,
    MediaSourceItem=type("MediaSourceItem", (), {}),
    PlayMedia=type("PlayMedia", (), {}),
)


# ──────────────────────────────────────────── load module under test

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pkg = types.ModuleType("villa_gw_mstest")
pkg.__path__ = [str(PKG)]
sys.modules["villa_gw_mstest"] = pkg
_load("villa_gw_mstest.const", PKG / "const.py")
ms = _load("villa_gw_mstest.media_source", PKG / "media_source.py")


# ──────────────────────────────────────────── helpers

def _file(domain, title, thumbnail=None, media_class="video"):
    return _BrowseMediaSource(
        domain=domain, identifier=title, media_class=media_class,
        media_content_type="video/mp4", title=title,
        can_play=True, can_expand=False, thumbnail=thumbnail,
    )


def _folder(domain, children):
    return _BrowseMediaSource(
        domain=domain, identifier="", title="root",
        can_play=False, can_expand=True, children=children,
    )


def _patch(local=None, drive=None, local_exc=None, drive_exc=None):
    async def fake_browse(hass, uri):
        if uri == ms.LOCAL_SOURCE_URI:
            if local_exc:
                raise local_exc
            return _folder("media_source", local or [])
        if uri == ms.DRIVE_SOURCE_URI:
            if drive_exc:
                raise drive_exc
            return _folder("gdrive_upload", drive or [])
        raise AssertionError(f"unexpected uri {uri}")
    return patch.object(ms, "async_browse_media", new=fake_browse)


def _browse():
    src = ms.VillaGwRecordingsMediaSource(MagicMock())
    return asyncio.run(src.async_browse_media(MagicMock()))


# ──────────────────────────────────────────── tests

def test_dedup_drops_drive_clip_present_locally():
    local = [
        _file("media_source", "2026-05-22_19-04-32_doorbell.mp4"),
        _file("media_source", "2026-05-22_19-04-32_doorbell.jpg", media_class="image"),
    ]
    drive = [
        _file("gdrive_upload", "2026-05-22_19-04-32_doorbell.mp4", thumbnail="https://drive/t"),
        _file("gdrive_upload", "2026-04-01_08-00-00_doorbell.mp4", thumbnail="https://drive/t2"),
    ]
    with _patch(local, drive):
        node = _browse()
    titles = [c.title for c in node.children]
    assert titles.count("2026-05-22_19-04-32_doorbell.mp4") == 1
    kept = next(c for c in node.children if c.title == "2026-05-22_19-04-32_doorbell.mp4")
    assert kept.domain == "media_source"  # local preferred
    assert "2026-04-01_08-00-00_doorbell.mp4" in titles  # older drive-only kept
    assert "2026-05-22_19-04-32_doorbell.jpg" in titles  # local sidecar kept


def test_drive_thumbnail_is_stripped():
    drive = [_file("gdrive_upload", "2026-04-01_08-00-00_doorbell.mp4", thumbnail="https://drive/t")]
    with _patch([], drive):
        node = _browse()
    drive_child = next(c for c in node.children if c.domain == "gdrive_upload")
    assert drive_child.thumbnail is None


def test_local_children_passthrough_unchanged():
    jpg = _file("media_source", "2026-05-22_19-04-32_doorbell.jpg", thumbnail="/media/x.jpg", media_class="image")
    with _patch([jpg], []):
        node = _browse()
    assert len(node.children) == 1
    assert node.children[0].thumbnail == "/media/x.jpg"  # local thumbnail intact


def test_sorted_newest_first():
    local = [
        _file("media_source", "2026-04-01_08-00-00_doorbell.mp4"),
        _file("media_source", "2026-05-22_19-04-32_doorbell.mp4"),
    ]
    with _patch(local, []):
        node = _browse()
    assert [c.title for c in node.children] == [
        "2026-05-22_19-04-32_doorbell.mp4",
        "2026-04-01_08-00-00_doorbell.mp4",
    ]


def test_drive_failure_degrades_to_local_only():
    local = [_file("media_source", "2026-05-22_19-04-32_doorbell.mp4")]
    with _patch(local=local, drive_exc=_Unresolvable("drive down")):
        node = _browse()
    assert [c.domain for c in node.children] == ["media_source"]


def test_local_failure_degrades_to_drive_only():
    drive = [_file("gdrive_upload", "2026-04-01_08-00-00_doorbell.mp4")]
    with _patch(local_exc=RuntimeError("local down"), drive=drive):
        node = _browse()
    assert [c.domain for c in node.children] == ["gdrive_upload"]


def test_non_playable_children_filtered():
    folder = _BrowseMediaSource(domain="media_source", title="subdir",
                                can_play=False, can_expand=True)
    vid = _file("media_source", "2026-05-22_19-04-32_doorbell.mp4")
    with _patch([folder, vid], []):
        node = _browse()
    assert [c.title for c in node.children] == ["2026-05-22_19-04-32_doorbell.mp4"]


def test_resolve_raises_unresolvable():
    src = ms.VillaGwRecordingsMediaSource(MagicMock())
    with pytest.raises(_Unresolvable):
        asyncio.run(src.async_resolve_media(MagicMock()))


def test_local_jpg_sidecar_does_not_hide_drive_video():
    # Local has only the .jpg snapshot (its .mp4 rotated out / recording failed);
    # Drive still has the .mp4 — the Drive video must be kept, not shadowed.
    local = [_file("media_source", "2026-03-01_07-00-00_doorbell.jpg", media_class="image")]
    drive = [_file("gdrive_upload", "2026-03-01_07-00-00_doorbell.mp4")]
    with _patch(local, drive):
        node = _browse()
    pairs = [(c.domain, c.title) for c in node.children]
    assert ("gdrive_upload", "2026-03-01_07-00-00_doorbell.mp4") in pairs  # drive video kept
    assert ("media_source", "2026-03-01_07-00-00_doorbell.jpg") in pairs  # local sidecar kept


def test_none_titled_child_is_filtered():
    bad = _BrowseMediaSource(domain="media_source", title=None, can_play=True)
    good = _file("media_source", "2026-05-22_19-04-32_doorbell.mp4")
    with _patch([bad, good], []):
        node = _browse()
    assert [c.title for c in node.children] == ["2026-05-22_19-04-32_doorbell.mp4"]
