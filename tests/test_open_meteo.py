"""Open-Meteo's forecast call, which the weather provider makes (test_weather_provider has the rest)."""

from urllib.parse import parse_qs, urlparse

import requests
import responses
from weather_factory import forecast_json

from countdown_shared.weather.open_meteo import FORECAST_URL, fetch_forecast


@responses.activate
def test_the_forecast_asks_for_eight_days_of_what_the_pages_draw():
    responses.add(responses.GET, FORECAST_URL, json=forecast_json())

    assert fetch_forecast(requests.Session(), 51.5, -0.12).current.temperature == 14.2

    url = responses.calls[0].request.url
    assert url is not None
    assert "latitude=51.5" in url
    assert "longitude=-0.12" in url
    query = parse_qs(urlparse(url).query)
    assert query["forecast_days"] == ["8"]
    assert {"temperature_2m", "apparent_temperature", "precipitation_probability"} <= set(query["hourly"][0].split(","))
    assert "wind_speed_10m_max" in query["daily"][0].split(",")
