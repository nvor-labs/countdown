"""The looks the Spotify panel can have (the config's style).

Each matches the departures style of the same name. A style draws both pages: what's playing, and the top tracks and
artists; and the now page wide, as the HD screen shows it (spotify_panel.HdSpotifyPanel), with what's up next in a
cell of its own. Each draws into `width` x `height`, on a transparent background.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from PIL import Image, ImageFont

from countdown_renderer.tfl.arrival_styles import BOLD, MEDIUM, REGULAR, SANS, SANS_SEMI, _canvas, _shrunk
from countdown_renderer.utils.utils import fitted_font, google_symbols, resized, truncate_to_fit
from countdown_shared.i18n import N_, _

if TYPE_CHECKING:
    from datetime import timedelta

    from countdown_renderer.utils.scaled_draw import ScaledDraw
    from countdown_shared.spotify.models import Artist, Queue, Track

# Material Symbols glyphs
NOTE = chr(0xE405)
MIC = chr(0xE029)
SKIP_NEXT = chr(0xE044)

# The cover at a given size: a square, or 0 wide if the track has none (a local file) or the store hadn't it.
AlbumArt = Callable[[int], Image.Image]


# What the now page calls its two parts: English, marked with N_(). The track with the cover, the one under it, and
# the hero style's short badge for that one.
NOW_PLAYING = N_("Now playing")
UP_NEXT = N_("Up next")
NEXT_BADGE = N_("NEXT")


# The headings of the two top lists, by kind.
TOP = {"tracks": N_("Top tracks"), "artists": N_("Top artists")}


def _playing(queue: Queue) -> Track:
    """Return the track `queue` is playing: a now page is only drawn for one that is."""
    if queue.currently_playing is None:
        msg = "A now page needs a track playing"
        raise ValueError(msg)
    return queue.currently_playing


def _paste_cover(d: ScaledDraw, art: AlbumArt, size: int, at: tuple[int, int]) -> int:
    """Paste the cover, `size` tall in the page's pixels, at `at`; return how wide it is (0 with none)."""
    cover = art(d.px(size))
    if d.scale > 1 and 0 < cover.height < d.px(size):
        # The store keeps covers big enough for the 7.5" screens, not always for a screen with more pixels.
        cover = cover.resize((d.px(size), d.px(size)), Image.Resampling.LANCZOS)
    d.paste(cover, at)
    return round(cover.width / d.scale)


def _artists(track: Track) -> str:
    return ", ".join(artist.name for artist in track.artists)


def _length(duration: timedelta) -> str:
    """7:07, or 1:02:03 for anything an hour or longer."""
    minutes, seconds = divmod(round(duration.total_seconds()), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


# The progress bar along the bottom of the page, under the cover and across the whole width: this tall, with this
# much room between the cover and it (none: it starts right under the cover's bottom edge). The cover is drawn that
# much smaller when there's a bar.
BAR_HEIGHT = 7
BAR_GAP = 0
BAR_ROOM = BAR_HEIGHT + BAR_GAP


def _played(duration: timedelta, elapsed: timedelta) -> str:
    """7:07 of 7:07, as `1:02 / 3:21`: the time played and the length, for the header."""
    return f"{_length(elapsed)} / {_length(duration)}"


def _progress_bar(  # noqa: PLR0913, PLR0917 -- a drawing helper: where to draw, what, and in which colour
    d: ScaledDraw,
    left: float,
    right: float,
    bottom: float,
    duration: timedelta,
    elapsed: timedelta,
    ink: str = "black",
) -> None:
    """Draw how far into a track it is as a bar from `left` to `right`, its bottom row on `bottom`.

    The played part is solid, and the rest is only a line along the bottom, as long as the track: no box round it, so
    it starts right under the cover and nothing in one bit is lost to an outline. Square and unsmoothed so it stays
    crisp.
    """
    top = round(bottom) - BAR_HEIGHT + 1
    fraction = min(max(elapsed / duration, 0), 1) if duration else 0
    left, last, bottom = round(left), round(right) - 1, round(bottom)
    d.line((left, bottom, last, bottom), fill=ink)
    d.rectangle((left, top, round(left + (last - left) * fraction), bottom), fill=ink)


def _track_and_by(  # noqa: PLR0913, PLR0917 -- a drawing helper: where to draw, what, and in which fonts
    d: ScaledDraw,
    y: float,
    left: float,
    right: float,
    name: str,
    by: str,
    name_font: ImageFont.FreeTypeFont,
    by_font: ImageFont.FreeTypeFont,
) -> None:
    """Draw `name` from the left and, when there is one, `by` against the right, smaller.

    The artist gets at most 40% of the row, so a long one can't squeeze the name out.
    """
    if by:
        by = truncate_to_fit(by, by_font, (right - left) * 0.4)
        d.text((right, y + 1), by, "black", by_font, anchor="rm")
        right -= by_font.getlength(by) + 10
    d.text((left, y), truncate_to_fit(name, name_font, right - left), "black", name_font, anchor="lm")


# The wide now page: what's playing has this share of the width and what's up next the rest, past a divider with this
# much room either side of it; up to this many coming tracks are listed, a row each. Laid out for 150 tall.
WIDE_SPLIT = 0.65
WIDE_GAP = 20
WIDE_ROWS = 3


def _wide_cells(width: int, queue: Queue) -> tuple[int, int | None]:
    """Return where the now cell ends and the next cell starts: None, and the whole width, with nothing up next."""
    if not queue.queue:
        return width, None
    split = round(width * WIDE_SPLIT)
    return split, split + 2 * WIDE_GAP


def _next_rows(  # noqa: PLR0913, PLR0917 -- a drawing helper: where to draw, what, and in which fonts
    d: ScaledDraw,
    queue: Queue,
    y: float,
    span: tuple[float, float],
    step: int,
    fonts: tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont],
    bottom: float,
) -> None:
    """List the coming tracks, each with its artist against the right, a row every `step` from `y` down to `bottom`."""
    left, right = span
    name_font, by_font = fonts
    for track in queue.queue[:WIDE_ROWS]:
        if y + step / 2 > bottom:
            break
        _track_and_by(d, y, left, right, track.name, _artists(track), name_font, by_font)
        y += step


def _columns(tracks: list[Track], artists: list[Artist]) -> list[tuple[str, list[tuple[str, str]]]]:
    """Put the two lists side by side, as (name, by) rows; an artist has no "by"."""
    return [
        ("tracks", [(track.name, track.artists[0].name if track.artists else "") for track in tracks]),
        ("artists", [(artist.name, "") for artist in artists]),
    ]


# --- airy: small-caps labels and a hairline, like the weather -------------------------------


def airy_label(d: ScaledDraw, x: float, y: float, icon: str, text: str) -> float:
    """Draw a small icon and a small-caps label after it, centred on `y`; return where the label ends."""
    d.text((x, y), icon, "black", resized(google_symbols(), 15), anchor="lm")
    label = fitted_font(SANS_SEMI, 11)
    d.text((x + 18, y), text, "black", label, anchor="lm")
    return x + 18 + label.getlength(text)


def airy_now(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw what's playing beside its cover, under a small-caps label, with what's up next below a hairline.

    With `elapsed`, how far into the track it is: the time played beside the length, and a progress bar along the
    bottom, under the cover and across the whole width (which makes the cover and the up next row a little smaller).
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    cover_width = _paste_cover(d, art, height if elapsed is None else height - BAR_ROOM, (0, 0))
    x = cover_width + 18 if cover_width else 0
    room = width - x
    label = fitted_font(SANS_SEMI, 11)
    airy_label(d, x, 12, NOTE, _(NOW_PLAYING).upper())
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    d.text((width, 12), aside, "black", label, anchor="rm")
    title = _shrunk(track.name, SANS, 32, room)
    d.text((x, 48), truncate_to_fit(track.name, title, room), "black", title, anchor="ls")
    subtitle = fitted_font(SANS, 17)
    d.text(
        (x, 72),
        truncate_to_fit(f"{_artists(track)} · {track.album.name}", subtitle, room),
        "black",
        subtitle,
        anchor="ls",
    )
    if queue.queue:
        next_y = 104 if elapsed is None else 101
        d.line((x, 86, width, 86), fill="black")
        next_x = airy_label(d, x, next_y, SKIP_NEXT, _(UP_NEXT).upper()) + 10
        up_next, body = queue.queue[0], fitted_font(SANS, 15)
        text = truncate_to_fit(f"{up_next.name} · {_artists(up_next)}", body, width - next_x)
        d.text((next_x, next_y), text, "black", body, anchor="lm")
    if elapsed is not None:
        _progress_bar(d, 0, width, height - 1, track.duration_ms, elapsed)
    return img


def airy_wide(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw the now page wide: what's playing under its label, and past a hairline the coming tracks under theirs.

    The title, the artist and the album on lines of their own beside the cover; with nothing up next the first cell
    has the whole width. With `elapsed`, the time played beside the length, and a progress bar along the bottom.
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    cover_width = _paste_cover(d, art, height if elapsed is None else height - BAR_ROOM, (0, 0))
    x = cover_width + 18 if cover_width else 0
    right, next_x = _wide_cells(width, queue)
    room = right - x
    airy_label(d, x, 12, NOTE, _(NOW_PLAYING).upper())
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    d.text((right, 12), aside, "black", fitted_font(SANS_SEMI, 11), anchor="rm")
    title = _shrunk(track.name, SANS, 40, room)
    d.text((x, 70), truncate_to_fit(track.name, title, room), "black", title, anchor="ls")
    by = fitted_font(SANS, 20)
    d.text((x, 102), truncate_to_fit(_artists(track), by, room), "black", by, anchor="ls")
    album = fitted_font(SANS, 16)
    d.text((x, 128), truncate_to_fit(track.album.name, album, room), "black", album, anchor="ls")
    if next_x is not None:
        divider = right + WIDE_GAP
        d.line((divider, 12, divider, height - 16), fill="black")
        airy_label(d, next_x, 12, SKIP_NEXT, _(UP_NEXT).upper())
        d.line((next_x, 24, width, 24), fill="black")
        fonts = fitted_font(SANS_SEMI, 15), fitted_font(SANS, 13)
        _next_rows(d, queue, 46, (next_x, width), 30, fonts, height - 12)
    if elapsed is not None:
        _progress_bar(d, 0, width, height - 1, track.duration_ms, elapsed)
    return img


def airy_top(period: str, tracks: list[Track], artists: list[Artist], width: int, height: int) -> Image.Image:
    """Draw the two top lists side by side, each under a small-caps label and a hairline."""
    img, d = _canvas(width, height)
    label = fitted_font(SANS_SEMI, 11)
    rank_font, name_font, by_font = fitted_font(SANS_SEMI, 14), fitted_font(SANS, 14), fitted_font(SANS, 12)
    gap = 24
    column = (width - gap) / 2
    for i, (kind, rows) in enumerate(_columns(tracks, artists)):
        left = i * (column + gap)
        right = left + column
        airy_label(d, left, 8, NOTE if kind == "tracks" else MIC, _(TOP[kind]).upper())
        if i == 1:
            aside = _("LAST {period}").format(period=_(period))
            d.text((right, 8), aside.upper(), "black", label, anchor="rm")
        d.line((left, 19, right, 19), fill="black")
        y = 31
        for rank, (name, by) in enumerate(rows, 1):
            if y + 9 > height:
                break
            d.text((left + 8, y), str(rank), "black", rank_font, anchor="mm")
            _track_and_by(d, y, left + 22, right, name, by, name_font, by_font)
            y += 19
    return img


# --- hero: an icon header over a heavy rule, and number one big, like the next bus ----------


def _hero_header(d: ScaledDraw, left: float, right: float, icon: str, title: str, aside: str) -> None:  # noqa: PLR0913, PLR0917 -- a drawing helper: where to draw, what, and with which icon
    d.text((left, 11), icon, "black", resized(google_symbols(), 22), anchor="lm")
    d.text((left + 26, 11), title, "black", fitted_font(SANS_SEMI, 17), anchor="lm")
    d.text((right, 11), aside, "black", fitted_font(MEDIUM, 13), anchor="rm")
    d.line((left, 26, right, 26), fill="black", width=2)


def hero_now(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw what's playing beside its cover, the title big, with what's up next in a NEXT badge's row.

    With `elapsed`, how far into the track it is: the time played beside the length, and a progress bar along the
    bottom, under the cover and across the whole width (which makes the cover and the NEXT row a little smaller).
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    cover_width = _paste_cover(d, art, height if elapsed is None else height - BAR_ROOM, (0, 0))
    x = cover_width + 14 if cover_width else 0
    room = width - x
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    _hero_header(d, x, width, NOTE, _(NOW_PLAYING), aside)
    title = _shrunk(track.name, BOLD, 26, room)
    d.text((x, 47), truncate_to_fit(track.name, title, room), "black", title, anchor="lm")
    subtitle = fitted_font(REGULAR, 14)
    d.text(
        (x, 70),
        truncate_to_fit(f"{_artists(track)} — {track.album.name}", subtitle, room),
        "black",
        subtitle,
        anchor="lm",
    )
    if queue.queue:
        y = 92 if elapsed is None else 88
        badge, badge_font = _(NEXT_BADGE), fitted_font(BOLD, 12)
        # At least 46 wide (NEXT's); a longer word widens it.
        badge_width = max(46, round(badge_font.getlength(badge)) + 12)
        d.rounded_rectangle((x, y, x + badge_width, y + 20), 4, outline="black", width=2)
        d.text((x + badge_width / 2, y + 10), badge, "black", badge_font, anchor="mm")
        up_next = queue.queue[0]
        _track_and_by(
            d,
            y + 10,
            x + badge_width + 8,
            width,
            up_next.name,
            _artists(up_next),
            fitted_font(MEDIUM, 14),
            fitted_font(BOLD, 14),
        )
    if elapsed is not None:
        _progress_bar(d, 0, width, height - 1, track.duration_ms, elapsed)
    return img


def hero_wide(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw the now page wide: what's playing under its header, and past a rule the coming tracks under theirs.

    The title big, with the artist and the album on lines of their own beside the cover; with nothing up next the
    first cell has the whole width. With `elapsed`, the time played beside the length, and a progress bar along the
    bottom.
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    cover_width = _paste_cover(d, art, height if elapsed is None else height - BAR_ROOM, (0, 0))
    x = cover_width + 14 if cover_width else 0
    right, next_x = _wide_cells(width, queue)
    room = right - x
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    _hero_header(d, x, right, NOTE, _(NOW_PLAYING), aside)
    title = _shrunk(track.name, BOLD, 33, room)
    d.text((x, 61), truncate_to_fit(track.name, title, room), "black", title, anchor="lm")
    by = fitted_font(MEDIUM, 18)
    d.text((x, 96), truncate_to_fit(_artists(track), by, room), "black", by, anchor="lm")
    album = fitted_font(REGULAR, 15)
    d.text((x, 120), truncate_to_fit(track.album.name, album, room), "black", album, anchor="lm")
    if next_x is not None:
        divider = right + WIDE_GAP
        d.line((divider, 12, divider, height - 16), fill="black")
        _hero_header(d, next_x, width, SKIP_NEXT, _(UP_NEXT), "")
        fonts = fitted_font(BOLD, 15), fitted_font(REGULAR, 13)
        _next_rows(d, queue, 50, (next_x, width), 30, fonts, height - 12)
    if elapsed is not None:
        _progress_bar(d, 0, width, height - 1, track.duration_ms, elapsed)
    return img


def hero_top(period: str, tracks: list[Track], artists: list[Artist], width: int, height: int) -> Image.Image:
    """Draw the two top lists side by side, number one big in a black badge and two to five under it."""
    img, d = _canvas(width, height)
    gap = 24
    column = (width - gap) / 2
    rank_font, name_font = fitted_font(BOLD, 12), fitted_font(MEDIUM, 13)
    for i, (kind, rows) in enumerate(_columns(tracks, artists)):
        left = round(i * (column + gap))
        right = round(left + column)
        _hero_header(
            d,
            left,
            right,
            NOTE if kind == "tracks" else MIC,
            _(TOP[kind]),
            _(period) if i == 1 else "",
        )
        if not rows:
            continue
        # Number one big, in a black badge like the next departure's route.
        name, by = rows[0]
        y = 34
        d.rounded_rectangle((left, y, left + 40, y + 40), 6, fill="black")
        d.text((left + 20, y + 20), "1", "white", fitted_font(BOLD, 24), anchor="mm")
        room = right - left - 48
        font = _shrunk(name, BOLD, 18, room)
        d.text((left + 48, y + 12 if by else y + 20), truncate_to_fit(name, font, room), "black", font, anchor="lm")
        if by:
            by_font = fitted_font(REGULAR, 12)
            d.text((left + 48, y + 31), truncate_to_fit(by, by_font, room), "black", by_font, anchor="lm")
        # Two to five under it, two to a line, each with its rank in an outlined badge.
        for n, (name, _by) in enumerate(rows[1:5]):
            cell_x = left + (n % 2) * (column / 2 + 2)
            cell_y = 84 + (n // 2) * 19
            if cell_y + 16 > height:
                break
            d.rounded_rectangle((cell_x, cell_y, cell_x + 18, cell_y + 16), 3, outline="black", width=2)
            d.text((cell_x + 9, cell_y + 8), str(n + 2), "black", rank_font, anchor="mm")
            d.text(
                (cell_x + 24, cell_y + 8),
                truncate_to_fit(name, name_font, column / 2 - 30),
                "black",
                name_font,
                anchor="lm",
            )
    return img


# --- card: a rounded card with a black title bar, like the card arrivals ---------------------

CARD_BAR = 28
# What the progress bar takes of the card's height beyond the cover's usual: the cover is this much smaller, so the bar
# (7 tall, its bottom row 7 above the card's) starts right under it.
CARD_BAR_ROOM = 6


def _card(d: ScaledDraw, left: int, right: int, height: int, icon: str, title: str, aside: str) -> None:  # noqa: PLR0913, PLR0917 -- a drawing helper: where to draw, what, and with which icon
    d.rounded_rectangle((left, 0, right - 1, height - 1), 10, fill="white", outline="black", width=2)
    d.rounded_rectangle((left, 0, right - 1, CARD_BAR), 10, fill="black")
    d.rectangle((left, CARD_BAR - 10, right - 1, CARD_BAR), fill="black")  # square off the bar's bottom corners
    d.text((left + 10, 14), icon, "white", resized(google_symbols(), 18), anchor="lm")
    d.text((left + 32, 14), title, "white", fitted_font(SANS_SEMI, 15), anchor="lm")
    d.text((right - 11, 14), aside, "white", fitted_font(SANS_SEMI, 13), anchor="rm")


def card_now(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw what's playing in a card, its cover inside, with what's up next under a dotted line.

    With `elapsed`, how far into the track it is: the time played beside the length, in the title bar, and a progress
    bar along the bottom inside the card, from the cover's left edge to the card's right (which makes the cover and
    the up next row a little smaller).
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    _card(d, 0, width, height, NOTE, _(NOW_PLAYING), aside)
    cover_width = _paste_cover(
        d, art, height - CARD_BAR - 14 - (0 if elapsed is None else CARD_BAR_ROOM), (8, CARD_BAR + 7)
    )
    x = 8 + cover_width + 12 if cover_width else 10
    room = width - x - 10
    title = _shrunk(track.name, BOLD, 20, room)
    d.text((x, 47), truncate_to_fit(track.name, title, room), "black", title, anchor="lm")
    subtitle = fitted_font(SANS, 15)
    d.text(
        (x, 69),
        truncate_to_fit(f"{_artists(track)} · {track.album.name}", subtitle, room),
        "black",
        subtitle,
        anchor="lm",
    )
    if queue.queue:
        next_y = 100 if elapsed is None else 97
        for dot in range(x, width - 10, 4):
            d.point((dot, 84), fill="black")
        d.text((x, next_y), SKIP_NEXT, "black", resized(google_symbols(), 18), anchor="lm")
        up_next, body = queue.queue[0], fitted_font(SANS, 14)
        text = truncate_to_fit(f"{up_next.name} · {_artists(up_next)}", body, room - 22)
        d.text((x + 22, next_y), text, "black", body, anchor="lm")
    if elapsed is not None:
        _progress_bar(d, 8, width - 8, height - 7, track.duration_ms, elapsed)
    return img


def card_wide(
    queue: Queue,
    art: AlbumArt,
    width: int,
    height: int,
    elapsed: timedelta | None = None,
) -> Image.Image:
    """Draw the now page wide: what's playing in a card, its cover inside, and the coming tracks in a card beside it.

    The title, the artist and the album on lines of their own; with nothing up next the first card has the whole
    width. With `elapsed`, the time played beside the length in the title bar, and a progress bar along the bottom
    inside the card.
    """
    img, d = _canvas(width, height)
    track = _playing(queue)
    aside = _length(track.duration_ms) if elapsed is None else _played(track.duration_ms, elapsed)
    right, next_x = _wide_cells(width, queue)
    # The cards are 10 apart, where the other styles' divider is.
    right = width if next_x is None else right + WIDE_GAP - 5
    _card(d, 0, right, height, NOTE, _(NOW_PLAYING), aside)
    cover_width = _paste_cover(
        d, art, height - CARD_BAR - 14 - (0 if elapsed is None else CARD_BAR_ROOM), (8, CARD_BAR + 7)
    )
    x = 8 + cover_width + 12 if cover_width else 10
    room = right - x - 10
    title = _shrunk(track.name, BOLD, 28, room)
    d.text((x, 62), truncate_to_fit(track.name, title, room), "black", title, anchor="lm")
    by = fitted_font(SANS, 18)
    d.text((x, 94), truncate_to_fit(_artists(track), by, room), "black", by, anchor="lm")
    album = fitted_font(SANS, 15)
    d.text((x, 118), truncate_to_fit(track.album.name, album, room), "black", album, anchor="lm")
    if next_x is not None:
        left = right + 10
        _card(d, left, width, height, SKIP_NEXT, _(UP_NEXT), "")
        fonts = fitted_font(SANS_SEMI, 15), fitted_font(SANS, 13)
        _next_rows(d, queue, CARD_BAR + 22, (left + 10, width - 11), 30, fonts, height - 14)
    if elapsed is not None:
        _progress_bar(d, 8, right - 8, height - 7, track.duration_ms, elapsed)
    return img


def card_top(period: str, tracks: list[Track], artists: list[Artist], width: int, height: int) -> Image.Image:
    """Draw the two top lists side by side, a card each."""
    img, d = _canvas(width, height)
    gap = 10
    column = (width - gap) / 2
    rank_font, name_font, by_font = fitted_font(BOLD, 14), fitted_font(SANS, 14), fitted_font(SANS, 12)
    for i, (kind, rows) in enumerate(_columns(tracks, artists)):
        left = round(i * (column + gap))
        right = round(left + column)
        _card(d, left, right, height, NOTE if kind == "tracks" else MIC, _(TOP[kind]), _(period))
        y = CARD_BAR + 13
        for rank, (name, by) in enumerate(rows, 1):
            if y + 7 > height - 2:
                break
            d.text((left + 18, y), str(rank), "black", rank_font, anchor="rm")
            _track_and_by(d, y, left + 26, right - 11, name, by, name_font, by_font)
            y += 17
    return img


class NowPage(Protocol):
    """Draws what's playing; its last argument is how far into the track the player is, None for no progress bar."""

    def __call__(
        self,
        queue: Queue,
        art: AlbumArt,
        width: int,
        height: int,
        elapsed: timedelta | None = ...,
        /,
    ) -> Image.Image:
        """Draw the page."""
        ...


class TopPage(Protocol):
    """Draws the top tracks and artists over `period`."""

    def __call__(
        self,
        period: str,
        tracks: list[Track],
        artists: list[Artist],
        width: int,
        height: int,
        /,
    ) -> Image.Image:
        """Draw the page."""
        ...


@dataclass(frozen=True)
class Style:
    """A Spotify style's pages: `now` what's playing, `top` the top tracks and artists, `wide` the now page wide."""

    now: NowPage
    top: TopPage
    wide: NowPage


STYLES: dict[str, Style] = {
    "airy": Style(airy_now, airy_top, airy_wide),
    "hero": Style(hero_now, hero_top, hero_wide),
    "card": Style(card_now, card_top, card_wide),
}
