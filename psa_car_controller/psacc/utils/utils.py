import logging
import socket
import threading
import time

import requests

logger = logging.getLogger(__name__)
TIMEOUT_IN_S = 10


# After a failure no request for this long, doubled up to an hour: get_temp runs for every new position, and each
# try can hold up the recording until the timeout
WEATHER_RETRY_DELAY_IN_S = 300
WEATHER_MAX_RETRY_DELAY_IN_S = 3600
_weather = {"retry_at": 0.0, "delay": 0.0}
_weather_lock = threading.Lock()


def _weather_failed():
    with _weather_lock:
        _weather["delay"] = min(max(_weather["delay"] * 2, WEATHER_RETRY_DELAY_IN_S), WEATHER_MAX_RETRY_DELAY_IN_S)
        _weather["retry_at"] = time.monotonic() + _weather["delay"]


def reset_weather_backoff():
    with _weather_lock:
        _weather.update(retry_at=0.0, delay=0.0)


def get_temp(latitude: str, longitude: str, api_key: str) -> float:
    if not (latitude and longitude and api_key):
        return None
    with _weather_lock:
        if time.monotonic() < _weather["retry_at"]:
            return None
    try:
        weather_rep = requests.get("https://api.openweathermap.org/data/3.0/onecall",
                                   params={"lat": latitude, "lon": longitude,
                                           "exclude": "minutely,hourly,daily,alerts",
                                           "appid": api_key,
                                           "units": "metric"},
                                   timeout=TIMEOUT_IN_S)
        if weather_rep.status_code != 200:
            # 401: a wrong key or one without the One Call API, the same answer each time
            logger.error("Bad answer from openweathermap (HTTP %s)", weather_rep.status_code)
            _weather_failed()
            return None
        weather_res_json = weather_rep.json()
        temp = weather_res_json.get("current", weather_res_json.get("main"))["temp"]
        logger.debug("Temperature :%fc", temp)
        with _weather_lock:
            _weather["delay"] = 0.0
        return temp
    except (requests.RequestException, ConnectionError) as e:
        # only the type: the text holds the url with the position and the api key
        logger.error("Can't connect to openweathermap (%s)", type(e).__name__)
    except (KeyError, TypeError, ValueError, AttributeError):
        logger.exception("Unable to get temperature from openweathermap :")
    _weather_failed()
    return None


def is_port_in_use(ip, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((ip, port)) == 0


class Singleton(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super(Singleton, cls).__call__(*args, **kwargs)
        return cls._instances[cls]
