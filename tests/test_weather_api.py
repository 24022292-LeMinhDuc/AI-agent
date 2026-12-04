"""Kiểm tra giao thức và chuẩn hóa dữ liệu Open-Meteo bằng phản hồi giả lập."""

from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from json import dumps
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest

import weather_api
from weather_api import (
    WEATHER_STATION_PRESETS,
    WeatherAPIError,
    fetch_historical_daily_weather,
    fetch_historical_weather,
    fetch_hourly_weather,
)


def _payload() -> dict:
    # Điểm tại múi giờ đổi giờ mùa hè với hai giờ địa phương cùng là 01:00.
    before = int(datetime(2026, 11, 1, 5, tzinfo=UTC).timestamp())
    after = before + 3600
    return {
        "timezone": "America/New_York",
        "current": {"time": before + 2700, "temperature_2m": 18.1, "relative_humidity_2m": 80},
        "hourly": {
            "time": [before, after],
            "temperature_2m": [18.3, None],
            "relative_humidity_2m": [75, 85],
        },
    }


def test_hourly_request_and_timezone_aware_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        assert url.scheme == "https"
        assert url.netloc == "api.open-meteo.com"
        assert url.path == "/v1/forecast"
        query = parse_qs(url.query)
        assert query == {
            "latitude": ["40.7"],
            "longitude": ["-74.0"],
            "current": ["temperature_2m,relative_humidity_2m"],
            "hourly": ["temperature_2m,relative_humidity_2m"],
            "past_hours": ["24"],
            "forecast_hours": ["24"],
            "timezone": ["auto"],
            "timeformat": ["unixtime"],
            "temperature_unit": ["celsius"],
        }
        assert timeout == 8.0
        return BytesIO(dumps(_payload()).encode())

    monkeypatch.setattr(weather_api, "urlopen", fake_urlopen)
    result = fetch_hourly_weather(40.7, -74.0)

    assert result.timezone == "America/New_York"
    assert result.fetched_at.utcoffset() == timedelta(0)
    assert result.current.temperature_c == 18.1
    assert result.current.humidity_pct == 80
    assert result.current.timestamp.minute == 45
    first, second = result.hourly
    assert first.timestamp.hour == second.timestamp.hour == 1
    assert first.timestamp.utcoffset() == timedelta(hours=-4)
    assert second.timestamp.utcoffset() == timedelta(hours=-5)
    assert second.timestamp.timestamp() - first.timestamp.timestamp() == 3600
    assert not first.is_forecast
    assert second.is_forecast
    assert second.temperature_c is None


@pytest.mark.parametrize(("latitude", "longitude"), [
    (90.1, 106.7), (10.8, -180.1), (float("nan"), 106.7), (10.8, float("inf")), (True, 106.7),
    ("10.8", 106.7),
])
def test_invalid_coordinates_fail_before_request(monkeypatch: pytest.MonkeyPatch, latitude, longitude) -> None:
    def unexpected_request(*args, **kwargs):
        pytest.fail("Tọa độ sai không được gửi tới nhà cung cấp.")

    monkeypatch.setattr(weather_api, "urlopen", unexpected_request)
    with pytest.raises(ValueError, match="độ phải nằm trong khoảng"):
        fetch_hourly_weather(latitude, longitude)


@pytest.mark.parametrize("malformed", ["json", "arrays", "timezone", "unsorted", "overflow"])
def test_invalid_provider_payload_surfaces_a_friendly_error(monkeypatch: pytest.MonkeyPatch, malformed: str) -> None:
    payload = _payload()
    if malformed == "arrays":
        payload["hourly"]["temperature_2m"].pop()
    elif malformed == "timezone":
        payload["timezone"] = "Invalid/WeatherTime"
    elif malformed == "unsorted":
        payload["hourly"]["time"].reverse()
    elif malformed == "overflow":
        payload["current"]["time"] = 10 ** 100
    body = b"<!DOCTYPE html>" if malformed == "json" else dumps(payload).encode()
    monkeypatch.setattr(weather_api, "urlopen", lambda *args, **kwargs: BytesIO(body))

    with pytest.raises(WeatherAPIError, match="dữ liệu thời tiết không hợp lệ"):
        fetch_hourly_weather(10.8, 106.7)


@pytest.mark.parametrize(("error", "message"), [
    (TimeoutError(), "Không kết nối được"),
    (URLError("DNS"), "Không kết nối được"),
    (HTTPError("https://api.open-meteo.com", 429, "Busy", None, None), "đang giới hạn"),
])
def test_provider_errors_are_reported_without_transport_details(
    monkeypatch: pytest.MonkeyPatch, error: Exception, message: str,
) -> None:
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(weather_api, "urlopen", fail)

    with pytest.raises(WeatherAPIError, match=message):
        fetch_hourly_weather(10.8, 106.7)


def test_historical_daily_weather_stitches_archive_and_recent_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lấy dữ liệu lịch sử từ Archive và tự nối các ngày sát hiện tại từ Forecast."""
    requests: list[tuple[str, str, dict[str, list[str]]]] = []

    def fake_urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        requests.append((url.netloc, url.path, query))
        if url.netloc == "archive-api.open-meteo.com":
            payload = {
                "timezone": "Asia/Ho_Chi_Minh",
                "daily": {
                    "time": ["2026-11-20", "2026-11-21", "2026-11-26"],
                    "temperature_2m_mean": [27.0, None, None],
                    "temperature_2m_min": [24.0, 24.0, None],
                    "temperature_2m_max": [30.0, 32.0, None],
                    "relative_humidity_2m_mean": [75.0, 78.0, None],
                },
            }
        else:
            payload = {
                "timezone": "Asia/Ho_Chi_Minh",
                "daily": {
                    "time": ["2026-11-26", "2026-11-30", "2026-12-01"],
                    "temperature_2m_mean": [28.5, 29.0, 29.5],
                    "temperature_2m_min": [25.0, 25.0, 26.0],
                    "temperature_2m_max": [32.0, 33.0, 33.0],
                    "relative_humidity_2m_mean": [74.0, 70.0, 72.0],
                },
            }
        return BytesIO(dumps(payload).encode())

    monkeypatch.setattr(weather_api, "urlopen", fake_urlopen)
    snapshot = fetch_historical_daily_weather(
        10.7769,
        106.7009,
        "2026-11-20",
        "2026-12-01",
        today=date(2026, 12, 1),
    )

    assert len(requests) == 2
    assert requests[0][0] == "archive-api.open-meteo.com"
    assert requests[1][0] == "api.open-meteo.com"
    assert snapshot.timezone == "Asia/Ho_Chi_Minh"
    by_day = {item.day.isoformat(): item for item in snapshot.daily}
    assert by_day["2026-11-20"].temp_mean_c == pytest.approx(27.0)
    # Tự tính mean = (min + max) / 2 khi API thiếu mean.
    assert by_day["2026-11-21"].temp_mean_c == pytest.approx(28.0)
    # Forecast lấp phần bị trễ ở ranh giới archive.
    assert by_day["2026-11-26"].temp_mean_c == pytest.approx(28.5)
    assert by_day["2026-11-26"].source == "open-meteo-forecast"
    assert by_day["2026-12-01"].temp_mean_c == pytest.approx(29.5)


def test_historical_weather_validation_and_station_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_request(*args, **kwargs):
        pytest.fail("Không được gọi API khi ngày không hợp lệ.")

    monkeypatch.setattr(weather_api, "urlopen", unexpected_request)
    with pytest.raises(ValueError, match="trước hoặc bằng"):
        fetch_historical_daily_weather(10.8, 106.7, "2026-05-10", "2026-05-01", today=date(2026, 12, 1))
    with pytest.raises(ValueError, match="tương lai"):
        fetch_historical_daily_weather(10.8, 106.7, "2026-12-05", "2026-12-06", today=date(2026, 12, 1))

    assert "TP. Hồ Chí Minh" in WEATHER_STATION_PRESETS
    for lat, lon in WEATHER_STATION_PRESETS.values():
        assert -90 <= lat <= 90
        assert -180 <= lon <= 180


def test_archive_historical_weather_chunks_long_daily_ranges_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weather_api._fetch_historical_weather_cached.cache_clear()
    requests: list[dict[str, list[str]]] = []

    def fake_urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        assert url.scheme == "https"
        assert url.netloc == "archive-api.open-meteo.com"
        assert url.path == "/v1/archive"
        assert timeout == 8.0
        requests.append(query)
        days = pd.date_range(query["start_date"][0], query["end_date"][0]).strftime("%Y-%m-%d").tolist()
        payload = {
            "timezone": "Asia/Ho_Chi_Minh",
            "daily": {
                "time": days,
                "temperature_2m_mean": [27.0] * len(days),
                "temperature_2m_min": [24.0] * len(days),
                "temperature_2m_max": [30.0] * len(days),
                "relative_humidity_2m_mean": [72.0] * len(days),
            },
        }
        return BytesIO(dumps(payload).encode())

    monkeypatch.setattr(weather_api, "urlopen", fake_urlopen)
    first = fetch_historical_weather(10.7769, 106.7009, "2024-01-01", "2025-02-04")
    second = fetch_historical_weather(10.7769, 106.7009, "2024-01-01", "2025-02-04")

    assert len(requests) == 2
    assert requests[0]["daily"] == [
        "temperature_2m_mean,temperature_2m_min,temperature_2m_max,relative_humidity_2m_mean"
    ]
    assert requests[0]["start_date"] == ["2024-01-01"]
    assert requests[0]["end_date"] == ["2024-12-31"]
    assert requests[1]["start_date"] == ["2025-01-01"]
    assert requests[1]["end_date"] == ["2025-02-04"]
    assert len(first.daily) == 401
    assert first.daily[0].source == "open-meteo-archive"
    assert first.daily[-1].humidity_pct == 72.0
    assert second is first
    weather_api._fetch_historical_weather_cached.cache_clear()


def test_archive_historical_hourly_weather_preserves_dst_repeated_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weather_api._fetch_historical_weather_cached.cache_clear()
    epochs = [
        int(datetime(2026, 11, 1, hour, tzinfo=UTC).timestamp())
        for hour in (5, 6, 7)
    ]

    def fake_urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        assert url.netloc == "archive-api.open-meteo.com"
        assert query["hourly"] == ["temperature_2m,relative_humidity_2m"]
        assert query["timeformat"] == ["unixtime"]
        return BytesIO(dumps({
            "timezone": "America/New_York",
            "hourly": {
                "time": epochs,
                "temperature_2m": [18.0, 17.5, 17.0],
                "relative_humidity_2m": [70, 72, 74],
            },
        }).encode())

    monkeypatch.setattr(weather_api, "urlopen", fake_urlopen)
    snapshot = fetch_historical_weather(
        40.7, -74.0, "2026-11-01", "2026-11-01", granularity="hourly"
    )

    assert snapshot.granularity == "hourly"
    assert not snapshot.daily
    assert len(snapshot.hourly) == 3
    first, repeated, after = snapshot.hourly
    assert first.timestamp.hour == repeated.timestamp.hour == 1
    assert first.timestamp.utcoffset() == timedelta(hours=-4)
    assert repeated.timestamp.utcoffset() == timedelta(hours=-5)
    assert after.timestamp.hour == 2
    assert after.timestamp.timestamp() - repeated.timestamp.timestamp() == 3600
    assert repeated.humidity_pct == 72
    weather_api._fetch_historical_weather_cached.cache_clear()
