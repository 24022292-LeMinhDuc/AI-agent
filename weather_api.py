"""Đọc thời tiết theo giờ và lịch sử ngày từ Open-Meteo tại điểm tra cứu."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from json import loads
from math import isfinite
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_VARIABLES = "temperature_2m,relative_humidity_2m"
_DAILY_VARIABLES = "temperature_2m_mean,temperature_2m_min,temperature_2m_max,relative_humidity_2m_mean"
_MAX_RESPONSE_BYTES = 512 * 1024
_MAX_HISTORICAL_DAYS = 3660
_HISTORICAL_CHUNK_DAYS = 366
_ARCHIVE_LAG_DAYS = 5

WEATHER_STATION_PRESETS: dict[str, tuple[float, float]] = {
    "TP. Hồ Chí Minh": (10.7769, 106.7009),
    "Hà Nội": (21.0278, 105.8342),
    "Đà Nẵng": (16.0544, 108.2022),
    "Hải Phòng": (20.8449, 106.6881),
    "Bình Dương": (10.9804, 106.6519),
    "Đồng Nai": (10.9465, 106.8235),
    "Cần Thơ": (10.0452, 105.7469),
}


class WeatherAPIError(RuntimeError):
    """Lỗi có thể hiển thị khi nguồn thời tiết không khả dụng."""


@dataclass(frozen=True, slots=True)
class WeatherReading:
    timestamp: datetime
    temperature_c: float | None
    humidity_pct: float | None
    is_forecast: bool = False


@dataclass(frozen=True, slots=True)
class WeatherSnapshot:
    timezone: str
    fetched_at: datetime
    current: WeatherReading
    hourly: tuple[WeatherReading, ...]


@dataclass(frozen=True, slots=True)
class DailyWeatherReading:
    day: date
    temp_mean_c: float | None
    temp_min_c: float | None
    temp_max_c: float | None
    humidity_pct: float | None
    source: str = "open-meteo-archive"


@dataclass(frozen=True, slots=True)
class HistoricalWeatherSnapshot:
    timezone: str
    latitude: float
    longitude: float
    fetched_at: datetime
    daily: tuple[DailyWeatherReading, ...]
    hourly: tuple[WeatherReading, ...] = ()
    granularity: str = "daily"


def _validate_coordinate(value: float, limit: int, name: str) -> None:
    """Kiểm tra giá trị số hữu hạn trong phạm vi tọa độ."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not -limit <= value <= limit
        or not isfinite(value)
    ):
        raise ValueError(f"{name} phải nằm trong khoảng từ {-limit}° đến {limit}°.")


def _timestamp(value: object, zone: ZoneInfo) -> datetime:
    """Quy đổi mốc Unix sang giờ địa phương, kể cả khi đổi giờ mùa hè."""
    if type(value) is not int:
        raise ValueError("Mốc Unix phải là số nguyên.")
    return datetime.fromtimestamp(value, tz=UTC).astimezone(zone)


def _reading_value(value: object) -> float | None:
    """Giữ số đọc hữu hạn hoặc giá trị thiếu do API cung cấp."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError("Giá trị thời tiết phải là số hữu hạn.")
    return float(value)


def _parse_snapshot(body: bytes) -> WeatherSnapshot:
    """Đọc một phản hồi có đúng mốc giờ, kiểu số và múi giờ."""
    try:
        payload = loads(body)
        if not isinstance(payload, dict) or payload.get("error"):
            raise ValueError("Phản hồi phải chứa dữ liệu cho một điểm.")

        zone = ZoneInfo(payload["timezone"])
        current_data = payload["current"]
        current_epoch = current_data["time"]
        current = WeatherReading(
            timestamp=_timestamp(current_epoch, zone),
            temperature_c=_reading_value(current_data["temperature_2m"]),
            humidity_pct=_reading_value(current_data["relative_humidity_2m"]),
        )

        hourly_data = payload["hourly"]
        epochs = hourly_data["time"]
        temperatures = hourly_data["temperature_2m"]
        humidities = hourly_data["relative_humidity_2m"]
        if not all(isinstance(series, list) for series in (epochs, temperatures, humidities)) or not epochs:
            raise ValueError("Cần có ít nhất một mốc giờ.")
        readings = tuple(
            WeatherReading(
                timestamp=_timestamp(epoch, zone),
                temperature_c=_reading_value(temperature),
                humidity_pct=_reading_value(humidity),
                is_forecast=epoch > current_epoch,
            )
            for epoch, temperature, humidity in zip(
                epochs,
                temperatures,
                humidities,
                strict=True,
            )
        )
        if any(after <= before for before, after in itertools.pairwise(epochs)):
            raise ValueError("Mốc giờ phải tăng dần theo thời gian.")
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise WeatherAPIError("Open-Meteo trả dữ liệu thời tiết không hợp lệ.") from exc

    if current.temperature_c is None and all(reading.temperature_c is None for reading in readings):
        raise WeatherAPIError("Open-Meteo chưa có dữ liệu nhiệt độ cho vị trí này.")
    return WeatherSnapshot(zone.key, datetime.now(UTC), current, readings)


def _fetch_payload(url: str, query_params: dict[str, object], *, timeout: float) -> bytes:
    """Gửi yêu cầu HTTP GET tới Open-Meteo và kiểm tra dung lượng phản hồi."""
    request = Request(f"{url}?{urlencode(query_params)}", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise WeatherAPIError("Phản hồi của Open-Meteo vượt dung lượng dự kiến.")
    except HTTPError as exc:
        if exc.code == 429:
            raise WeatherAPIError("Open-Meteo đang giới hạn lượt truy cập. Hãy thử lại sau.") from exc
        raise WeatherAPIError("Open-Meteo tạm thời không trả được dữ liệu thời tiết.") from exc
    except (URLError, OSError, HTTPException) as exc:
        raise WeatherAPIError("Không kết nối được với Open-Meteo. Hãy kiểm tra mạng.") from exc
    return body


def fetch_hourly_weather(
    latitude: float, longitude: float, *, timeout: float = 8.0
) -> WeatherSnapshot:
    """Lấy nhiệt độ và độ ẩm hiện tại cùng chuỗi giờ gần nhất và dự báo."""
    _validate_coordinate(latitude, 90, "Vĩ độ")
    _validate_coordinate(longitude, 180, "Kinh độ")

    body = _fetch_payload(
        _FORECAST_URL,
        {
            "latitude": latitude,
            "longitude": longitude,
            "current": _VARIABLES,
            "hourly": _VARIABLES,
            "past_hours": 24,
            "forecast_hours": 24,
            "timeformat": "unixtime",
            "timezone": "auto",
            "temperature_unit": "celsius",
        },
        timeout=timeout,
    )
    return _parse_snapshot(body)


def _coerce_date(value: date | str, name: str) -> date:
    """Chuyển chuỗi ISO hoặc date thành datetime.date hợp lệ."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"{name} phải có dạng YYYY-MM-DD hợp lệ.") from exc
        if parsed.isoformat() != value.strip():
            raise ValueError(f"{name} phải có dạng YYYY-MM-DD.")
        return parsed
    raise ValueError(f"{name} phải là ngày hợp lệ.")


def _parse_daily_payload(body: bytes, *, source: str) -> tuple[str, tuple[DailyWeatherReading, ...]]:
    """Đọc phản hồi thời tiết lịch sử theo ngày từ Open-Meteo."""
    try:
        payload = loads(body)
        if not isinstance(payload, dict) or payload.get("error"):
            raise ValueError("Phản hồi phải chứa dữ liệu cho một điểm.")
        zone = ZoneInfo(payload["timezone"])
        daily = payload["daily"]
        days = daily["time"]
        means = daily["temperature_2m_mean"]
        mins = daily["temperature_2m_min"]
        maxs = daily["temperature_2m_max"]
        humidities = daily["relative_humidity_2m_mean"]
        if not all(isinstance(series, list) for series in (days, means, mins, maxs, humidities)) or not days:
            raise ValueError("Cần có ít nhất một ngày thời tiết.")

        readings: list[DailyWeatherReading] = []
        previous_day: date | None = None
        for raw_day, t_mean, t_min, t_max, humidity in zip(
            days, means, mins, maxs, humidities, strict=True
        ):
            parsed_day = _coerce_date(raw_day, "Ngày")
            if previous_day is not None and parsed_day <= previous_day:
                raise ValueError("Chuỗi ngày thời tiết phải tăng dần.")
            previous_day = parsed_day
            mean_val = _reading_value(t_mean)
            min_val = _reading_value(t_min)
            max_val = _reading_value(t_max)
            if mean_val is None and min_val is not None and max_val is not None:
                mean_val = (min_val + max_val) / 2.0
            readings.append(
                DailyWeatherReading(
                    day=parsed_day,
                    temp_mean_c=mean_val,
                    temp_min_c=min_val,
                    temp_max_c=max_val,
                    humidity_pct=_reading_value(humidity),
                    source=source,
                )
            )
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise WeatherAPIError("Open-Meteo trả dữ liệu thời tiết lịch sử không hợp lệ.") from exc
    return zone.key, tuple(readings)


def _parse_hourly_archive_payload(body: bytes) -> tuple[str, tuple[WeatherReading, ...]]:
    """Đọc chuỗi nhiệt độ và độ ẩm theo giờ từ Archive với múi giờ tại điểm đo."""
    try:
        payload = loads(body)
        if not isinstance(payload, dict) or payload.get("error"):
            raise ValueError("Phản hồi phải chứa dữ liệu cho một điểm.")
        zone = ZoneInfo(payload["timezone"])
        hourly = payload["hourly"]
        stamps = hourly["time"]
        temperatures = hourly["temperature_2m"]
        humidities = hourly["relative_humidity_2m"]
        if not all(isinstance(series, list) for series in (stamps, temperatures, humidities)) or not stamps:
            raise ValueError("Cần có ít nhất một mốc thời tiết theo giờ.")

        readings: list[WeatherReading] = []
        previous_utc: datetime | None = None
        for raw_stamp, temperature, humidity in zip(stamps, temperatures, humidities, strict=True):
            if type(raw_stamp) is int:
                stamp = _timestamp(raw_stamp, zone)
            else:
                stamp = datetime.fromisoformat(raw_stamp)
                stamp = stamp.replace(tzinfo=zone) if stamp.tzinfo is None else stamp.astimezone(zone)
            stamp_utc = stamp.astimezone(UTC)
            if previous_utc is not None and stamp_utc <= previous_utc:
                raise ValueError("Chuỗi thời gian theo giờ phải tăng dần.")
            previous_utc = stamp_utc
            readings.append(
                WeatherReading(
                    timestamp=stamp,
                    temperature_c=_reading_value(temperature),
                    humidity_pct=_reading_value(humidity),
                )
            )
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise WeatherAPIError("Open-Meteo trả dữ liệu thời tiết lịch sử không hợp lệ.") from exc
    return zone.key, tuple(readings)


@lru_cache(maxsize=32)
def _fetch_historical_weather_cached(
    latitude: float, longitude: float, start_iso: str, end_iso: str, granularity: str
) -> HistoricalWeatherSnapshot:
    """Cache theo tọa độ, kỳ đo và độ phân giải; chia khoảng thành các request năm."""
    first = date.fromisoformat(start_iso)
    last = date.fromisoformat(end_iso)
    timezone_name = "UTC"
    daily_rows: dict[date, DailyWeatherReading] = {}
    hourly_rows: dict[datetime, WeatherReading] = {}
    cursor = first

    while cursor <= last:
        chunk_end = min(cursor + timedelta(days=_HISTORICAL_CHUNK_DAYS - 1), last)
        variables = (
            {"daily": _DAILY_VARIABLES}
            if granularity == "daily"
            else {"hourly": _VARIABLES, "timeformat": "unixtime"}
        )
        body = _fetch_payload(
            _ARCHIVE_URL,
            {
                "latitude": latitude,
                "longitude": longitude,
                "start_date": cursor.isoformat(),
                "end_date": chunk_end.isoformat(),
                **variables,
                "timezone": "auto",
                "temperature_unit": "celsius",
            },
            timeout=8.0,
        )
        if granularity == "daily":
            timezone_name, readings = _parse_daily_payload(body, source="open-meteo-archive")
            daily_rows.update((reading.day, reading) for reading in readings)
        else:
            timezone_name, readings = _parse_hourly_archive_payload(body)
            hourly_rows.update((reading.timestamp.astimezone(UTC), reading) for reading in readings)
        cursor = chunk_end + timedelta(days=1)

    daily = tuple(daily_rows[day] for day in sorted(daily_rows))
    hourly = tuple(hourly_rows[stamp] for stamp in sorted(hourly_rows))
    has_temperature = (
        any(item.temp_mean_c is not None for item in daily)
        if granularity == "daily"
        else any(item.temperature_c is not None for item in hourly)
    )
    if not has_temperature:
        raise WeatherAPIError("Open-Meteo chưa có dữ liệu nhiệt độ lịch sử cho vị trí và kỳ này.")
    return HistoricalWeatherSnapshot(
        timezone=timezone_name,
        latitude=latitude,
        longitude=longitude,
        fetched_at=datetime.now(UTC),
        daily=daily,
        hourly=hourly,
        granularity=granularity,
    )


def fetch_historical_weather(
    lat: float,
    lon: float,
    start_date: date | str,
    end_date: date | str,
    granularity: str = "daily",
) -> HistoricalWeatherSnapshot:
    """Tải dữ liệu Archive theo ngày hoặc giờ, chia request dài và dùng cache kết quả."""
    _validate_coordinate(lat, 90, "Vĩ độ")
    _validate_coordinate(lon, 180, "Kinh độ")
    first = _coerce_date(start_date, "Ngày bắt đầu")
    last = _coerce_date(end_date, "Ngày kết thúc")
    if first > last:
        raise ValueError("Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.")
    if granularity not in {"daily", "hourly"}:
        raise ValueError("granularity phải là 'daily' hoặc 'hourly'.")
    if last > datetime.now(UTC).date():
        raise ValueError("Không thể tải thời tiết lịch sử cho ngày trong tương lai.")
    if (last - first).days + 1 > _MAX_HISTORICAL_DAYS:
        raise ValueError("Khoảng thời gian tải thời tiết lịch sử tối đa 10 năm.")
    return _fetch_historical_weather_cached(
        float(lat), float(lon), first.isoformat(), last.isoformat(), granularity
    )


def fetch_historical_daily_weather(
    latitude: float,
    longitude: float,
    start_date: date | str,
    end_date: date | str,
    *,
    timeout: float = 8.0,
    today: date | None = None,
) -> HistoricalWeatherSnapshot:
    """Lấy nhiệt độ trung bình/min/max và độ ẩm theo ngày cho kỳ kiểm toán."""
    _validate_coordinate(latitude, 90, "Vĩ độ")
    _validate_coordinate(longitude, 180, "Kinh độ")
    first = _coerce_date(start_date, "Ngày bắt đầu")
    last = _coerce_date(end_date, "Ngày kết thúc")
    if first > last:
        raise ValueError("Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.")
    reference_today = today or datetime.now(UTC).date()
    if first > reference_today:
        raise ValueError("Không thể tải thời tiết lịch sử cho ngày trong tương lai.")
    if last > reference_today:
        last = reference_today
    if (last - first).days + 1 > _MAX_HISTORICAL_DAYS:
        raise ValueError("Khoảng thời gian tải thời tiết lịch sử tối đa 10 năm.")

    archive_cutoff = reference_today - timedelta(days=_ARCHIVE_LAG_DAYS)
    merged: dict[date, DailyWeatherReading] = {}
    timezone_name = "UTC"

    def _query_daily(url: str, range_start: date, range_end: date, source: str) -> None:
        nonlocal timezone_name
        body = _fetch_payload(
            url,
            {
                "latitude": latitude,
                "longitude": longitude,
                "start_date": range_start.isoformat(),
                "end_date": range_end.isoformat(),
                "daily": _DAILY_VARIABLES,
                "timezone": "auto",
                "temperature_unit": "celsius",
            },
            timeout=timeout,
        )
        timezone_name, readings = _parse_daily_payload(body, source=source)
        for reading in readings:
            existing = merged.get(reading.day)
            if existing is None or (existing.temp_mean_c is None and reading.temp_mean_c is not None):
                merged[reading.day] = reading

    if first <= archive_cutoff:
        _query_daily(_ARCHIVE_URL, first, min(last, archive_cutoff), "open-meteo-archive")
    if last > archive_cutoff:
        recent_start = max(first, archive_cutoff - timedelta(days=2))
        _query_daily(_FORECAST_URL, recent_start, last, "open-meteo-forecast")

    ordered = tuple(merged[day] for day in sorted(merged))
    if not ordered or all(reading.temp_mean_c is None for reading in ordered):
        raise WeatherAPIError("Open-Meteo chưa có dữ liệu nhiệt độ lịch sử cho vị trí và kỳ này.")
    return HistoricalWeatherSnapshot(
        timezone=timezone_name,
        latitude=float(latitude),
        longitude=float(longitude),
        fetched_at=datetime.now(UTC),
        daily=ordered,
    )
