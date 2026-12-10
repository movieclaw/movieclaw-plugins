"""Upcoming feeds with one row per TMDB ID and the earliest upcoming release."""

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from movieclaw_media.tmdb import DEFAULT_IMAGE_BASE_URL

REGIONS = ("CN", "US", "HK", "TW", "JP", "KR", "GB")
SOURCE = "tmdb:movie:upcoming"
PUBLIC_UPCOMING_URL = "https://www.themoviedb.org/discover/movie/calendar.json"


def release_date(value, today):
    try:
        result = date.fromisoformat(value or "")
    except ValueError:
        return None
    return result if result > today else None


def make_entry(title, region, released):
    iso_date = released.isoformat()
    return {
        **title,
        "release_date": iso_date,
        "release_year": released.year,
        "release_regions": [region],
        "regional_dates": {region: iso_date},
    }


def merge_region(found, titles, region):
    for row in titles:
        movie_id = int(row["external_id"])
        current = found.get(movie_id)
        if current is None:
            found[movie_id] = row
            continue
        current["regional_dates"][region] = row["release_date"]
        if row["release_date"] < current["release_date"]:
            current["release_date"] = row["release_date"]
            current["release_year"] = row["release_year"]
            current["release_regions"] = [region]
        elif row["release_date"] == current["release_date"]:
            current["release_regions"].append(region)


def top_entries(found):
    rows = sorted(found.values(), key=lambda item: (item["release_date"], int(item["external_id"])))
    return {int(row["external_id"]): row for row in rows[:50]}


class UpcomingError(Exception):
    pass


async def public_upcoming(client, today, genre_names, region):
    async def load(language):
        response = await client.get(
            PUBLIC_UPCOMING_URL,
            params={
                "preset": "upcoming",
                "language": language,
                "locale": region,
                "region": region,
                "timezone": "UTC",
                "with_release_type": "2|3",
            },
        )
        response.raise_for_status()
        try:
            return response.json()["items_by_date"]
        except (ValueError, KeyError, TypeError) as exc:
            raise UpcomingError("TMDB 地区日历暂不可用") from exc

    days = await load("zh-CN")
    rows = []
    for day, movies in days.items():
        released = release_date(day, today)
        if released:
            rows.extend((released, raw) for raw in movies if raw.get("poster_path"))
    rows.sort(key=lambda pair: (pair[0], -(pair[1].get("popularity") or 0), pair[1]["id"]))
    rows = rows[:50]

    def needs_english(raw):
        name = (raw.get("name") or "").strip()
        return not name or (
            raw.get("original_language") != "en"
            and name == (raw.get("original_name") or "").strip()
        )

    english = {}
    if any(raw.get("original_language") != "en" for _, raw in rows):
        try:
            localized = await load("en-US")
            english = {
                raw["id"]: (raw.get("name") or "").strip()
                for movies in localized.values()
                for raw in movies
            }
        except (httpx.HTTPError, UpcomingError):
            # The primary feed can still display the translated title or original name.
            pass

    entries = {}
    for released, raw in rows:
        movie_id = raw["id"]
        original = (raw.get("original_name") or "").strip()
        localized_name = (raw.get("name") or "").strip()
        title = english.get(movie_id) if needs_english(raw) else localized_name
        title = title or localized_name or original
        if not title:
            continue
        backdrop = raw.get("backdrop_path")
        item = {
            "external_id": str(movie_id),
            "title_ref": f"tmdb:movie:{movie_id}",
            "title": title,
            "original_title": original or title,
            "original_language": raw.get("original_language"),
            "english_title": english.get(movie_id)
            or (original if raw.get("original_language") == "en" else None),
            "poster_url": f"{DEFAULT_IMAGE_BASE_URL}/w500{raw['poster_path']}",
            "backdrop_url": f"{DEFAULT_IMAGE_BASE_URL}/w1280{backdrop}" if backdrop else None,
            "genres": [
                genre_names[code] for code in raw.get("genre_ids", []) if code in genre_names
            ],
            "overview": raw.get("overview") or "",
            "popularity": raw.get("popularity"),
        }
        entries[movie_id] = make_entry(item, region, released)
    return entries


async def fetch_upcoming(region, ops):
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    options = await ops.call("discover.filter-options", {"media_type": "movie"})
    genre_names = {genre["id"]: genre["name"] for genre in options["genres"]}
    async with httpx.AsyncClient(timeout=20) as client:
        if region != "ALL":
            entries = await public_upcoming(client, today, genre_names, region)
            return entries, {region: len(entries)}

        batches = await asyncio.gather(
            *(public_upcoming(client, today, genre_names, code) for code in REGIONS)
        )
    found = {}
    counts = {}
    for code, entries in zip(REGIONS, batches, strict=True):
        counts[code] = len(entries)
        merge_region(found, entries.values(), code)
    return top_entries(found), counts
