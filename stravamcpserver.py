import os
import sys
import time
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# -------------------------
# logging (stderr only)
# -------------------------
logger = logging.getLogger("strava-mcp")
logger.setLevel(logging.INFO)

_handler = logging.StreamHandler(sys.stderr)
_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
_handler.setFormatter(_formatter)
logger.addHandler(_handler)

# -------------------------
# env
# -------------------------
load_dotenv()

STRAVA_CLIENT_ID = os.getenv("STRAVA_CLIENT_ID")
STRAVA_CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET")
STRAVA_ACCESS_TOKEN = os.getenv("STRAVA_ACCESS_TOKEN")
STRAVA_REFRESH_TOKEN = os.getenv("STRAVA_REFRESH_TOKEN")
STRAVA_EXPIRES_AT = int(os.getenv("STRAVA_EXPIRES_AT") or "0")

API_BASE = "https://www.strava.com/api/v3"

if not STRAVA_CLIENT_ID or not STRAVA_CLIENT_SECRET:
    raise RuntimeError("Missing STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET")

# -------------------------
# MCP
# -------------------------
mcp = FastMCP("strava-local-mcp")

# -------------------------
# helpers
# -------------------------
def _refresh_access_token_if_needed() -> str:
    global STRAVA_ACCESS_TOKEN, STRAVA_REFRESH_TOKEN, STRAVA_EXPIRES_AT

    now = int(time.time())
    if STRAVA_ACCESS_TOKEN and (STRAVA_EXPIRES_AT - now) > 60:
        return STRAVA_ACCESS_TOKEN

    if not STRAVA_REFRESH_TOKEN:
        raise RuntimeError("STRAVA_REFRESH_TOKEN is missing")

    logger.info("Refreshing Strava access token")
    r = httpx.post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": STRAVA_CLIENT_ID,
            "client_secret": STRAVA_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": STRAVA_REFRESH_TOKEN,
        },
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()

    STRAVA_ACCESS_TOKEN = data["access_token"]
    STRAVA_REFRESH_TOKEN = data["refresh_token"]
    STRAVA_EXPIRES_AT = int(data["expires_at"])

    logger.info("Token refreshed successfully")
    return STRAVA_ACCESS_TOKEN


def _auth_headers() -> dict[str, str]:
    token = _refresh_access_token_if_needed()
    return {"Authorization": f"Bearer {token}"}


def _parse_strava_time(dt_str: str) -> datetime:
    """
    Strava timestamps are typically ISO8601 like "2026-01-04T01:23:45Z".
    """
    if dt_str.endswith("Z"):
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    return datetime.fromisoformat(dt_str)


def _meters_to_km(m: float) -> float:
    return m / 1000.0


def _seconds_to_hms(sec: int) -> str:
    sec = max(0, int(sec))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h > 0:
        return f"{h}h {m}m {s}s"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


def _safe_get(d: dict[str, Any], key: str, default: Any = None) -> Any:
    v = d.get(key, default)
    return default if v is None else v


def _list_activities(per_page: int = 50, page: int = 1, after_epoch: int | None = None) -> list[dict]:
    params: dict[str, Any] = {"per_page": per_page, "page": page}
    if after_epoch is not None:
        params["after"] = after_epoch  # epoch seconds
    r = httpx.get(
        f"{API_BASE}/athlete/activities",
        headers=_auth_headers(),
        params=params,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _parse_strava_local(dt_str: str, tz: ZoneInfo) -> datetime:
    """
    Parse Strava time string into timezone-aware datetime in tz.
    - "....Z" or with offset => parse aware, convert to tz
    - naive (no offset) => treat as local time in tz
    """
    if dt_str.endswith("Z"):
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        return dt.astimezone(tz)
    # if contains explicit offset like +09:00
    if "+" in dt_str[10:] or "-" in dt_str[10:]:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=tz)
        return dt.astimezone(tz)

    # naive local
    dt = datetime.fromisoformat(dt_str)
    return dt.replace(tzinfo=tz)

# -------------------------
# base tools
# -------------------------
@mcp.tool()
def get_authenticated_athlete() -> dict:
    """Get authenticated athlete profile."""
    r = httpx.get(f"{API_BASE}/athlete", headers=_auth_headers(), timeout=30)
    r.raise_for_status()
    return r.json()


@mcp.tool()
def list_athlete_activities(per_page: int = 30, page: int = 1) -> list[dict]:
    """List athlete activities."""
    r = httpx.get(
        f"{API_BASE}/athlete/activities",
        headers=_auth_headers(),
        params={"per_page": per_page, "page": page},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


@mcp.tool()
def create_manual_activity(
    name: str,
    sport_type: str,
    start_date_local: str,  # ISO8601
    elapsed_time: int,
    description: str | None = None,
    distance_m: float | None = None,
) -> dict:
    """Create a manual activity (requires activity:write)."""
    payload: dict[str, Any] = {
        "name": name,
        "sport_type": sport_type,
        "start_date_local": start_date_local,
        "elapsed_time": elapsed_time,
    }
    if description:
        payload["description"] = description
    if distance_m is not None:
        payload["distance"] = distance_m

    r = httpx.post(f"{API_BASE}/activities", headers=_auth_headers(), data=payload, timeout=30)
    r.raise_for_status()
    return r.json()


# =========================================================
# extensions
# =========================================================

@mcp.tool()
def summarize_recent_activities(days: int = 7, max_items: int = 20) -> dict:
    """
    Recent activities summary for the last N days.
    Returns totals + compact list.
    """
    if days <= 0:
        raise ValueError("days must be > 0")
    max_items = max(1, min(200, int(max_items)))

    now_utc = datetime.now(timezone.utc)
    since_utc = now_utc - timedelta(days=int(days))
    after_epoch = int(since_utc.timestamp())

    # Pull pages until we have enough or the API returns empty
    activities: list[dict] = []
    page = 1
    while len(activities) < max_items:
        batch = _list_activities(per_page=50, page=page, after_epoch=after_epoch)
        if not batch:
            break
        activities.extend(batch)
        page += 1
        if page > 10:  # safety stop
            break

    activities = activities[:max_items]

    totals: dict[str, Any] = {
        "count": len(activities),
        "distance_km": 0.0,
        "moving_time_sec": 0,
        "elapsed_time_sec": 0,
        "elev_gain_m": 0.0,
        "by_sport_type": {},  # sport_type -> stats
    }

    items = []
    for a in activities:
        sport = _safe_get(a, "sport_type", _safe_get(a, "type", "Unknown"))
        dist_m = float(_safe_get(a, "distance", 0.0))
        moving = int(_safe_get(a, "moving_time", 0))
        elapsed = int(_safe_get(a, "elapsed_time", 0))
        elev = float(_safe_get(a, "total_elevation_gain", 0.0))
        start = _safe_get(a, "start_date", "")
        name = _safe_get(a, "name", "")
        aid = _safe_get(a, "id", None)

        totals["distance_km"] += _meters_to_km(dist_m)
        totals["moving_time_sec"] += moving
        totals["elapsed_time_sec"] += elapsed
        totals["elev_gain_m"] += elev

        by = totals["by_sport_type"].setdefault(
            sport, {"count": 0, "distance_km": 0.0, "moving_time_sec": 0, "elev_gain_m": 0.0}
        )
        by["count"] += 1
        by["distance_km"] += _meters_to_km(dist_m)
        by["moving_time_sec"] += moving
        by["elev_gain_m"] += elev

        items.append(
            {
                "id": aid,
                "start_date": start,
                "name": name,
                "sport_type": sport,
                "distance_km": round(_meters_to_km(dist_m), 2),
                "moving_time": _seconds_to_hms(moving),
                "elevation_gain_m": round(elev, 1),
            }
        )

    totals["distance_km"] = round(totals["distance_km"], 2)
    totals["elev_gain_m"] = round(totals["elev_gain_m"], 1)
    totals["moving_time"] = _seconds_to_hms(totals["moving_time_sec"])
    totals["elapsed_time"] = _seconds_to_hms(totals["elapsed_time_sec"])

    # Pretty by_sport_type
    pretty_by = {}
    for sport, v in totals["by_sport_type"].items():
        pretty_by[sport] = {
            "count": v["count"],
            "distance_km": round(v["distance_km"], 2),
            "moving_time": _seconds_to_hms(v["moving_time_sec"]),
            "elevation_gain_m": round(v["elev_gain_m"], 1),
        }
    totals["by_sport_type"] = pretty_by

    return {
        "since_utc": since_utc.isoformat(),
        "until_utc": now_utc.isoformat(),
        "totals": totals,
        "items": items,
    }


@mcp.tool()
def weekly_stats(weeks: int = 1, week_start: str = "monday", tz_name: str = "Asia/Tokyo") -> dict:
    """
    Weekly stats for last N weeks, based on local week boundaries (tz_name).
    week_start: "monday" or "sunday"
    """
    weeks = max(1, min(12, int(weeks)))
    ws = week_start.lower().strip()
    if ws not in ("monday", "sunday"):
        raise ValueError('week_start must be "monday" or "sunday"')

    tz = ZoneInfo(tz_name)
    now_local = datetime.now(tz)

    # local week start
    wd = now_local.weekday()  # Mon=0..Sun=6
    if ws == "monday":
        start_of_this_week_local = (now_local - timedelta(days=wd)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        sunday_index = (wd + 1) % 7  # Sun=0
        start_of_this_week_local = (now_local - timedelta(days=sunday_index)).replace(hour=0, minute=0, second=0, microsecond=0)

    start_range_local = start_of_this_week_local - timedelta(weeks=weeks - 1)

    # Strava "after" expects epoch seconds (UTC instant)
    after_epoch = int(start_range_local.astimezone(timezone.utc).timestamp())

    # fetch activities after start_range_local
    activities: list[dict] = []
    page = 1
    while True:
        batch = _list_activities(per_page=200, page=page, after_epoch=after_epoch)
        if not batch:
            break
        activities.extend(batch)
        page += 1
        if page > 10:
            break

    # buckets: i=0 this week, i=1 last week, ...
    buckets: list[dict[str, Any]] = []
    for i in range(weeks):
        wk_start_local = start_of_this_week_local - timedelta(weeks=i)
        wk_end_local = wk_start_local + timedelta(days=7)
        buckets.append(
            {
                "week_start_local": wk_start_local.isoformat(),
                "week_end_local": wk_end_local.isoformat(),
                "count": 0,
                "distance_km": 0.0,
                "moving_time_sec": 0,
                "elev_gain_m": 0.0,
                "by_sport_type": {},
            }
        )

    def bucket_index_local(dt_local: datetime) -> int | None:
        if dt_local < start_range_local or dt_local >= start_of_this_week_local + timedelta(days=7):
            return None
        # dt_local in [start_range_local, end_of_this_week)
        delta = dt_local - start_of_this_week_local
        # this week => delta >=0 and <7d => idx 0
        # last week => delta in [-7d,0) => idx 1
        idx = int((-delta.days) // 7) if delta.days < 0 else 0
        if 0 <= idx < weeks:
            return idx
        return None

    for a in activities:
        # prefer local time for grouping
        start_str = _safe_get(a, "start_date_local", None) or _safe_get(a, "start_date", None)
        if not start_str:
            continue
        dt_local = _parse_strava_local(start_str, tz)

        idx = bucket_index_local(dt_local)
        if idx is None:
            continue

        sport = _safe_get(a, "sport_type", _safe_get(a, "type", "Unknown"))
        dist_m = float(_safe_get(a, "distance", 0.0))
        moving = int(_safe_get(a, "moving_time", 0))
        elev = float(_safe_get(a, "total_elevation_gain", 0.0))

        b = buckets[idx]
        b["count"] += 1
        b["distance_km"] += _meters_to_km(dist_m)
        b["moving_time_sec"] += moving
        b["elev_gain_m"] += elev

        by = b["by_sport_type"].setdefault(
            sport, {"count": 0, "distance_km": 0.0, "moving_time_sec": 0, "elev_gain_m": 0.0}
        )
        by["count"] += 1
        by["distance_km"] += _meters_to_km(dist_m)
        by["moving_time_sec"] += moving
        by["elev_gain_m"] += elev

    # format
    for b in buckets:
        b["distance_km"] = round(b["distance_km"], 2)
        b["elev_gain_m"] = round(b["elev_gain_m"], 1)
        b["moving_time"] = _seconds_to_hms(b["moving_time_sec"])

        pretty_by = {}
        for sport, v in b["by_sport_type"].items():
            pretty_by[sport] = {
                "count": v["count"],
                "distance_km": round(v["distance_km"], 2),
                "moving_time": _seconds_to_hms(v["moving_time_sec"]),
                "elevation_gain_m": round(v["elev_gain_m"], 1),
            }
        b["by_sport_type"] = pretty_by

    return {
        "tz_name": tz_name,
        "week_start": ws,
        "weeks": weeks,
        "generated_at_local": now_local.isoformat(),
        "items": buckets,
    }

@mcp.tool()
def detect_last_ride_and_comment() -> dict:
    """
    Detect last Ride and generate a short coaching-style comment prompt payload.
    (Text generation itself can be done by Claude using this tool output.)
    """
    # pull latest activities and find a Ride-like entry
    activities = _list_activities(per_page=30, page=1)

    last_ride = None
    for a in activities:
        sport = (_safe_get(a, "sport_type", _safe_get(a, "type", "")) or "").lower()
        # Strava uses "Ride" / "VirtualRide" / "GravelRide" etc depending on settings
        if "ride" in sport:
            last_ride = a
            break

    if not last_ride:
        return {
            "found": False,
            "message": "No recent ride-type activity found in the latest 30 activities.",
        }

    name = _safe_get(last_ride, "name", "")
    start_date = _safe_get(last_ride, "start_date", "")
    dist_km = round(_meters_to_km(float(_safe_get(last_ride, "distance", 0.0))), 2)
    moving_sec = int(_safe_get(last_ride, "moving_time", 0))
    elev_m = round(float(_safe_get(last_ride, "total_elevation_gain", 0.0)), 1)
    avg_speed = float(_safe_get(last_ride, "average_speed", 0.0))  # m/s
    avg_speed_kmh = round(avg_speed * 3.6, 1)

    # Simple heuristics for comment hints
    hints = []
    if dist_km >= 60:
        hints.append("距離しっかり。補給と回復を意識すると伸びやすい。")
    if elev_m >= 600:
        hints.append("登り多め。翌日はゾーン2で脚を回すのが◎。")
    if avg_speed_kmh >= 28:
        hints.append("巡航速め。疲労が残るなら睡眠と糖質を手厚く。")
    if moving_sec >= 3 * 3600:
        hints.append("長時間。体幹と臀筋の補強も効きそう。")
    if not hints:
        hints.append("良いライド。次は目的（ベース/閾値/回復）を決めると成果が出やすい。")

    # Return a prompt skeleton Claude can expand
    return {
        "found": True,
        "ride": {
            "name": name,
            "start_date": start_date,
            "distance_km": dist_km,
            "moving_time": _seconds_to_hms(moving_sec),
            "elevation_gain_m": elev_m,
            "avg_speed_kmh": avg_speed_kmh,
        },
        "comment_seed": {
            "tone": "friendly_coach_jp",
            "bullets": hints,
            "ask": "上の情報を踏まえて、短め（3〜6文）の励まし＋次の一手提案コメントを書いてください。",
        },
    }


# -------------------------
# entry point (stdio)
# -------------------------
if __name__ == "__main__":
    logger.info("Starting Strava MCP server (stdio)")
    mcp.run()
