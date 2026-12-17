#!/usr/bin/env python3
"""Send a concise Coimbatore weather and news briefing."""

import difflib
from concurrent.futures import ThreadPoolExecutor
import getpass
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from dotenv import load_dotenv, set_key


# =============================================================================
# Configuration
# =============================================================================

LOCATION_NAME = "Coimbatore"
LATITUDE = 11.0168
LONGITUDE = 76.9558
TIMEZONE = "Asia/Kolkata"
TZ = ZoneInfo(TIMEZONE)

RSS_FEEDS = [
    {"group": "international", "source": "BBC World",
     "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    {"group": "international", "source": "Al Jazeera",
     "url": "https://www.aljazeera.com/xml/rss/all.xml"},
    {"group": "international", "source": "The Guardian World",
     "url": "https://www.theguardian.com/world/rss"},
    {"group": "india", "source": "The Hindu",
     "url": "https://www.thehindu.com/news/national/feeder/default.rss"},
    {"group": "india", "source": "Indian Express",
     "url": "https://indianexpress.com/section/india/feed/"},
    {"group": "india", "source": "NDTV",
     "url": "https://feeds.feedburner.com/ndtvnews-india-news"},
    {"group": "india", "source": "Times of India",
     "url": "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms"},
]

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
CURRENTS_URL = "https://api.currentsapi.services/v1/latest-news"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
REQUEST_TIMEOUT = 10
MAX_MODEL_ATTEMPTS = 4
NON_CHAT_MARKERS = ("whisper", "tts", "orpheus", "guard", "safeguard",
                    "embed", "compound", "transcribe")
GROQ_MODEL_PREFERENCE = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.6-27b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
]

FONT = "Arial, Helvetica, sans-serif"
C_TEXT, C_HEAD, C_LABEL = "#303840", "#e7ebef", "#f4f6f8"
C_BORDER, C_MUTED, C_PAGE = "#d5dbe0", "#6b737b", "#f4f6f8"
ENV_PATH = Path(__file__).with_name(".env")

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
    55: "Dense drizzle", 56: "Light freezing drizzle", 57: "Freezing drizzle",
    61: "Light rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Freezing rain", 71: "Light snow",
    73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light rain showers", 81: "Moderate rain showers",
    82: "Violent rain showers", 85: "Light snow showers",
    86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm with hail", 99: "Severe thunderstorm with hail",
}


# =============================================================================
# Output, environment, and network helpers
# =============================================================================

def now():
    return datetime.now(TZ)


def log(message, level="notice"):
    print(message, flush=True)
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        annotation = "warning" if level == "warning" else "error" if level == "error" else None
        if annotation:
            safe = str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print("::{}::{}".format(annotation, safe), flush=True)


def write_github_summary(status, weather_ok, news_count):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(
                "## Daily briefing\n\n"
                "- Result: {}\n- Weather: {}\n- News stories: {}\n".format(
                    status, "available" if weather_ok else "unavailable", news_count)
            )
    except OSError as exc:
        log("Could not write GitHub Actions summary: {}".format(exc), "warning")


def clean_value(value, name):
    value = (value or "").replace("\r", "").replace("\n", "")
    value = value.strip().strip("\"'").strip()
    if name == "GMAIL_APP_PASSWORD":
        value = value.replace(" ", "")
    return value


def is_placeholder(value):
    if not value:
        return True
    upper = value.upper()
    return (upper.startswith("PASTE") or value.lower().startswith("your_")
            or upper in ("NONE", "NULL", "CHANGEME"))


def mask_secret(value):
    return value[:4] + "..." + value[-4:] if len(value) > 8 else "***"


def load_settings():
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    names = ("SENDER_EMAIL", "GMAIL_APP_PASSWORD", "RECEIVER_EMAIL",
             "CURRENTS_API_KEY", "GROQ_API_KEY")
    values = {}
    for name in names:
        cleaned = clean_value(os.environ.get(name), name)
        if is_placeholder(cleaned):
            cleaned = ""
        values[name] = cleaned
        if cleaned:
            os.environ[name] = cleaned
    return values


def clean_exception(exc, values):
    message = str(exc)
    for secret in values.values():
        if secret:
            message = message.replace(secret, "[redacted]")
    for address in values.get("RECEIVER_EMAIL", "").split(","):
        address = address.strip()
        if address:
            message = message.replace(address, "[recipient]")
    return message.replace("\r", " ").replace("\n", " ")[:300]


class HttpError(Exception):
    def __init__(self, status, detail):
        super().__init__("HTTP {}: {}".format(status, detail))
        self.status = status
        self.detail = detail


def http_json(url, method="GET", headers=None, body=None, timeout=REQUEST_TIMEOUT,
              retries=2):
    request_headers = {"User-Agent": "smart-weather-news-agent/1.0",
                       "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    last_error = None
    for attempt in range(retries):
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last_error = HttpError(exc.code, detail)
            if exc.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                raise last_error
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                json.JSONDecodeError) as exc:
            last_error = exc
            if attempt == retries - 1:
                raise
        time.sleep(0.8 * (attempt + 1))
    raise last_error


def fetch_feed(url):
    last_error = None
    headers = {"User-Agent": "WeatherNewsAgent/1.0",
               "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"}
    for attempt in range(2):
        try:
            response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return feedparser.parse(response.content)
        except requests.RequestException as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status not in (429, 500, 502, 503, 504) and status is not None:
                break
            if attempt < 1:
                time.sleep(0.8 * (attempt + 1))
    raise last_error


# =============================================================================
# Weather
# =============================================================================

def wmo_text(code):
    return WMO.get(code, "Unknown") if code is not None else "-"


def compass(degrees):
    if degrees is None:
        return "-"
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((degrees % 360) / 22.5 + 0.5) % 16]


def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": ("temperature_2m,apparent_temperature,relative_humidity_2m,"
                    "weather_code,wind_speed_10m,wind_direction_10m,uv_index"),
        "daily": ("temperature_2m_max,temperature_2m_min,"
                  "precipitation_probability_max,uv_index_max,sunrise,sunset"),
        "timezone": TIMEZONE,
        "forecast_days": 1,
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
    }
    return http_json(OPEN_METEO_URL + "?" + urllib.parse.urlencode(params))


def build_weather_snapshot(data):
    current, daily = data["current"], data["daily"]
    daily_value = lambda key: (daily.get(key) or [None])[0]
    rain_chance = daily_value("precipitation_probability_max")
    uv = current.get("uv_index")
    if uv is None:
        uv = daily_value("uv_index_max")
    sunrise = daily_value("sunrise")
    sunset = daily_value("sunset")
    return {
        "condition": wmo_text(current.get("weather_code")),
        "temperature": current.get("temperature_2m"),
        "feels_like": current.get("apparent_temperature"),
        "humidity": current.get("relative_humidity_2m"),
        "wind_speed": current.get("wind_speed_10m"),
        "wind_direction": compass(current.get("wind_direction_10m")),
        "rain_chance": rain_chance,
        "high": daily_value("temperature_2m_max"),
        "low": daily_value("temperature_2m_min"),
        "uv": uv,
        "sunrise": sunrise,
        "sunset": sunset,
    }


def fmt_number(value, unit="", digits=0):
    if value is None:
        return "-"
    try:
        number = round(float(value), digits)
        rendered = str(int(number)) if digits == 0 else str(number)
        return rendered + unit
    except (TypeError, ValueError):
        return str(value) + unit


def time_value(value):
    if not value:
        return "-"
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.strftime("%I:%M %p").lstrip("0") + " IST"
    except (TypeError, ValueError):
        return str(value)


def weather_fallback_summary(weather):
    return "{} in Coimbatore, {} C, feels like {} C; today's high is {} C and low {} C.".format(
        weather["condition"], fmt_number(weather["temperature"]),
        fmt_number(weather["feels_like"]), fmt_number(weather["high"]),
        fmt_number(weather["low"]))


# =============================================================================
# News feeds and selection
# =============================================================================

class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def plain_text(value):
    parser = TextExtractor()
    parser.feed(value or "")
    text = html.unescape(" ".join(parser.parts))
    return re.sub(r"\s+", " ", text).strip()


def strip_emoji(value):
    cleaned = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf]", "", value or "")
    return re.sub(r"\s+", " ", cleaned).strip()


SKIP_NEWS = re.compile(
    r"\b(video|watch|live blog|live updates|sports?|cricket|football|"
    r"entertainment|horoscope|opinions?|editorial|astrology)\b", re.I)
SKIP_URL_PATH = re.compile(
    r"/(?:videos?|live-?blog|sports?|cricket|football|entertainment|"
    r"horoscope|opinions?|editorial|astrology)(?:/|$)", re.I)
SKIP_CATEGORIES = {"sports", "sport", "entertainment", "horoscope",
                   "opinion", "opinions", "editorial", "astrology"}


def truncate_summary(text):
    if len(text) > 160:
        return text[:157].rsplit(" ", 1)[0].rstrip() + "..."
    return text


def entry_date(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime(*parsed[:6], tzinfo=timezone.utc).astimezone(TZ)


def parse_currents_date(value):
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).astimezone(TZ)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(TZ)
    except ValueError:
        return None


def currents_source(article, link):
    host = urllib.parse.urlparse(link).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host or strip_emoji(plain_text(article.get("author") or "")) or "Currents"


def fetch_currents_region(api_key, group):
    params = {"language": "en", "page_size": 20}
    if group == "international":
        params["category"] = "world"
    else:
        params["country"] = "IN"
    headers = {"Authorization": api_key, "Accept": "application/json"}
    last_error = None
    data = None
    for attempt in range(2):
        try:
            response = requests.get(CURRENTS_URL, headers=headers, params=params,
                                    timeout=REQUEST_TIMEOUT)
            if response.status_code == 401:
                raise HttpError(401, "unauthorized")
            response.raise_for_status()
            data = response.json()
            break
        except HttpError:
            raise
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status not in (429, 500, 502, 503, 504) and status is not None:
                raise
            if attempt < 1:
                time.sleep(0.8 * (attempt + 1))
    if data is None:
        raise last_error
    if str(data.get("status", "")).lower() != "ok":
        raise ValueError(data.get("message") or data.get("msg") or "Currents API error")

    now_utc = datetime.now(timezone.utc)
    stories = []
    for article in data.get("news") or []:
        cats = {str(c).strip().lower() for c in (article.get("category") or [])}
        if cats & SKIP_CATEGORIES:
            continue
        headline = strip_emoji(plain_text(article.get("title", "")))
        summary = strip_emoji(plain_text(article.get("description") or ""))
        link = (article.get("url") or "").strip()
        published = parse_currents_date(article.get("published"))
        searchable = "{} {}".format(headline, summary)
        if (not headline or not summary or not link or not published
                or not link.startswith(("https://", "http://"))
                or SKIP_NEWS.search(searchable)
                or SKIP_URL_PATH.search(urllib.parse.urlparse(link).path)):
            continue
        age = now_utc - published.astimezone(timezone.utc)
        if age < timedelta(hours=-1) or age > timedelta(hours=48):
            continue
        stories.append({
            "headline": headline,
            "summary": truncate_summary(summary),
            "source": currents_source(article, link),
            "date": published.strftime("%d %b %Y, %I:%M %p IST"),
            "url": link,
            "age_hours": max(0, age.total_seconds() / 3600),
        })
    return stories


def fetch_rss_region(group):
    now_utc = datetime.now(timezone.utc)
    feeds = [feed for feed in RSS_FEEDS if feed["group"] == group]
    if not feeds:
        return []
    stories = []
    with ThreadPoolExecutor(max_workers=len(feeds)) as executor:
        futures = [executor.submit(fetch_feed, feed["url"]) for feed in feeds]
    for feed, future in zip(feeds, futures):
        try:
            parsed = future.result()
            if getattr(parsed, "bozo", False) and not parsed.entries:
                raise ValueError("feed could not be parsed")
            for entry in parsed.entries:
                headline = strip_emoji(plain_text(entry.get("title", "")))
                summary = strip_emoji(plain_text(
                    entry.get("summary") or entry.get("description") or ""))
                link = (entry.get("link") or "").strip()
                published = entry_date(entry)
                searchable = "{} {}".format(headline, summary)
                if (not headline or not summary or not link or not published
                        or not link.startswith(("https://", "http://"))
                        or SKIP_NEWS.search(searchable)
                        or SKIP_URL_PATH.search(urllib.parse.urlparse(link).path)):
                    continue
                age = now_utc - published.astimezone(timezone.utc)
                if age < timedelta(hours=-1) or age > timedelta(hours=48):
                    continue
                stories.append({
                    "headline": headline,
                    "summary": truncate_summary(summary),
                    "source": feed["source"],
                    "date": published.strftime("%d %b %Y, %I:%M %p IST"),
                    "url": link,
                    "age_hours": max(0, age.total_seconds() / 3600),
                })
        except Exception as exc:
            log("News feed unavailable ({}): {}".format(feed["source"], exc), "warning")
    return stories


def _is_duplicate(candidate, selected):
    url = candidate["url"].rstrip("/")
    title = candidate["headline"].casefold()
    for existing in selected:
        if url == existing["url"].rstrip("/"):
            return True
        if difflib.SequenceMatcher(None, title, existing["headline"].casefold()).ratio() > 0.75:
            return True
    return False


def _select_stories(candidates, chosen_group, selected_all):
    ordered = sorted(candidates, key=lambda story: story["age_hours"])
    recent = [story for story in ordered if story["age_hours"] <= 24]
    extended = [story for story in ordered if story["age_hours"] > 24]
    for pool in (recent, extended):
        while pool and len(chosen_group) < 2:
            used_sources = {story["source"] for story in chosen_group}
            pick_index = next(
                (i for i, story in enumerate(pool)
                 if story["source"] not in used_sources
                 and not _is_duplicate(story, selected_all)),
                next((i for i, story in enumerate(pool)
                      if not _is_duplicate(story, selected_all)), None))
            if pick_index is None:
                break
            story = pool.pop(pick_index)
            chosen_group.append(story)
            selected_all.append(story)


def collect_news(currents_key="", values=None):
    chosen = {"international": [], "india": []}
    selected_all = []
    for group in ("international", "india"):
        if currents_key:
            try:
                primary = fetch_currents_region(currents_key, group)
                _select_stories(primary, chosen[group], selected_all)
            except Exception as exc:
                log("Currents {} news failed ({}); using RSS backup.".format(
                    group, clean_exception(exc, values or {})), "warning")
        if len(chosen[group]) < 2:
            backup = fetch_rss_region(group)
            _select_stories(backup, chosen[group], selected_all)
        for index, story in enumerate(chosen[group], start=1):
            story["id"] = "{}_{}".format(group, index)
    return chosen


# =============================================================================
# Optional Groq summaries
# =============================================================================

def groq_headers(api_key):
    return {"Authorization": "Bearer " + api_key}


def discover_models(api_key):
    data = http_json(GROQ_MODELS_URL, headers=groq_headers(api_key), retries=2)
    active = [item["id"] for item in data.get("data", [])
              if item.get("active", True)]
    chat = [model for model in active
            if not any(marker in model.lower() for marker in NON_CHAT_MARKERS)]
    preferred = [model for model in GROQ_MODEL_PREFERENCE if model in chat]
    return preferred + sorted(model for model in chat if model not in preferred)


def groq_chat(api_key, model, messages):
    for use_json in (True, False):
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.3,
            "max_completion_tokens": 700,
        }
        if use_json:
            payload["response_format"] = {"type": "json_object"}
        try:
            data = http_json(GROQ_CHAT_URL, method="POST",
                             headers=groq_headers(api_key), body=payload,
                             timeout=30, retries=2)
            return (data["choices"][0]["message"].get("content") or "").strip()
        except HttpError as exc:
            if exc.status != 400 or not use_json:
                raise
    return ""


def parse_json_text(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            raise
        return json.loads(match.group(0))


def make_summary_messages(weather, stories):
    data = {
        "weather": weather,
        "stories": [{"id": story["id"], "summary": story["summary"]}
                    for story in stories],
    }
    return [
        {"role": "system", "content": (
            "Write concise factual summaries using only the supplied text. "
            "Return strict JSON with key weather and one key for each story id. "
            "Weather is one sentence; each story is one line. Do not include "
            "numbers in the weather sentence, add facts, or return other keys. "
            "Return the original text if it cannot be faithfully shortened.")},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ]


def generate_summaries(weather, stories, api_key):
    fallback = {
        "weather": weather_fallback_summary(weather) if weather else "",
        "stories": {story["id"]: story["summary"] for story in stories},
    }
    if not api_key:
        return fallback
    try:
        models = discover_models(api_key)
    except HttpError as exc:
        if exc.status == 401:
            log("Groq returned HTTP 401; using Python-only summaries.", "warning")
            return fallback
        log("Groq model discovery failed; using original text: {}".format(exc), "warning")
        models = list(GROQ_MODEL_PREFERENCE)
    except Exception as exc:
        log("Groq model discovery failed; using original text: {}".format(exc), "warning")
        models = list(GROQ_MODEL_PREFERENCE)

    messages = make_summary_messages(weather, stories)
    for model in models[:MAX_MODEL_ATTEMPTS]:
        try:
            text = groq_chat(api_key, model, messages)
            parsed = parse_json_text(text)
            if not isinstance(parsed, dict):
                raise ValueError("response was not a JSON object")
            updated = False
            weather_text = parsed.get("weather")
            if (weather and isinstance(weather_text, str) and weather_text.strip()
                    and not re.search(r"\d", weather_text)):
                cleaned_weather = strip_emoji(weather_text)
                if cleaned_weather:
                    fallback["weather"] = cleaned_weather
                    updated = True
            story_outputs = parsed.get("stories", parsed)
            if isinstance(story_outputs, dict):
                valid_ids = {story["id"] for story in stories}
                for story_id, output in story_outputs.items():
                    if story_id in valid_ids and isinstance(output, str) and output.strip():
                        cleaned_story = strip_emoji(output)
                        if cleaned_story:
                            fallback["stories"][story_id] = cleaned_story
                            updated = True
            if (weather or stories) and not updated:
                raise ValueError("response contained no usable summaries")
            return fallback
        except HttpError as exc:
            if exc.status == 401:
                log("Groq returned HTTP 401; using Python-only summaries.", "warning")
                return {
                    "weather": weather_fallback_summary(weather) if weather else "",
                    "stories": {story["id"]: story["summary"] for story in stories},
                }
            log("Groq model {} failed: {}".format(model, exc), "warning")
        except Exception as exc:
            log("Groq model {} returned unusable output: {}".format(model, exc), "warning")
    log("Groq summaries unavailable; using Python-only formatting.", "warning")
    return {
        "weather": weather_fallback_summary(weather) if weather else "",
        "stories": {story["id"]: story["summary"] for story in stories},
    }


# =============================================================================
# Email rendering and delivery
# =============================================================================

def esc(value):
    return html.escape("-" if value is None else str(value), quote=True)


def weather_rows(weather):
    return [
        ("Now", "{} | {} C".format(weather["condition"],
                                   fmt_number(weather["temperature"]))),
        ("Feels like", fmt_number(weather["feels_like"], " C")),
        ("Humidity", fmt_number(weather["humidity"], "%")),
        ("Wind", "{} km/h {}".format(fmt_number(weather["wind_speed"]),
                                     weather["wind_direction"])),
        ("Rain chance", fmt_number(weather["rain_chance"], "%")),
        ("Today high/low", "{} / {} C".format(fmt_number(weather["high"]),
                                               fmt_number(weather["low"]))),
        ("UV", fmt_number(weather["uv"], "", 1)),
        ("Sunrise/Sunset", "{} / {}".format(time_value(weather["sunrise"]),
                                             time_value(weather["sunset"]))),
    ]


def stories_html(title, stories, summaries):
    out = ['<h2 style="margin:18px 0 7px;font-size:15px;color:{};">{}</h2>'.format(
        C_TEXT, esc(title))]
    for story in stories:
        summary = summaries.get(story["id"], story["summary"])
        out.append(
            '<div style="padding:6px 0;border-bottom:1px solid {};">'
            '<a href="{}" style="font-size:14px;font-weight:bold;color:{};text-decoration:underline;">{}</a>'
            '<div style="font-size:13px;line-height:1.35;color:{};margin-top:3px;">{}</div>'
            '<div style="font-size:11px;color:{};margin-top:3px;">{} | {}</div></div>'.format(
                C_BORDER, esc(story["url"]), C_TEXT, esc(story["headline"]),
                C_TEXT, esc(summary), C_MUTED, esc(story["source"]), esc(story["date"])))
    if len(stories) < 2:
        out.append('<div style="padding:6px 0;font-size:12px;color:{};">News unavailable</div>'
                   .format(C_MUTED))
    return "".join(out)


def build_email(weather, news, summaries, generated=None):
    generated = generated or now()
    subject = "Daily Briefing | Coimbatore | {}".format(
        generated.strftime("%d %b %Y, %I:%M %p IST"))
    weather_summary = (summaries.get("weather") if weather else "") or "Weather unavailable."
    rows = weather_rows(weather) if weather else [("Weather", "Weather unavailable")]
    row_html = "".join(
        '<tr><td style="width:38%;padding:5px 8px;background:{};border-bottom:1px solid {};'
        'font-size:12px;color:{};">{}</td><td style="padding:5px 8px;border-bottom:1px solid {};'
        'font-size:12px;color:{};">{}</td></tr>'.format(
            C_LABEL, C_BORDER, C_MUTED, esc(label), C_BORDER, C_TEXT, esc(value))
        for label, value in rows)
    body = (
        '<!doctype html><html><body style="margin:0;padding:10px;background:{};">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:640px;margin:0 auto;background:#fff;border:1px solid {};">'
        '<tr><td style="padding:14px 16px;font-family:{};color:{};">'
        '<h1 style="font-size:18px;margin:0 0 10px;">Daily Briefing | Coimbatore</h1>'
        '<h2 style="font-size:15px;margin:10px 0 5px;">Coimbatore Weather</h2>'
        '<div style="font-size:13px;line-height:1.4;margin-bottom:8px;">{}</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;border:1px solid {};">{}</table>'
        '{}{}'
        '<div style="font-size:10px;line-height:1.3;color:{};margin-top:13px;">'
        'Weather: Open-Meteo. News: Currents / publisher RSS. Generated {}.</div>'
        '</td></tr></table></body></html>'
    ).format(
        C_PAGE, C_BORDER, FONT, C_TEXT, esc(weather_summary), C_BORDER, row_html,
        stories_html("International News", news["international"], summaries["stories"]),
        stories_html("India News", news["india"], summaries["stories"]),
        C_MUTED, esc(generated.strftime("%d %b %Y, %I:%M %p IST")))

    text_lines = ["DAILY BRIEFING | COIMBATORE", "", "COIMBATORE WEATHER",
                  weather_summary]
    text_lines.extend("{}: {}".format(label, value) for label, value in rows)
    for title, group in (("INTERNATIONAL NEWS", "international"), ("INDIA NEWS", "india")):
        text_lines.extend(["", title])
        for story in news[group]:
            text_lines.extend([
                story["headline"],
                summaries["stories"].get(story["id"], story["summary"]),
                "{} | {}".format(story["source"], story["date"]),
                story["url"],
            ])
        if len(news[group]) < 2:
            text_lines.append("News unavailable")
    text_lines.extend([
        "", "Weather: Open-Meteo. News: Currents / publisher RSS. Generated {}.".format(
            generated.strftime("%d %b %Y, %I:%M %p IST")),
    ])
    return subject, body, "\n".join(text_lines)


def email_address_ok(address):
    return bool(re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", address))


def open_smtp(sender, password):
    last_error = None
    for attempt in range(3):
        server = None
        try:
            server = smtplib.SMTP_SSL(
                SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=20)
            server.login(sender, password)
            return server
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            last_error = exc
            if server is not None:
                try:
                    server.close()
                except OSError:
                    pass
            if attempt < 2:
                log("Gmail connection/login attempt {} failed; retrying.".format(attempt + 1),
                    "warning")
                time.sleep(attempt + 1)
    raise last_error


def make_message(subject, html_doc, text, sender, receivers):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(receivers)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    message.set_content(text)
    message.add_alternative(html_doc, subtype="html")
    return message


def send_message(server, message, receivers):
    # Sending is deliberately attempted once: SMTP acceptance must never trigger a resend.
    return server.send_message(message, to_addrs=receivers)


def close_smtp(server):
    if server is not None:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            try:
                server.close()
            except OSError:
                pass


# =============================================================================
# Startup and one-shot run
# =============================================================================

def collect_missing_values(values):
    questions = [
        ("SENDER_EMAIL", "Gmail sender address: ", False),
        ("GMAIL_APP_PASSWORD", "Gmail App Password: ", True),
        ("RECEIVER_EMAIL", "Receiver email address(es), comma separated: ", False),
    ]
    changed = False
    for name, question, hidden in questions:
        if values.get(name):
            continue
        answer = getpass.getpass(question) if hidden else input(question)
        answer = clean_value(answer, name)
        if answer:
            values[name] = answer
            changed = True
            set_key(str(ENV_PATH), name, answer)
            os.environ[name] = answer
    if changed:
        print("Entered values saved to .env.", flush=True)
    return changed


def parse_receivers(raw):
    return [address.strip() for address in raw.split(",") if address.strip()]


def run_agent():
    values = load_settings()
    dry_run = os.environ.get("DRY_RUN") == "1"
    non_interactive = (os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
                       or not sys.stdin.isatty())
    if not non_interactive and not dry_run:
        collect_missing_values(values)

    receivers = parse_receivers(values.get("RECEIVER_EMAIL", ""))
    if not dry_run:
        required = ("SENDER_EMAIL", "GMAIL_APP_PASSWORD", "RECEIVER_EMAIL")
        missing = [name for name in required if not values.get(name)]
        if values.get("SENDER_EMAIL") and not email_address_ok(values["SENDER_EMAIL"]):
            missing.append("SENDER_EMAIL (invalid address format)")
        invalid_receivers = [address for address in receivers if not email_address_ok(address)]
        if invalid_receivers:
            missing.append("RECEIVER_EMAIL (invalid address format)")
        if missing:
            detail = "Missing or invalid required variable(s): {}".format(", ".join(missing))
            log(detail, "error")
            write_github_summary("failed: missing credentials", False, 0)
            return 1, detail

    currents_key = values.get("CURRENTS_API_KEY", "")
    if currents_key:
        log("Currents key loaded: {}".format(mask_secret(currents_key)))

    api_key = values.get("GROQ_API_KEY", "")
    if api_key:
        log("Groq key loaded: {}".format(mask_secret(api_key)))

    weather = None
    try:
        log("Fetching Coimbatore weather from Open-Meteo.")
        weather = build_weather_snapshot(fetch_weather())
    except Exception as exc:
        log("Weather unavailable: {}".format(clean_exception(exc, values)), "warning")

    news = {"international": [], "india": []}
    try:
        news = collect_news(currents_key=currents_key, values=values)
    except Exception as exc:
        log("News collection failed: {}".format(clean_exception(exc, values)), "warning")
    news_count = len(news["international"]) + len(news["india"])
    if news_count == 0:
        log("No eligible news stories were available.", "warning")
    if weather is None and news_count == 0:
        detail = "Both weather and news are unavailable; no email was sent."
        log(detail, "error")
        write_github_summary("failed: weather and news unavailable", False, 0)
        return 1, detail

    story_list = news["international"] + news["india"]
    summaries = generate_summaries(weather, story_list, api_key)
    subject, html_doc, text = build_email(weather, news, summaries)
    if dry_run:
        Path(__file__).with_name("preview.html").write_text(html_doc, encoding="utf-8")
        Path(__file__).with_name("preview.txt").write_text(text, encoding="utf-8")
        log("DRY_RUN preview written to preview.html and preview.txt.")
        write_github_summary("preview generated", weather is not None, news_count)
        return 0, "Preview generated."

    sender = values["SENDER_EMAIL"]
    password = values["GMAIL_APP_PASSWORD"]
    server = None
    try:
        server = open_smtp(sender, password)
        message = make_message(subject, html_doc, text, sender, receivers)
        send_message(server, message, receivers)
        log("Email sent.")
        write_github_summary("email sent", weather is not None, news_count)
        return 0, "Email sent."
    except Exception as exc:
        reason = clean_exception(exc, values)
        log("Email failed: {}".format(reason), "error")
        write_github_summary("failed: email delivery", weather is not None, news_count)
        return 1, reason
    finally:
        close_smtp(server)


def main():
    try:
        code, _ = run_agent()
        return code
    except (KeyboardInterrupt, EOFError):
        message = "Startup cancelled."
        log(message, "error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
