"""Combined doorbell-recordings media source: local rolling cache + Drive archive.

Aggregates the local doorbell folder (``media-source://media_source/local/doorbell``)
and the gdrive_upload Drive archive (``media-source://gdrive_upload``) into one
flat, browseable list, deduplicated by filename stem with the **local** copy
preferred (it carries a paired ``.jpg`` thumbnail and streams faster). The
gallery card cannot deduplicate across sources itself, so we do it here.

Drive children carry Google's ``thumbnailLink`` (auth-/CORS-gated, fails to load
in the browser); we null it so the card falls back to first-frame capture via
the gdrive HA proxy instead of rendering a broken image.

This is doorbell-specific glue; it deliberately lives in villa_gw rather than in
the generic gdrive_upload integration.
"""

from __future__ import annotations

import logging

from homeassistant.components.media_player import MediaClass
from homeassistant.components.media_source import async_browse_media
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.components.media_source.models import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

LOCAL_SOURCE_URI = "media-source://media_source/local/doorbell"
DRIVE_SOURCE_URI = "media-source://gdrive_upload"


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    """Return the combined doorbell-recordings media source."""
    return VillaGwRecordingsMediaSource(hass)


def _stem(title: str) -> str:
    """Filename stem without its final extension."""
    return title.rsplit(".", 1)[0] if "." in title else title


class VillaGwRecordingsMediaSource(MediaSource):
    """Merge local + Drive doorbell clips into one deduplicated browse list."""

    name = "Türklingel-Aufnahmen"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Never called: all playable children carry foreign-domain content ids."""
        raise Unresolvable(
            "villa_gw recordings source exposes only foreign-domain children"
        )

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Return one flat, deduplicated list merged from local + Drive."""
        local_children = await self._safe_children(LOCAL_SOURCE_URI)
        drive_children = await self._safe_children(DRIVE_SOURCE_URI)

        # Only local *videos* shadow a Drive clip; a lone .jpg snapshot sidecar
        # must not hide the Drive video it is a thumbnail for.
        local_video_stems = {
            _stem(c.title)
            for c in local_children
            if c.media_class == MediaClass.VIDEO
        }
        deduped_drive: list[BrowseMediaSource] = []
        for child in drive_children:
            if _stem(child.title) in local_video_stems:
                continue  # same video exists locally → prefer local
            child.thumbnail = None  # drop Google's broken thumbnailLink
            deduped_drive.append(child)

        children = local_children + deduped_drive
        children.sort(key=lambda c: c.title, reverse=True)  # newest first

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier="",
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=self.name,
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.VIDEO,
        )

    async def _safe_children(self, uri: str) -> list[BrowseMediaSource]:
        """Browse a sub-source; return its playable children, or [] on failure."""
        try:
            node = await async_browse_media(self.hass, uri)
        except Exception as err:  # noqa: BLE001 - gallery must never hard-fail
            _LOGGER.warning("Doorbell gallery: source %s unavailable: %s", uri, err)
            return []
        return [
            child
            for child in (node.children or [])
            if child.can_play and child.title
        ]
