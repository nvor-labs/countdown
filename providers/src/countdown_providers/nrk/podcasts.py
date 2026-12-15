"""NRK's answers read into the store contract's shapes: a touchscreen's shows (PodcastShow), with the owner's progress.

The same reading as countdown-server's broker/services/podcasts.py, which its getPodcastPlayback still uses, so a list
this provider writes is the one the broker's would have been:

- the catalogue's shows and episodes (radio/catalog/podcast/...), which need no login and whose shape is known;
- the owner's favourites and listening progress (radio/userdata/<sub>/...), whose exact shapes NRK doesn't publish:
  read tolerantly, by the fields radio.nrk.no's own answers are known to have and a few it might, and an entry this
  can't read is logged by its field names only (never its values, which are the owner's) and left out;
- positions, which NRK gives as ISO 8601 durations (PT57M7S), or as "finished".
"""

import logging
import re
from datetime import UTC, datetime
from typing import Any

from countdown_api.models import PodcastProgress

logger = logging.getLogger(__name__)

# The contract's ids: a show's (NrkPodcastId) and an episode's.
PODCAST_ID = re.compile(r"^[a-z0-9_-]{1,80}$")
EPISODE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# A show's newest episodes, at most (PodcastShow.episodes).
MAX_EPISODES = 20
# The width of the pictures picked, in pixels.
IMAGE_WIDTH = 600
FINISHED = frozenset({"finished", "completed", "done"})
_DURATION = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:[.,]\d+)?)S)?)?$"
)
# The fields progress_of reads.
PROGRESS_FIELDS = frozenset(
    {"position", "time", "inProgress", "progress", "playbackPosition", "finished", "status", "state"}
)


def duration_s(value: object) -> int | None:
    """Return an ISO 8601 duration (PT57M7S) as whole seconds, or a number of seconds as one; None for neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return max(0, int(value))
    if not isinstance(value, str):
        return None
    match = _DURATION.match(value.strip().upper())
    if match is None or value.strip().upper() in {"P", "PT"}:
        return None
    parts = {name: float((part or "0").replace(",", ".")) for name, part in match.groupdict().items()}
    return int(parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"])


def image_url(images: object) -> str | None:
    """Return the picture about IMAGE_WIDTH wide of NRK's list of sizes ({url or uri, width}); None without one."""
    sizes = []
    for image in images if isinstance(images, list) else []:
        if not isinstance(image, dict):
            continue
        url = image.get("url") or image.get("uri")
        width = image.get("width")
        if isinstance(url, str) and url.startswith("https://") and isinstance(width, int):
            sizes.append((width, url))
    if not sizes:
        return None
    # The narrowest that's wide enough, or else the widest.
    wide_enough = [size for size in sizes if size[0] >= IMAGE_WIDTH]
    return min(wide_enough)[1] if wide_enough else max(sizes)[1]


def progress_of(value: object) -> PodcastProgress | None:
    """Return the progress NRK's answer says, or None for not started (or one this can't read).

    "finished" (as the value, or as its `progress`, `status` or `state`, or `finished: true`) is finished, at 0;
    otherwise a position, as an ISO 8601 duration, at the value itself or under `position`, `time`, `inProgress` or
    `progress`.
    """
    if isinstance(value, str):
        if value.strip().lower() in FINISHED:
            return PodcastProgress(position_s=0, finished=True)
        seconds = duration_s(value) if value.strip().upper().startswith("P") else None
        return PodcastProgress(position_s=seconds, finished=False) if seconds is not None else None
    if not isinstance(value, dict):
        return None
    if value.get("finished") is True or any(
        isinstance(value.get(key), str) and value[key].strip().lower() in FINISHED
        for key in ("progress", "status", "state")
    ):
        return PodcastProgress(position_s=0, finished=True)
    for key in ("position", "time", "inProgress", "progress", "playbackPosition"):
        if key in value and (found := progress_of(value[key])) is not None:
            return found
    return None


def _known_progress(value: dict[str, Any]) -> bool:
    """Whether a progress entry has any field progress_of reads, so one it reads nothing from is NRK's not started."""
    return bool(PROGRESS_FIELDS & set(value))


def _dict(value: object) -> dict[str, Any]:
    """Return `value` if it's an object of NRK's, else an empty one."""
    return value if isinstance(value, dict) else {}


def _shape(value: object) -> str:
    """Return a value's shape for a log: its type, and a dict's field names; never a value."""
    if isinstance(value, dict):
        return "{" + ",".join(sorted(map(str, value))) + "}"
    return type(value).__name__


def _items(answer: object, *names: str) -> list[Any] | None:
    """Return the list an answer is, or has under one of `names` (or `_embedded`'s); None when it has none."""
    if isinstance(answer, list):
        return answer
    if not isinstance(answer, dict):
        return None
    for holder in (answer, answer.get("_embedded")):
        if isinstance(holder, dict):
            for name in names:
                if isinstance(holder.get(name), list):
                    return holder[name]
    return None


def _link(item: dict[str, Any], name: str) -> str | None:
    links = item.get("_links")
    link = links.get(name) if isinstance(links, dict) else None
    href = link.get("href") if isinstance(link, dict) else None
    return href if isinstance(href, str) else None


def favourite_podcasts(answer: object) -> list[str]:
    """Return the ids of the podcasts among the owner's NRK favourites, in NRK's order (programmes and series left out).

    An entry's kind is its `favouriteContentType` (or `type`), else its link's (/favourites/<kind>/<id>); its id is
    its `favouriteContentId` (or `seriesId`, `podcastId`), else its `podcasts` link's last part, else its own link's.
    Never its `id`: that's NRK's id for the favourite (32 hex digits), which the catalogue doesn't know.
    """
    items = _items(answer, "favourites", "items")
    if items is None:
        logger.warning("NRK's favourites weren't a list NRK is known to answer: %s", _shape(answer))
        return []
    found: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        href = _link(item, "self") or ""
        linked = re.search(r"/favourites/([a-z]+)/([^/?#]+)", href)
        kind = item.get("favouriteContentType") or item.get("type") or (linked.group(1) if linked else None)
        catalogue = re.search(r"/catalog/podcast/([^/?#]+)", _link(item, "podcasts") or "")
        ids = [item.get(key) for key in ("favouriteContentId", "seriesId", "podcastId")]
        ids += [catalogue.group(1) if catalogue else None, linked.group(2) if linked else None]
        podcast_id = next((value for value in ids if isinstance(value, str) and PODCAST_ID.match(value)), None)
        if not isinstance(kind, str) or podcast_id is None:
            logger.warning("An NRK favourite this can't read: %s", _shape(item))
            continue
        if kind.lower() == "podcast" and podcast_id not in found:
            found.append(podcast_id)
    return found


def show_of(podcast_id: str, podcast: dict[str, Any], episodes: dict[str, Any], *, pinned: bool) -> dict[str, Any]:
    """Return a PodcastShow, without progress yet, from the catalogue's show and its newest episodes."""
    series = _dict(podcast.get("series"))
    titles = _dict(series.get("titles"))
    title = titles.get("title")
    picture = image_url(series.get("squareImage")) or image_url(series.get("image"))
    return {
        "id": podcast_id,
        "title": title if isinstance(title, str) else podcast_id,
        "image_url": picture,
        "pinned": pinned,
        "episodes": [
            episode for item in _items(episodes, "episodes") or [] if (episode := _episode(item, picture)) is not None
        ][:MAX_EPISODES],
    }


def _episode(item: object, show_picture: str | None) -> dict[str, Any] | None:
    """Return a PodcastEpisode of the catalogue's episode, or None for one without what the contract needs."""
    if not isinstance(item, dict):
        return None
    episode_id, date = item.get("episodeId"), item.get("date")
    titles = _dict(item.get("titles"))
    seconds = duration_s(item.get("durationInSeconds"))
    if seconds is None:
        seconds = duration_s(item.get("duration"))
    published = _instant(date)
    if not (isinstance(episode_id, str) and EPISODE_ID.match(episode_id)) or published is None:
        return None
    picture = image_url(item.get("squareImage")) or image_url(item.get("image"))
    return {
        "id": episode_id,
        "title": title if isinstance(title := titles.get("title"), str) else "",
        "published_at": published,
        "duration_s": seconds or 0,
        "image_url": picture if picture != show_picture else None,
        "progress": None,
    }


def _instant(value: object) -> str | None:
    """Return NRK's date and time (2026-11-27T19:00:00+01:00) in UTC, ISO 8601; None for one without its offset."""
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant.astimezone(UTC).isoformat() if instant.tzinfo is not None else None


def progresses_link(episodes: dict[str, Any]) -> str | None:
    """Return the episodes page's `progresses` link, for the owner's progress on all of them in one call."""
    links = episodes.get("_links")
    found = links.get("progresses") if isinstance(links, dict) else None
    for link in found if isinstance(found, list) else [found]:
        if isinstance(link, dict) and isinstance(link.get("href"), str):
            return link["href"]
    return None


def progress_by_episode(answer: object, episode_ids: list[str]) -> dict[str, PodcastProgress]:
    """Return the owner's progress on the episodes `episode_ids`, from NRK's answer to a progresses link.

    An entry is matched to an episode by any of its ids (`episodeId`, `contentId`, `id`, `progressId`, its link)
    that is the episode's id or ends in it (NRK's "<show>|<episode>"). Not started is left out.
    """
    items = _items(answer, "progresses", "items", "progress")
    if items is None:
        if answer not in (None, {}):
            logger.warning("NRK's progresses weren't a list NRK is known to answer: %s", _shape(answer))
        return {}
    wanted = set(episode_ids)
    found: dict[str, PodcastProgress] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        names = [item.get(key) for key in ("episodeId", "contentId", "id", "progressId")] + [_link(item, "self")]
        episode_id = next(
            (
                part
                for name in names
                if isinstance(name, str)
                for part in (name, re.split(r"[|/]|%7C", name)[-1])
                if part in wanted
            ),
            None,
        )
        if episode_id is None:
            continue
        progress = progress_of(item)
        if progress is not None:
            found[episode_id] = progress
        elif not _known_progress(item):
            logger.warning("An NRK progress this can't read: %s", _shape(item))
    return found


def with_progress(show: dict[str, Any], progress: dict[str, PodcastProgress]) -> dict[str, Any]:
    """Return the show with each episode's progress, as `progress` (progress_by_episode's) has it."""
    return {
        **show,
        "episodes": [
            {**episode, "progress": progress[episode["id"]].model_dump() if episode["id"] in progress else None}
            for episode in show["episodes"]
        ],
    }
