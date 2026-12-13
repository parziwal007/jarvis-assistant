"""Weather from Open-Meteo: free, no account or API key needed.

An example plugin. Copy it, rename it, and change it to make your own.
"""
import json
import urllib.parse
import urllib.request

from automation.plugins import setting, tool

PLUGIN = {
    "name": "Weather",
    "description": "Current weather and the forecast for any city.",
    "needs_internet": True,
}

WEATHER_CODES = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "foggy", 48: "foggy",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 80: "rain showers", 81: "rain showers",
    82: "violent rain showers", 95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail",
}


def _get(url, **params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=10) as response:
        return json.load(response)


def _place(city):
    city = city or setting("JARVIS_HOME_CITY", "")
    if not city:
        raise ValueError("which city? You can set JARVIS_HOME_CITY in .env")
    found = _get("https://geocoding-api.open-meteo.com/v1/search", name=city, count=1).get("results")
    if not found:
        raise ValueError(f"I couldn't find a place called {city}")
    return found[0]


@tool("Current weather for a city (or the home city from .env when none is said).",
      city=("str", False, "city name; leave out for the user's home city"))
def weather_now(city=None):
    place = _place(city)
    now = _get("https://api.open-meteo.com/v1/forecast", latitude=place["latitude"], longitude=place["longitude"],
               current="temperature_2m,apparent_temperature,weather_code,wind_speed_10m")["current"]
    sky = WEATHER_CODES.get(now.get("weather_code"), "")
    return (f"In {place['name']} it's {round(now['temperature_2m'])} degrees and {sky}, feels like "
            f"{round(now['apparent_temperature'])}, wind {round(now['wind_speed_10m'])} km/h.")


@tool("Weather forecast for the next few days in a city: highs, lows and rain chance per day.",
      city=("str", False, "city name; leave out for the user's home city"),
      days=("int", False, "how many days, 1 to 7 (default 3)"))
def weather_forecast(city=None, days=3):
    place = _place(city)
    daily = _get("https://api.open-meteo.com/v1/forecast", latitude=place["latitude"], longitude=place["longitude"],
                 daily="temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                 forecast_days=max(1, min(int(days or 3), 7)), timezone="auto")["daily"]
    # Returning a dict means "data": Jarvis reads it and answers in its own words.
    return {
        "place": place["name"],
        "days": [
            {"date": date, "high": high, "low": low, "rain_chance": rain, "sky": WEATHER_CODES.get(code, "")}
            for date, high, low, rain, code in zip(daily["time"], daily["temperature_2m_max"],
                                                   daily["temperature_2m_min"],
                                                   daily["precipitation_probability_max"], daily["weather_code"])
        ],
    }
