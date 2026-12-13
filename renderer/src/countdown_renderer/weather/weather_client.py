"""The weather panel's client: the forecast for the configured location, from the store."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, override

from countdown_renderer import rotation
from countdown_renderer.abstract_client import AbstractClient
from countdown_renderer.weather.weather_forecast import weather_pages
from countdown_renderer.weather.weather_panel import WeatherPanel
from countdown_shared.i18n import N_
from countdown_shared.store import keys, reader
from countdown_shared.store.models import StoredForecast

if TYPE_CHECKING:
    from countdown_api.models import EpaperConfig
    from countdown_renderer.panel import Panel
    from countdown_shared.weather.models import ForecastResponse

logger = logging.getLogger(__name__)


WeatherDesign = Literal["columns", "timeline", "overview", "poster"]


@dataclass(frozen=True)
class WeatherSettings:
    """What the weather panel is configured with: the config's `weather` section, and its style's weather design.

    The design is the HD screen's weather panel's (the style's `weather`); other screens ignore it. Compared by
    value, so a change makes AbstractClient.needs_refresh rebuild it.
    """

    location: str
    key: str | None = None
    design: WeatherDesign = "columns"

    @classmethod
    def from_config(cls, config: EpaperConfig) -> WeatherSettings:
        """Read the settings from the broker's config."""
        return cls(location=config.weather.location, key=config.weather.key, design=config.style.weather)


class NoStoredForecastError(reader.NoStoredDataError):
    """The store has no forecast for the location: the weather provider is down, or hasn't fetched it yet."""


class WeatherClient(AbstractClient[WeatherSettings]):
    """A forecast carousel, read from the store under the location key the broker subscribes to.

    That's `v1:weather:<key>`, the config's `key` (the picked place's name, country and Open-Meteo id, e.g.
    "london-gb-2643743"), written by the weather provider from Open-Meteo (countdown_shared.weather.open_meteo). With
    no place picked the config has no key, so there's nothing to read, and the panel says it needs configuring. The
    forecast is read on every poll and nothing of it is kept: once its key has expired, the panel says it's not
    available.
    """

    panel_title = N_("Weather")

    def __init__(self, device_id: str, config: WeatherSettings) -> None:
        """`config` is the broker's weather section: the place to forecast for. Raises without a store."""
        super().__init__(device_id, config)
        self.store = reader.require_store()
        self.key = config.key or ""
        self.design = config.design

    @override
    def _initialise(self) -> None:
        pass

    @override
    def needs_refresh(self, new_config: WeatherSettings) -> bool:
        # The key changes with the place. The design is the HD screen's weather panel's.
        return (self.key, self.design) != (new_config.key or "", new_config.design)

    @override
    def _update(self) -> Panel:
        """Return this minute's page (core.rotation) of the forecast the store has now; a MessagePanel without a place.

        A forecast missing from the store raises NoStoredForecastError, so the panel says it's not available; Redis
        failing raises too, and the render fails, keeping the screen's frame.
        """
        if not self.key:
            return self.message_panel(N_("Needs configuring"))
        pages = weather_pages(self._stored_forecast())
        return WeatherPanel(pages[rotation.page(len(pages))], self.design, pages)

    def _stored_forecast(self) -> ForecastResponse:
        """Read the place's forecast from the store; raises NoStoredForecastError if there's none."""
        stored = reader.read(self.store, keys.weather(self.key), StoredForecast)
        if stored is None:
            # Not naming the key: this is logged (AbstractClient.poll), and the key says where the screen is (a town).
            msg = "No forecast in the store for the screen's place"
            raise NoStoredForecastError(msg)
        return stored.forecast
