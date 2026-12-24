"""Bounded, cached current weather from Open-Meteo; never invent observations."""
import json
import math
import threading
import time
from datetime import timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from rec_agent.timeutil import to_utc, to_utc_iso, utc_now

_cache = {}
_lock = threading.Lock()


def weather_label(code):
    if code == 0:
        return '晴朗'
    if code in (1, 2, 3):
        return '多云'
    if code in (45, 48):
        return '有雾'
    if code in (71, 73, 75, 77, 85, 86):
        return '降雪'
    if code in (95, 96, 99):
        return '雷雨'
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return '降雨'
    return '天气信息'


class WeatherProvider:
    def current(self, lng, lat, *, enabled=True, now=None):
        if not enabled:
            return {'available': False, 'reason': 'disabled', 'label': '未启用天气'}
        now = now or utc_now()
        # Only send a coarse ~1 km area, never a user's precise coordinates.
        key = (round(lat, 2), round(lng, 2))
        with _lock:
            cached = _cache.get(key)
            if cached and time.monotonic() - cached[0] < 600:
                return dict(cached[1], cached=True)
        try:
            query = urlencode({'latitude': key[0], 'longitude': key[1],
                               'current': 'temperature_2m,precipitation,weather_code,is_day',
                               'timezone': 'UTC', 'forecast_days': 1})
            request = Request('https://api.open-meteo.com/v1/forecast?' + query,
                              headers={'User-Agent': 'Zhiwei-Local-Agent/0.1'})
            with urlopen(request, timeout=3) as response:
                payload = json.loads(response.read(65536))
            current = payload['current']
            at = to_utc(current['time'])
            temperature = current['temperature_2m']
            rain = current['precipitation']
            code = current['weather_code']
            if (at is None or abs(now - at) > timedelta(hours=2)
                    or type(temperature) not in (int, float) or not math.isfinite(temperature)
                    or not -100 <= temperature <= 70 or type(code) is not int
                    or type(rain) not in (int, float) or not math.isfinite(rain) or not 0 <= rain <= 1000):
                raise ValueError('invalid_weather')
            result = {'available': True, 'temperature_c': temperature, 'precipitation_mm': rain,
                      'weather_code': code, 'label': weather_label(code), 'is_day': current.get('is_day') == 1,
                      'observed_at': to_utc_iso(at), 'source': 'Open-Meteo',
                      'source_url': 'https://open-meteo.com/', 'data_kind': 'weather_model',
                      'location_precision': '0.01_degree', 'cached': False}
        except Exception:
            result = {'available': False, 'reason': 'unavailable', 'label': '天气暂不可用', 'source': 'Open-Meteo'}
        with _lock:
            if len(_cache) > 256:
                _cache.clear()
            _cache[key] = (time.monotonic() if result['available'] else time.monotonic() - 540, result)
        return result
