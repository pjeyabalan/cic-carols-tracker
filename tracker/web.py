from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
import re
import ssl
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

try:
    import certifi
except ImportError:  # pragma: no cover
    certifi = None  # type: ignore[assignment]

from flask import (
    Flask,
    Response,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)

from tracker.data_sources import (
    CarolsStop,
    CsvDataSource,
    PostgresDataSource,
    normalize_address_key,
    resolve_pg_dsn,
)
from tracker.events import event_bus
from tracker.gps import (
    Coordinate,
    RoutePlan,
    cluster_two_teams,
    forecast_dynamic_etas,
    optimize_route_2opt,
    simulate_live_updates,
    simulate_route,
)

app = Flask(
    __name__,
    template_folder=Path(__file__).resolve().parent / "templates",
)

FAVICON_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0"
    "lEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg=="
)


def _resolve_csv_path() -> Path:
    base = Path(__file__).resolve().parents[1]
    return base / "data" / "carols_schedule.csv"


pg_dsn = resolve_pg_dsn()
if pg_dsn:
    data_source = PostgresDataSource(pg_dsn)
else:
    data_source = CsvDataSource(_resolve_csv_path())


@app.route("/registrations/delete/<int:item_id>", methods=["POST"])
def delete_registration(item_id: int):
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"success": False, "error": "Deleting requires DATABASE_URL or PG_DSN."}), 400
    try:
        data_source.delete_stop_by_id(item_id)
        event_bus.publish("stop_deleted", {"id": item_id})
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _parse_float(value: Optional[str], default: float) -> float:
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _parse_time_window(start: Optional[str], end: Optional[str]) -> Optional[tuple[str, str]]:
    if start and end:
        return start, end
    return None


def _split_address_components(full_address: Optional[str]) -> tuple[str, Optional[str], Optional[str]]:
    """Split full address into street, city, state using commas.
    If last token is a 2-letter state (e.g., IL), treat it as state; next token as city.
    """
    if not full_address:
        return "", None, None
    parts = [p.strip() for p in str(full_address).split(",") if p is not None]
    if not parts:
        return "", None, None
    street = ""
    city: Optional[str] = None
    state: Optional[str] = None
    if len(parts) >= 3:
        maybe_state = parts[-1]
        if len(maybe_state) == 2 and maybe_state.isalpha():
            state = maybe_state.upper()
            city = parts[-2] or None
            street = ", ".join(parts[:-2]).strip()
        else:
            city = parts[-2] or None
            street = ", ".join(parts[:-1]).strip()
    elif len(parts) == 2:
        city = parts[1] or None
        street = parts[0]
    else:
        street = parts[0]
    return street, city, state


def _compose_address(street: str, city: Optional[str], state: Optional[str]) -> str:
    parts = [street.strip()] if street else []
    if city:
        parts.append(city.strip())
    if state:
        parts.append(state.strip().upper())
    return ", ".join([p for p in parts if p])


def _now_local() -> datetime:
    """Return current time in Central Standard Time (UTC-6) by default.

    If you prefer DST-aware behavior, set APP_TIMEZONE to an IANA zone like
    "America/Chicago". If APP_TIMEZONE is set to "CST" or "UTC-6", a fixed
    offset of -06:00 will be used (no DST).
    """
    tz_name = os.getenv("APP_TIMEZONE", "America/Chicago")
    if tz_name.upper() in {"CST", "UTC-6", "UTC-06", "UTC-06:00"}:
        tz = timezone(timedelta(hours=-6))
        return datetime.now(tz)
    # Try IANA zone if provided
    try:
        tz = ZoneInfo(tz_name)
        return datetime.now(tz)
    except Exception:
        # Fallback to fixed CST (no DST)
        tz = timezone(timedelta(hours=-6))
        return datetime.now(tz)


@app.route("/healthz")
def healthz():
    """Health check endpoint for Render."""
    return jsonify(
        {
            "ok": True,
            "database": "postgres" if isinstance(data_source, PostgresDataSource) else "csv",
        }
    )


@app.route("/favicon.ico")
def favicon():
    response = make_response(FAVICON_BYTES)
    response.headers["Content-Type"] = "image/png"
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@dataclass(frozen=True)
class StopDisplay:
    stop: CarolsStop
    display_time: str
    status: str
    badge: str
    css_class: str
    is_current: bool
    eta_display: Optional[str] = None


def _parse_hhmm(value: Optional[str]) -> Optional[time]:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError:  # pragma: no cover
        return None


def _annotate_stops(stops: Iterable[CarolsStop], reference: datetime) -> list[StopDisplay]:
    annotated: list[StopDisplay] = []
    sorted_stops = sorted(stops, key=_sort_key)
    etas = forecast_dynamic_etas(sorted_stops, reference)
    # Determine the first unvisited index using address_visited when available; fallback to time
    first_pending_index = None
    for idx, stop in enumerate(sorted_stops):
        if not _is_done(reference, stop):
            first_pending_index = idx
            break
    for idx, stop in enumerate(sorted_stops):
        scheduled = _parse_hhmm(stop.scheduled_time)
        display_time = scheduled.strftime("%I:%M %p") if scheduled else "TBD"
        # Date-aware status
        done = _is_done(reference, stop)
        status = "done" if done else "pending"
        badge = "Completed" if done else "Upcoming"
        css_class = "status-done" if done else "status-pending"
        is_current = first_pending_index is not None and idx == first_pending_index
        annotated.append(
            StopDisplay(
                stop=stop,
                display_time=display_time,
                status=status,
                badge=badge,
                css_class=css_class,
                is_current=is_current,
                eta_display=etas.get(idx),
            )
        )
    return annotated


def _sort_key(stop: CarolsStop) -> tuple[int, int]:
    # Prefer explicit visit order if provided; fall back to time
    if stop.visit_order is not None:
        return (stop.visit_order, 0)
    parsed = _parse_hhmm(stop.scheduled_time)
    if parsed:
        return (parsed.hour * 60 + parsed.minute, 0)
    return (9999, 0)


def _scheduled_time(reference: datetime, stop: CarolsStop) -> datetime:
    scheduled = _parse_hhmm(stop.scheduled_time)
    if not scheduled:
        return reference
    return reference.replace(hour=scheduled.hour, minute=scheduled.minute, second=0, microsecond=0)


def _is_done(reference: datetime, stop: CarolsStop) -> bool:
    """Strictly use address_visited to determine done/pending; ignore time/date."""
    return bool(stop.address_visited) if stop.address_visited is not None else False


def _city_labels_map() -> dict[str, str]:
    """Return area/city labels keyed by ISO date for 2026 and 2025 schedules."""
    return {
        **CAROLS_2026_AREA_MAP,
        "2025-12-03": "Buffalo Grove",
        "2025-12-05": "Mount Prospect",
        "2025-12-06": "Arlington Heights",
        "2025-12-09": "Elgin",
        "2025-12-10": "Schaumburg",
        "2025-12-12": "Hawthorn Woods / Vernon Hills",
        "2025-12-13": "Buffalo Grove",
        "2025-12-16": "Palatine",
        "2025-12-17": "Gurnee",
        "2025-12-18": "Hoffman Estates",
        "2025-12-21": "Little Sisters of Hope",
        "2025-12-22": "CIC",
    }


def _build_tracker_date_options(
    all_stops: Iterable[CarolsStop],
    *,
    iso_today: str,
    selected_date: str,
) -> list[dict]:
    """Build dropdown options for the tracker date selector (Today + scheduled Carols dates)."""
    non_rsvp_stops = [s for s in all_stops if not _is_christmas_rsvp(s)]
    date_counts: dict[str, int] = {}
    db_dates: list[str] = []
    for s in non_rsvp_stops:
        if s.date:
            db_dates.append(s.date)
            date_counts[s.date] = date_counts.get(s.date, 0) + 1

    planned_dates = _build_planned_dates(extra_iso_dates=db_dates)
    city_labels = _city_labels_map()
    planned_isos = {d.strftime("%Y-%m-%d") for d in planned_dates}

    def _make_option(d: date, *, is_unscheduled_today: bool = False) -> dict:
        iso = d.strftime("%Y-%m-%d")
        area = city_labels.get(iso)
        count = date_counts.get(iso, 0)
        short_display = d.strftime("%a, %b %-d")
        is_today = iso == iso_today
        if is_unscheduled_today:
            label = f"Today · {short_display} (No carols scheduled)"
        else:
            prefix = "Today · " if is_today else ""
            area_part = f" — {area}" if area else ""
            count_part = f" ({count} {'house' if count == 1 else 'houses'})" if count > 0 else ""
            label = f"{prefix}{short_display}{area_part}{count_part}"
        return {
            "date": iso,
            "short_display": short_display,
            "area": area,
            "count": count,
            "is_today": is_today,
            "is_selected": iso == selected_date,
            "label": label,
        }

    options: list[dict] = []
    if iso_today not in planned_isos:
        today_d = datetime.strptime(iso_today, "%Y-%m-%d").date()
        options.append(_make_option(today_d, is_unscheduled_today=True))

    for planned_date in planned_dates:
        options.append(_make_option(planned_date))

    if selected_date not in planned_isos and selected_date != iso_today:
        try:
            sel_d = datetime.strptime(selected_date, "%Y-%m-%d").date()
            options.append(_make_option(sel_d))
        except ValueError:
            pass

    return options


_TEAM1_TAGS = {"TEAM1", "TEAM 1", "TEAMA", "TEAM A"}
_TEAM2_TAGS = {"TEAM2", "TEAM 2", "TEAMB", "TEAM B"}
_TEAM_AB_TAGS = {"TEAMA", "TEAM A", "TEAMB", "TEAM B"}
_SHARED_START_TAGS = {"BOTH_START", "BOTH START", "SHARED_START", "SHARED START", "START", "TEAM_START", "COMBINED_START"}
_SHARED_END_TAGS = {"BOTH_END", "BOTH END", "SHARED_END", "SHARED END", "END", "TEAM_END", "COMBINED_END"}


def _has_two_teams(stops: Iterable[CarolsStop]) -> bool:
    for s in stops:
        ref = (s.referral or "").strip().upper()
        if ref in _TEAM1_TAGS or ref in _TEAM2_TAGS:
            return True
    return False


def _team_display_label(referral: Optional[str]) -> Optional[str]:
    ref = (referral or "").strip().upper()
    if ref in {"TEAMA", "TEAM A"}:
        return "TEAM A"
    if ref in {"TEAMB", "TEAM B"}:
        return "TEAM B"
    if ref in {"TEAM1", "TEAM 1"}:
        return "TEAM 1"
    if ref in {"TEAM2", "TEAM 2"}:
        return "TEAM 2"
    if ref in _SHARED_START_TAGS:
        return "BOTH TEAMS · START"
    if ref in _SHARED_END_TAGS:
        return "BOTH TEAMS · END"
    return None


def _partition_two_team_stops(stops: Iterable[CarolsStop]) -> dict:
    """Split a night's stops into shared_start, team1, team2, and shared_end/others."""
    team1: list[CarolsStop] = []
    team2: list[CarolsStop] = []
    explicit_start: list[CarolsStop] = []
    explicit_end: list[CarolsStop] = []
    untagged: list[CarolsStop] = []
    use_ab_labels = False

    for s in stops:
        ref = (s.referral or "").strip().upper()
        if ref in _TEAM_AB_TAGS:
            use_ab_labels = True
        if ref in _TEAM1_TAGS:
            team1.append(s)
        elif ref in _TEAM2_TAGS:
            team2.append(s)
        elif ref in _SHARED_START_TAGS:
            explicit_start.append(s)
        elif ref in _SHARED_END_TAGS:
            explicit_end.append(s)
        else:
            untagged.append(s)

    team1_sorted = sorted(team1, key=_sort_key)
    team2_sorted = sorted(team2, key=_sort_key)

    # Infer start vs end for untagged stops by comparing visit_order against team stops
    team_orders = [s.visit_order for s in (team1_sorted + team2_sorted) if s.visit_order is not None]
    min_team_order = min(team_orders) if team_orders else None
    inferred_start: list[CarolsStop] = []
    inferred_end: list[CarolsStop] = []
    for s in untagged:
        if min_team_order is not None and s.visit_order is not None and s.visit_order < min_team_order:
            inferred_start.append(s)
        else:
            inferred_end.append(s)

    shared_start = sorted(explicit_start + inferred_start, key=_sort_key)
    others = sorted(explicit_end + inferred_end, key=_sort_key)
    return {
        "shared_start": shared_start,
        "team1": team1_sorted,
        "team2": team2_sorted,
        "others": others,
        "others_target": "team1" if len(team1_sorted) >= len(team2_sorted) else "team2",
        "team1_label": "TEAM A" if use_ab_labels else "TEAM 1",
        "team2_label": "TEAM B" if use_ab_labels else "TEAM 2",
    }


@app.route("/tracker")
def tracker() -> str:  # pragma: no cover - UI entrypoint for tracker
    today_dt = _now_local()
    today_name = today_dt.strftime("%A")
    iso_today = today_dt.strftime("%Y-%m-%d")
    # If today (or an explicit date param) is the special day, render the special two-team view
    special_date = "2025-12-12"
    date_param = (request.args.get("date") or "").strip()
    if date_param:
        try:
            datetime.strptime(date_param, "%Y-%m-%d")
        except ValueError:
            date_param = ""
    force_special_window = iso_today in {"2025-12-11", "2025-12-12"}
    effective_date = special_date if force_special_window and not date_param else (date_param or iso_today)

    all_stops = data_source.get_stops()
    scheduled_dates = _build_tracker_date_options(
        all_stops,
        iso_today=iso_today,
        selected_date=effective_date,
    )
    city_labels = _city_labels_map()
    effective_date_obj = datetime.strptime(effective_date, "%Y-%m-%d").date()
    effective_day_name = effective_date_obj.strftime("%A")
    effective_date_display = effective_date_obj.strftime("%A, %b %-d")
    selected_area = city_labels.get(effective_date)
    is_today = effective_date == iso_today

    if effective_date == special_date:
        try:
            stops = [s for s in data_source.get_stops(date=effective_date) if not _is_christmas_rsvp(s)]
        except TypeError:
            stops = [s for s in data_source.get_stops(day=effective_day_name) if not _is_christmas_rsvp(s)]

        split_ctx = _partition_two_team_stops(stops)
        return render_template(
            "tracker_special.html",
            date_iso=effective_date,
            date_display=effective_date_display,
            selected_area=selected_area,
            scheduled_dates=scheduled_dates,
            today_iso=iso_today,
            is_today=is_today,
            **split_ctx,
        )

    day = request.args.get("day")
    selected_day = day or effective_day_name
    start_time = request.args.get("start_time")
    end_time = request.args.get("end_time")
    start_lat = _parse_float(request.args.get("start_lat"), 40.0)
    start_lon = _parse_float(request.args.get("start_lon"), -74.0)
    speed = _parse_float(request.args.get("speed"), 25.0)
    update_interval = int(_parse_float(request.args.get("update_interval"), 20))

    time_window = _parse_time_window(start_time, end_time)
    target_date = effective_date
    using_postgres = isinstance(data_source, PostgresDataSource)
    if using_postgres:
        stops = data_source.get_stops(date=target_date, time_window=time_window)
    else:
        stops = data_source.get_stops(date=target_date, day=selected_day, time_window=time_window)
    stops = [s for s in stops if not _is_christmas_rsvp(s)]
    if not stops and day:
        # Only honor explicit day filter when provided in query
        stops = [
            s for s in data_source.get_stops(day=selected_day, time_window=time_window)
            if not _is_christmas_rsvp(s)
        ]

    # Auto-render two-team view if any night was split into TEAM A / TEAM B or TEAM1 / TEAM2
    if (
        using_postgres
        and request.args.get("view") != "single"
        and _has_two_teams(stops)
    ):
        split_ctx = _partition_two_team_stops(stops)
        return render_template(
            "tracker_special.html",
            date_iso=target_date,
            date_display=effective_date_display,
            selected_area=selected_area,
            scheduled_dates=scheduled_dates,
            today_iso=iso_today,
            is_today=is_today,
            **split_ctx,
        )

    reference_time = today_dt
    display_stops = _annotate_stops(stops, reference_time)

    plan: Optional[RoutePlan] = None
    updates: list[dict] = []
    if stops:
        plan = simulate_route(
            stops,
            start_coordinate=Coordinate(latitude=start_lat, longitude=start_lon),
            speed_kmh=speed,
        )
        updates = list(simulate_live_updates(plan, update_interval_seconds=update_interval))[:12]

    # Compute global visited count across all scheduled/registered houses with addresses
    def is_countable_house(s: CarolsStop) -> bool:
        if _is_christmas_rsvp(s):
            return False
        ref = (getattr(s, "referral", "") or "").strip()
        if ref.endswith("-Newhope") or ref == "Newhope":
            return False
        return bool((getattr(s, "address", "") or "").strip())

    filtered_stops = [s for s in all_stops if is_countable_house(s)]
    visited_total = sum(1 for s in filtered_stops if bool(getattr(s, "address_visited", False)))
    total_houses = len(filtered_stops)
    visited_today = sum(1 for s in stops if bool(getattr(s, "address_visited", False))) if stops else 0
    total_today = len(stops) if stops else 0

    return render_template(
        "index.html",
        stops=display_stops,
        plan=plan,
        updates=updates,
        day_filter=selected_day,
        today_name=today_name,
        selected_day_name=effective_day_name,
        selected_date_display=effective_date_display,
        selected_area=selected_area,
        iso_today=target_date,
        today_iso=iso_today,
        is_today=is_today,
        scheduled_dates=scheduled_dates,
        start_time=start_time,
        end_time=end_time,
        start_lat=start_lat,
        start_lon=start_lon,
        speed=speed,
        update_interval=update_interval,
        visited_total=visited_total,
        total_houses=total_houses,
        visited_today=visited_today,
        total_today=total_today,
    )


@app.route("/tracker/special")
def tracker_special() -> str:
    """Special two-team tracker view for a specific date."""
    iso_today = _now_local().strftime("%Y-%m-%d")
    date_iso = (request.args.get("date") or iso_today).strip()
    try:
        datetime.strptime(date_iso, "%Y-%m-%d")
    except ValueError:
        date_iso = iso_today

    all_stops = data_source.get_stops()
    scheduled_dates = _build_tracker_date_options(
        all_stops,
        iso_today=iso_today,
        selected_date=date_iso,
    )
    city_labels = _city_labels_map()
    selected_obj = datetime.strptime(date_iso, "%Y-%m-%d").date()

    try:
        stops = [s for s in data_source.get_stops(date=date_iso) if not _is_christmas_rsvp(s)]
    except TypeError:
        stops = [s for s in data_source.get_stops(day=selected_obj.strftime("%A")) if not _is_christmas_rsvp(s)]

    split_ctx = _partition_two_team_stops(stops)
    return render_template(
        "tracker_special.html",
        date_iso=date_iso,
        date_display=selected_obj.strftime("%A, %b %-d"),
        selected_area=city_labels.get(date_iso),
        scheduled_dates=scheduled_dates,
        today_iso=iso_today,
        is_today=(date_iso == iso_today),
        **split_ctx,
    )


def _build_tracker_status_payload(day: Optional[str], date_iso: Optional[str]) -> dict:
    effective_day = day or _now_local().strftime("%A")
    valid_date = date_iso or None
    if valid_date:
        try:
            parsed_d = datetime.strptime(valid_date, "%Y-%m-%d").date()
            if not day:
                effective_day = parsed_d.strftime("%A")
        except ValueError:
            valid_date = None
    try:
        stops = (
            data_source.get_stops(date=valid_date, day=effective_day)
            if valid_date
            else data_source.get_stops(day=effective_day)
        )
    except TypeError:
        stops = data_source.get_stops(day=effective_day)
    stops = [s for s in stops if not _is_christmas_rsvp(s)]
    ordered = sorted(stops, key=_sort_key)
    visited_flags = [bool(s.address_visited) if s.address_visited is not None else False for s in ordered]
    try:
        current_index = next(i for i, v in enumerate(visited_flags) if not v)
    except StopIteration:
        current_index = None
    eta_map = forecast_dynamic_etas(ordered, _now_local())
    etas = [eta_map.get(i) for i in range(len(ordered))]
    visited_today = sum(1 for v in visited_flags if v)
    return {
        "day": effective_day,
        "date": valid_date,
        "order_ids": [getattr(s, "id", None) for s in ordered],
        "visit_order": [s.visit_order for s in ordered],
        "visited": visited_flags,
        "current_index": current_index,
        "count": len(ordered),
        "etas": etas,
        "visited_today": visited_today,
        "total_today": len(ordered),
    }


@app.route("/api/tracker_status")
def api_tracker_status():
    """Lightweight status for the tracker UI to decide when to move Santa.

    Returns stops in visit order with visited flags and the current (first unvisited) index.
    """
    day = request.args.get("day") or _now_local().strftime("%A")
    date_iso = request.args.get("date") or None
    return jsonify(_build_tracker_status_payload(day, date_iso))


@app.route("/api/stream/tracker")
def api_stream_tracker():
    """Server-Sent Events (SSE) stream pushing real-time tracker telemetry on stop mutations."""
    day = request.args.get("day") or _now_local().strftime("%A")
    date_iso = request.args.get("date") or None

    def generate():
        initial = _build_tracker_status_payload(day, date_iso)
        yield f"data: {json.dumps({'event': 'snapshot', 'data': initial})}\n\n"
        for raw_chunk in event_bus.subscribe(heartbeat_seconds=20.0):
            if raw_chunk.startswith(":"):
                yield raw_chunk
            else:
                fresh = _build_tracker_status_payload(day, date_iso)
                yield f"data: {json.dumps({'event': 'update', 'data': fresh})}\n\n"

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


@app.route("/")
def root():
    return redirect(url_for("home"))


@app.route("/home")
def home() -> str:  # pragma: no cover - landing page
    tiles = [
        {
            "title": "Carols Tracker",
            "description": "Follow the live route, Santa animation, and open each address in Google Maps as you move through the list.",
            "url": url_for("tracker"),
            "cta": "View tracker",
        },
        {
            "title": "Registration",
            "description": "Sign up your home for a Christmas Carols visit! Enter your street address, contact number, and prayer requests.",
            "url": url_for("registration"),
            "cta": "Register your home",
        },
        {
            "title": "Weekly Schedule",
            "description": "See every house grouped by date; search by family name to jump directly to the right night.",
            "url": url_for("schedule"),
            "cta": "Open schedule",
        },
        {
            "title": "Songs",
            "description": "Open the Christmas songbook with click-to-expand lyrics for caroling nights.",
            "url": url_for("songs"),
            "cta": "Open songs",
        },
    ]
    return render_template("home.html", tiles=tiles)


RSVP_XMAS_PREFIX = "RSVPXMAS"
_RSVP_XMAS_PATTERN = re.compile(r"^RSVPXMAS(\d+)?$", re.IGNORECASE)


def _is_christmas_rsvp(stop: CarolsStop) -> bool:
    """Return True if a row represents a Christmas Program RSVP stored in carols_schedule."""
    ref = (getattr(stop, "referral", None) or "").strip()
    return ref.upper().startswith(RSVP_XMAS_PREFIX)


def _parse_rsvp_headcount(referral: Optional[str]) -> int:
    """Extract the guest count from a referral tag like 'RSVPXMAS4' (defaults to 1)."""
    ref = (referral or "").strip()
    match = _RSVP_XMAS_PATTERN.match(ref)
    if match and match.group(1):
        try:
            count = int(match.group(1))
            if count >= 1:
                return count
        except ValueError:
            pass
    digits = re.search(r"(\d+)", ref)
    if digits:
        try:
            count = int(digits.group(1))
            if count >= 1:
                return count
        except ValueError:
            pass
    return 1


def _normalize_phone_digits(phone: Optional[str]) -> str:
    """Normalize a US phone string to 10 digits for idempotent RSVP deduplication."""
    digits = re.sub(r"\D+", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def _is_registration_entry(s: CarolsStop) -> bool:
    """Return True if a stop originated from /registration or is not yet assigned a schedule date."""
    if _is_christmas_rsvp(s):
        return False
    ref = (s.referral or "").strip()
    ref_lower = ref.lower()
    if ref.endswith("-Newhope") or ref == "Newhope":
        return True
    if "cic" in ref_lower or "carols" in ref_lower or "registration" in ref_lower:
        return True
    # Any stop without an assigned date (and with an id in Postgres) is an unscheduled registration
    if s.id is not None and not s.date:
        return True
    return False


@app.route("/registrations")
def registrations_list() -> str:
    """List submitted registrations and show whether each address has been scheduled."""
    stops = data_source.get_stops()

    def is_newhope_referral(s: CarolsStop) -> bool:
        ref = (s.referral or "").strip()
        return ref.endswith("-Newhope") or ref == "Newhope"

    def is_cic_referral(s: CarolsStop) -> bool:
        return _is_registration_entry(s) and not is_newhope_referral(s)

    regs = [s for s in stops if _is_registration_entry(s)]
    newhope_regs = [s for s in regs if is_newhope_referral(s)]
    cic_regs = [s for s in regs if is_cic_referral(s)]
    unscheduled_count = sum(1 for s in regs if not s.date)
    regs = sorted(regs, key=lambda s: (0 if not s.date else 1, (s.name or "").lower()))
    using_postgres = isinstance(data_source, PostgresDataSource)
    return render_template(
        "registrations_list.html",
        registrations=regs,
        total_count=len(regs),
        newhope_count=len(newhope_regs),
        cic_count=len(cic_regs),
        unscheduled_count=unscheduled_count,
        using_postgres=using_postgres,
    )


@app.route("/registrations/export")
def registrations_export():
    """Export registrations to CSV."""
    stops = data_source.get_stops()
    regs = [s for s in stops if _is_registration_entry(s)]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Id",
            "Name",
            "Family Members",
            "Email",
            "Address",
            "Zipcode",
            "Phone",
            "Prayer",
            "Scheduled Date",
            "Visited",
            "Invited by",
        ]
    )
    for r in regs:
        writer.writerow(
            [
                r.id or "",
                r.name or "",
                ", ".join(r.family_members) if r.family_members else "",
                getattr(r, "email_id", None) or "",
                r.address or "",
                r.zipcode or "",
                r.contact_number or "",
                r.prayer_request or "",
                r.date or "",
                "Yes" if r.address_visited else "No",
                r.referral or "",
            ]
        )
    resp = make_response(output.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=registrations.csv"
    return resp


@app.route("/api/backup/export_csv")
def backup_export_csv():
    """Export ALL rows and columns from carols_schedule so zero data is ever lost."""
    stops = data_source.get_stops()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Id",
            "Name",
            "Family Members",
            "Contact Number",
            "Email Id",
            "Prayer Request",
            "Address",
            "Zipcode",
            "Day",
            "Date",
            "Scheduled Time",
            "Visit Order",
            "Address Visited",
            "Referral",
            "Latitude",
            "Longitude",
        ]
    )
    for s in stops:
        writer.writerow(
            [
                s.id if s.id is not None else "",
                s.name or "",
                ", ".join(s.family_members) if s.family_members else "",
                s.contact_number or "",
                s.email_id or "",
                s.prayer_request or "",
                s.address or "",
                s.zipcode or "",
                s.day or "",
                s.date or "",
                s.scheduled_time or "",
                s.visit_order if s.visit_order is not None else "",
                "true" if s.address_visited else "false",
                s.referral or "church",
                s.latitude if s.latitude is not None else "",
                s.longitude if s.longitude is not None else "",
            ]
        )
    stamp = _now_local().strftime("%Y%m%d")
    resp = make_response(output.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f"attachment; filename=carols_full_backup_{stamp}.csv"
    return resp


@app.route("/api/backup/export_json")
def backup_export_json():
    """Export ALL rows and columns from carols_schedule as JSON."""
    stops = data_source.get_stops()
    payload = [
        {
            "id": s.id,
            "name": s.name,
            "family_members": s.family_members,
            "contact_number": s.contact_number,
            "email": s.email_id,
            "prayer_request": s.prayer_request,
            "address": s.address,
            "zipcode": s.zipcode,
            "day": s.day,
            "date": s.date,
            "scheduled_time": s.scheduled_time,
            "visit_order": s.visit_order,
            "address_visited": bool(s.address_visited),
            "referral": s.referral,
            "latitude": s.latitude,
            "longitude": s.longitude,
        }
        for s in stops
    ]
    return jsonify({"ok": True, "count": len(payload), "stops": payload})


CAROLS_2026_AREA_MAP: dict[str, str] = {
    "2026-12-01": "Des Plaines / Mount Prospect / Chicago",
    "2026-12-04": "Arlington Heights",
    "2026-12-05": "Buffalo Grove",
    "2026-12-06": "Mundelein",
    "2026-12-08": "Elgin",
    "2026-12-09": "Buffalo Grove",
    "2026-12-12": "Waukegan",
    "2026-12-15": "Palatine",
    "2026-12-21": "Hoffman Estates",
    "2026-12-22": "Schaumburg",
    "2026-12-23": "Spill Over",
}

# Geographic centers (lat, lon) of each 2026 Carols Area for nearest-area fallback matching
_AREA_CENTERS_2026: list[tuple[str, str, float, float]] = [
    ("2026-12-01", "Des Plaines / Mount Prospect / Chicago", 42.0664, -87.9373),
    ("BG", "Buffalo Grove", 42.1663, -87.9631),
    ("2026-12-04", "Arlington Heights", 42.0884, -87.9806),
    ("MUNDELEIN", "Mundelein", 42.2280, -88.0150),
    ("2026-12-08", "Elgin", 42.0354, -88.2826),
    ("WAUKEGAN", "Waukegan", 42.3703, -87.9020),
    ("2026-12-15", "Palatine", 42.1103, -88.0342),
    ("2026-12-21", "Hoffman Estates", 42.0630, -88.1227),
    ("2026-12-22", "Schaumburg", 42.0334, -88.0834),
]

MAX_PROXIMITY_MILES = 30.0

# Map exact Chicagoland cities (lowercase) to an area key or ISO date
_CITY_TO_2026_TARGET: dict[str, str] = {
    # Des Plaines / Mount Prospect / Chicago (Tue Dec 1)
    "mount prospect": "2026-12-01",
    "mt prospect": "2026-12-01",
    "mt. prospect": "2026-12-01",
    "des plaines": "2026-12-01",
    "prospect heights": "2026-12-01",
    "park ridge": "2026-12-01",
    "niles": "2026-12-01",
    "glenview": "2026-12-01",
    "morton grove": "2026-12-01",
    "skokie": "2026-12-01",
    "evanston": "2026-12-01",
    "northbrook": "2026-12-01",
    "chicago": "2026-12-01",
    # Buffalo Grove (2 nights: Sat Dec 5, Wed Dec 9)
    "buffalo grove": "BG",
    "wheeling": "BG",
    "riverwoods": "BG",
    # Arlington Heights (Fri Dec 4)
    "arlington heights": "2026-12-04",
    "elk grove village": "2026-12-04",
    "elk grove": "2026-12-04",
    "itasca": "2026-12-04",
    "wood dale": "2026-12-04",
    "bensenville": "2026-12-04",
    # Elgin (Tue Dec 8)
    "elgin": "2026-12-08",
    "south elgin": "2026-12-08",
    "bartlett": "2026-12-08",
    "east dundee": "2026-12-08",
    "west dundee": "2026-12-08",
    "carpentersville": "2026-12-08",
    "algonquin": "2026-12-08",
    "lake in the hills": "2026-12-08",
    "huntley": "2026-12-08",
    "pingree grove": "2026-12-08",
    "gilberts": "2026-12-08",
    "hampshire": "2026-12-08",
    "st. charles": "2026-12-08",
    "st charles": "2026-12-08",
    "saint charles": "2026-12-08",
    "geneva": "2026-12-08",
    "batavia": "2026-12-08",
    # Schaumburg (Tue Dec 22)
    "schaumburg": "2026-12-22",
    "roselle": "2026-12-22",
    "bloomingdale": "2026-12-22",
    "medinah": "2026-12-22",
    "hanover park": "2026-12-22",
    "glendale heights": "2026-12-22",
    "carol stream": "2026-12-22",
    "addison": "2026-12-22",
    "elmhurst": "2026-12-22",
    "lombard": "2026-12-22",
    "glen ellyn": "2026-12-22",
    "wheaton": "2026-12-22",
    "winfield": "2026-12-22",
    "warrenville": "2026-12-22",
    "naperville": "2026-12-22",
    "aurora": "2026-12-22",
    "north aurora": "2026-12-22",
    "lisle": "2026-12-22",
    "downers grove": "2026-12-22",
    "bolingbrook": "2026-12-22",
    # Palatine (Tue Dec 15)
    "palatine": "2026-12-15",
    "rolling meadows": "2026-12-15",
    "inverness": "2026-12-15",
    "barrington": "2026-12-15",
    "south barrington": "2026-12-15",
    "north barrington": "2026-12-15",
    "lake barrington": "2026-12-15",
    "deer park": "2026-12-15",
    # Mundelein / Hawthorn Woods / Vernon Hills (3 nights: Sun Dec 6, Sat Dec 12, Wed Dec 16)
    "hawthorn woods": "MUNDELEIN",
    "vernon hills": "MUNDELEIN",
    "lake zurich": "MUNDELEIN",
    "long grove": "MUNDELEIN",
    "kildeer": "MUNDELEIN",
    "mundelein": "MUNDELEIN",
    "libertyville": "MUNDELEIN",
    "lincolnshire": "MUNDELEIN",
    "deerfield": "MUNDELEIN",
    "highland park": "MUNDELEIN",
    "lake forest": "MUNDELEIN",
    "lake bluff": "MUNDELEIN",
    "wauconda": "MUNDELEIN",
    "island lake": "MUNDELEIN",
    "cary": "MUNDELEIN",
    "crystal lake": "MUNDELEIN",
    # Vertical Church (Waukegan / Gurnee) (2 nights: Fri Dec 11, Sun Dec 13)
    "gurnee": "WAUKEGAN",
    "grayslake": "WAUKEGAN",
    "hainesville": "WAUKEGAN",
    "round lake": "WAUKEGAN",
    "round lake beach": "WAUKEGAN",
    "round lake park": "WAUKEGAN",
    "round lake heights": "WAUKEGAN",
    "waukegan": "WAUKEGAN",
    "park city": "WAUKEGAN",
    "north chicago": "WAUKEGAN",
    "wadsworth": "WAUKEGAN",
    "lindenhurst": "WAUKEGAN",
    "lake villa": "WAUKEGAN",
    "antioch": "WAUKEGAN",
    "fox lake": "WAUKEGAN",
    "zion": "WAUKEGAN",
    "beach park": "WAUKEGAN",
    # Hoffman Estates (Mon Dec 21)
    "hoffman estates": "2026-12-21",
    "streamwood": "2026-12-21",
}

_ZIP_TO_2026_TARGET: dict[str, str] = {
    "60089": "BG",
    "60090": "BG",
    "60056": "2026-12-01",
    "60016": "2026-12-01",
    "60018": "2026-12-01",
    "60070": "2026-12-01",
    "60068": "2026-12-01",
    "60714": "2026-12-01",
    "60025": "2026-12-01",
    "60026": "2026-12-01",
    "60076": "2026-12-01",
    "60062": "2026-12-01",
    "60656": "2026-12-01",
    "60004": "2026-12-04",
    "60005": "2026-12-04",
    "60008": "2026-12-15",
    "60007": "2026-12-04",
    "60143": "2026-12-04",
    "60191": "2026-12-04",
    "60120": "2026-12-08",
    "60123": "2026-12-08",
    "60124": "2026-12-08",
    "60177": "2026-12-08",
    "60103": "2026-12-08",
    "60118": "2026-12-08",
    "60110": "2026-12-08",
    "60102": "2026-12-08",
    "60156": "2026-12-08",
    "60142": "2026-12-08",
    "60140": "2026-12-08",
    "60174": "2026-12-08",
    "60134": "2026-12-08",
    "60173": "2026-12-22",
    "60193": "2026-12-22",
    "60194": "2026-12-22",
    "60195": "2026-12-22",
    "60172": "2026-12-22",
    "60108": "2026-12-22",
    "60133": "2026-12-22",
    "60139": "2026-12-22",
    "60188": "2026-12-22",
    "60101": "2026-12-22",
    "60148": "2026-12-22",
    "60540": "2026-12-22",
    "60504": "2026-12-22",
    "60505": "2026-12-22",
    "60067": "2026-12-15",
    "60074": "2026-12-15",
    "60010": "2026-12-15",
    "60047": "MUNDELEIN",
    "60061": "MUNDELEIN",
    "60060": "MUNDELEIN",
    "60048": "MUNDELEIN",
    "60069": "MUNDELEIN",
    "60015": "MUNDELEIN",
    "60084": "MUNDELEIN",
    "60013": "MUNDELEIN",
    "60031": "WAUKEGAN",
    "60030": "WAUKEGAN",
    "60073": "WAUKEGAN",
    "60085": "WAUKEGAN",
    "60087": "WAUKEGAN",
    "60046": "WAUKEGAN",
    "60002": "WAUKEGAN",
    "60020": "WAUKEGAN",
    "60099": "WAUKEGAN",
    "60169": "2026-12-21",
    "60192": "2026-12-21",
    "60107": "2026-12-21",
}


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_miles = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * earth_radius_miles * math.asin(math.sqrt(a))


def _ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _geocode_us_address(
    street: Optional[str],
    city: Optional[str],
    state: Optional[str],
    zipcode: Optional[str],
) -> Optional[tuple[float, float]]:
    """Geocode a US address to (latitude, longitude) using US Census Geocoder with Nominatim fallback."""
    ctx = _ssl_context()
    full_line = ", ".join([p.strip() for p in [street or "", city or "", state or "IL", zipcode or ""] if p and p.strip()])

    # 1. Try official US Census street-level geocoder (free, no key, rooftop accuracy)
    if street and (city or zipcode):
        try:
            census_url = (
                "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?"
                + urllib.parse.urlencode(
                    {
                        "address": full_line,
                        "benchmark": "Public_AR_Current",
                        "format": "json",
                    }
                )
            )
            req = urllib.request.Request(census_url, headers={"User-Agent": "CICCarolsTracker/1.0"})
            with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                matches = payload.get("result", {}).get("addressMatches", [])
                if matches:
                    coords = matches[0].get("coordinates", {})
                    if "y" in coords and "x" in coords:
                        return float(coords["y"]), float(coords["x"])
        except Exception:
            pass

    # 2. Fallback to OpenStreetMap Nominatim (full address first; only fall back to city/zip if present — never bare state)
    nom_queries: list[str] = []
    if full_line and (street or city or zipcode):
        nom_queries.append(full_line)
    if city or zipcode:
        city_query = ", ".join([p.strip() for p in [city or "", state or "IL", zipcode or ""] if p and p.strip()])
        if city_query and city_query not in nom_queries:
            nom_queries.append(city_query)
    for query in nom_queries:
        if not query:
            continue
        try:
            nom_url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
                {
                    "q": query,
                    "format": "json",
                    "limit": 1,
                    "countrycodes": "us",
                }
            )
            req = urllib.request.Request(nom_url, headers={"User-Agent": "CICCarolsTracker/1.0"})
            with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
                if rows:
                    return float(rows[0]["lat"]), float(rows[0]["lon"])
        except Exception:
            continue

    return None


def _resolve_buffalo_grove_date() -> str:
    """Place Buffalo Grove homes across Sat Dec 5 (20) and Wed Dec 9."""
    try:
        if len(data_source.get_stops(date="2026-12-05")) < 20:
            return "2026-12-05"
        return "2026-12-09"
    except Exception:
        return "2026-12-05"


def _resolve_mundelein_date() -> str:
    """Place Mundelein / Hawthorn Woods / Vernon Hills homes on Sun Dec 6 (10) or Spill Over (Wed Dec 23)."""
    try:
        if len(data_source.get_stops(date="2026-12-06")) < 10:
            return "2026-12-06"
        return "2026-12-23"
    except Exception:
        return "2026-12-06"


def _resolve_waukegan_date() -> str:
    """Place Vertical Church (Waukegan / Gurnee) homes on Sat Dec 12 or Spill Over (Wed Dec 23)."""
    try:
        if len(data_source.get_stops(date="2026-12-12")) < 15:
            return "2026-12-12"
        return "2026-12-23"
    except Exception:
        return "2026-12-12"


def _auto_assign_carols_date_with_coords(
    city: Optional[str],
    zipcode: Optional[str],
    preferred_date: Optional[str] = None,
    street: Optional[str] = None,
    state: Optional[str] = "IL",
) -> tuple[Optional[str], Optional[str], Optional[float], Optional[tuple[float, float]]]:
    """Return (date_iso, weekday_name, proximity_miles, geocoded_coords)."""
    if preferred_date:
        try:
            d = datetime.strptime(preferred_date.strip(), "%Y-%m-%d").date()
            return preferred_date.strip(), d.strftime("%A"), None, None
        except ValueError:
            pass

    target: Optional[str] = None
    proximity_miles: Optional[float] = None
    geocoded_coords: Optional[tuple[float, float]] = None
    if city:
        norm_city = re.sub(r"\s+", " ", city.strip().lower())
        target = _CITY_TO_2026_TARGET.get(norm_city)
    if not target and zipcode:
        zip5 = re.sub(r"\D+", "", zipcode)[:5]
        if len(zip5) == 5:
            target = _ZIP_TO_2026_TARGET.get(zip5)

    # Layer 2: Live geocoding + nearest-area distance fallback for neighboring/unlisted towns
    if not target and (city or zipcode or street):
        coords = _geocode_us_address(street=street, city=city, state=state, zipcode=zipcode)
        if coords is not None:
            geocoded_coords = coords
            lat, lon = coords
            ranked = sorted(
                (_haversine_miles(lat, lon, area_lat, area_lon), area_key)
                for area_key, _area_name, area_lat, area_lon in _AREA_CENTERS_2026
            )
            best_dist, best_key = ranked[0]
            if best_dist <= MAX_PROXIMITY_MILES:
                target = best_key
                proximity_miles = round(best_dist, 1)

    if target == "BG":
        target = _resolve_buffalo_grove_date()
    elif target == "MUNDELEIN":
        target = _resolve_mundelein_date()
    elif target == "WAUKEGAN":
        target = _resolve_waukegan_date()

    if target:
        d = datetime.strptime(target, "%Y-%m-%d").date()
        return target, d.strftime("%A"), proximity_miles, geocoded_coords
    return None, None, None, geocoded_coords


def _auto_assign_carols_date(
    city: Optional[str],
    zipcode: Optional[str],
    preferred_date: Optional[str] = None,
    street: Optional[str] = None,
    state: Optional[str] = "IL",
) -> tuple[Optional[str], Optional[str], Optional[float]]:
    """Return (date_iso, weekday_name, proximity_miles)."""
    d_iso, d_name, prox, _coords = _auto_assign_carols_date_with_coords(
        city=city,
        zipcode=zipcode,
        preferred_date=preferred_date,
        street=street,
        state=state,
    )
    return d_iso, d_name, prox


def _async_geocode_stop(
    item_id: Optional[int],
    street: Optional[str],
    city: Optional[str],
    state: Optional[str],
    zipcode: Optional[str],
) -> None:
    """Geocode newly added stop in a background daemon thread so form responses stay instant."""
    if not isinstance(item_id, int) or type(data_source) is not PostgresDataSource:
        return
    pg_ref = data_source

    def _worker() -> None:
        try:
            coords = _geocode_us_address(street=street, city=city, state=state, zipcode=zipcode)
            if coords is not None:
                pg_ref.update_stop_by_id(item_id, {"latitude": coords[0], "longitude": coords[1]})
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _ensure_stops_geocoded(stops: list[CarolsStop], max_lookups: int = 18) -> list[CarolsStop]:
    """Ensure stops have cached (latitude, longitude) before running spatial route optimization."""
    if not isinstance(data_source, PostgresDataSource):
        return stops
    result: list[CarolsStop] = []
    lookups = 0
    for stop in stops:
        if stop.latitude is not None and stop.longitude is not None:
            result.append(stop)
            continue
        if lookups < max_lookups and stop.address:
            lookups += 1
            street, city, state = _split_address_components(stop.address)
            coords = _geocode_us_address(
                street=street,
                city=city,
                state=state or "IL",
                zipcode=stop.zipcode,
            )
            if coords is not None:
                lat, lon = coords
                if stop.id is not None:
                    try:
                        data_source.update_stop_by_id(stop.id, {"latitude": lat, "longitude": lon})
                    except Exception:
                        pass
                result.append(replace(stop, latitude=lat, longitude=lon))
                continue
        result.append(stop)
    return result


def _season_year() -> int:
    raw = (os.getenv("CAROLS_YEAR") or "").strip()
    if raw.isdigit():
        return int(raw)
    return _now_local().year


def _build_planned_dates(extra_iso_dates: Optional[Iterable[str]] = None) -> list[date]:
    """Build Carols schedule dates for the current season year plus any dates stored in DB."""
    year = _season_year()
    allowed = {1, 2, 4, 5}  # Tuesday(1), Wednesday(2), Friday(4), Saturday(5)
    result_set: set[date] = set()

    if year == 2025:
        start = date(2025, 12, 3)
        end = date(2025, 12, 22)
        current = start
        while current <= end:
            if current.weekday() in allowed:
                result_set.add(current)
            current += timedelta(days=1)
        result_set.add(date(2025, 12, 18))
        result_set.discard(date(2025, 12, 19))
        result_set.discard(date(2025, 12, 20))
        result_set.add(date(2025, 12, 21))
        result_set.add(date(2025, 12, 22))
    elif year == 2026:
        # Finish Carols by Thu Dec 17 ahead of the Dec 18 Christmas Program
        for iso_key in CAROLS_2026_AREA_MAP:
            result_set.add(date.fromisoformat(iso_key))
    else:
        start = date(year, 12, 1)
        end = date(year, 12, 17)
        current = start
        while current <= end:
            if current.weekday() in allowed:
                result_set.add(current)
            current += timedelta(days=1)

    if extra_iso_dates:
        for iso_val in extra_iso_dates:
            if not iso_val:
                continue
            try:
                parsed = datetime.strptime(iso_val.strip(), "%Y-%m-%d").date()
                result_set.add(parsed)
            except ValueError:
                continue

    return sorted(result_set)


def _build_schedule_blocks() -> tuple[list[dict], bool, int, int]:
    """Build schedule tile blocks for /schedule and /schedule/export."""
    all_stops = data_source.get_stops()
    rsvp_stops = [s for s in all_stops if _is_christmas_rsvp(s)]
    non_rsvp_stops = [s for s in all_stops if not _is_christmas_rsvp(s)]
    db_dates = [s.date for s in non_rsvp_stops if s.date]
    dates = _build_planned_dates(extra_iso_dates=db_dates)
    reference_time = _now_local()
    season_year = _season_year()

    # Area labels by date (2026 planned schedule + 2025 historical dates)
    city_labels = _city_labels_map()
    santa_map = {
        "2025-12-03": "DPS",
        "2025-12-05": "Siva",
        "2025-12-06": "Sindu",
        "2025-12-09": "Siva",
        "2025-12-10": "Pandi",
        "2025-12-12": "Siva, Sree",
        "2025-12-13": "Pandi, Benny",
        "2025-12-16": "Siva",
        "2025-12-17": "Siva, Sree",
        "2025-12-18": "Pandi, DPS",
        "2026-12-01": "Siva",
        "2026-12-04": "Sinduja",
        "2026-12-05": "Siva",
        "2026-12-06": "Sree",
        "2026-12-08": "Pandi",
        "2026-12-09": "Praveen",
        "2026-12-12": "Pandi",
    }
    schedule_blocks = []
    for planned_date in dates:
        day_name = planned_date.strftime("%A")
        iso_date = planned_date.strftime("%Y-%m-%d")
        try:
            stops = [s for s in data_source.get_stops(date=iso_date) if not _is_christmas_rsvp(s)]
        except TypeError:
            stops = [s for s in data_source.get_stops(day=day_name) if not _is_christmas_rsvp(s)]
        annotated = _annotate_stops(stops, reference_time)
        santa_name = santa_map.get(iso_date) or "TBD"
        schedule_blocks.append(
            {
                "id": iso_date,
                "display": planned_date.strftime("%a, %b %-d"),
                "full_display": planned_date.strftime("%A, %b %-d"),
                "day": day_name,
                "date": iso_date,
                "city": city_labels.get(iso_date),
                "guitar": None,
                "percussion": None,
                "santa": santa_name,
                "count": len(annotated),
                "stops": annotated,
            }
        )
    using_postgres = isinstance(data_source, PostgresDataSource)
    unscheduled_stops = (
        [s for s in non_rsvp_stops if not s.date and (s.address or "").strip()]
        if using_postgres
        else []
    )
    if unscheduled_stops:
        annotated_unscheduled = _annotate_stops(unscheduled_stops, reference_time)
        schedule_blocks.append(
            {
                "id": "unassigned",
                "display": "Needs Review",
                "full_display": "Pending Area Assignment",
                "day": "TBD",
                "date": "unassigned",
                "city": "Outside 30 mi / Custom",
                "guitar": None,
                "percussion": None,
                "santa": None,
                "count": len(annotated_unscheduled),
                "stops": annotated_unscheduled,
                "is_unscheduled": True,
            }
        )

    rsvp_entries = [
        {
            "stop": s,
            "attendees": _parse_rsvp_headcount(s.referral),
        }
        for s in sorted(rsvp_stops, key=lambda x: (-(x.id or 0), (x.name or "").lower()))
    ]
    rsvp_total_people = sum(item["attendees"] for item in rsvp_entries)
    schedule_blocks.append(
        {
            "id": "christmas-rsvp",
            "display": "Christmas Celebration",
            "full_display": "Christmas Celebration 2026 — RSVPs",
            "day": "RSVP",
            "date": "christmas-rsvp",
            "city": "New Hope Indian Church",
            "venue_address": "1401 S Lake St, Mundelein, IL 60060",
            "guitar": None,
            "percussion": None,
            "santa": None,
            "count": len(rsvp_entries),
            "total_people": rsvp_total_people,
            "stops": [],
            "rsvp_entries": rsvp_entries,
            "is_rsvp": True,
            "is_unscheduled": True,
        }
    )
    return schedule_blocks, using_postgres, season_year, len(unscheduled_stops)


def _format_stop_address(stop: CarolsStop) -> str:
    addr = (stop.address or "").strip()
    zc = (stop.zipcode or "").strip()
    if zc and zc not in addr:
        return f"{addr} {zc}".strip() if addr else zc
    return addr


def _format_tile_title(block: dict) -> str:
    base = block.get("full_display") or block.get("display") or block.get("date") or ""
    city = (block.get("city") or "").strip()
    count = int(block.get("count") or 0)
    house_label = "house" if count == 1 else "houses"
    parts = [base]
    if city:
        parts.append(city)
    title = " · ".join(p for p in parts if p)
    title = f"{title} ({count} {house_label})"
    santa = (block.get("santa") or "").strip()
    if santa:
        title = f"{title} · Santa: {santa}"
    return title


@app.route("/schedule")
def schedule() -> str:  # pragma: no cover - UI entrypoint
    schedule_blocks, using_postgres, season_year, unscheduled_count = _build_schedule_blocks()
    return render_template(
        "schedule.html",
        schedule_blocks=schedule_blocks,
        using_postgres=using_postgres,
        season_year=season_year,
        unscheduled_count=unscheduled_count,
    )


def _excel_sheet_name(block: dict, used_names: set[str]) -> str:
    """Return a clean, unique Excel worksheet title (max 31 chars, no illegal characters)."""
    if block.get("is_rsvp"):
        base = "Christmas RSVPs"
    elif block.get("date") == "unassigned":
        base = "Needs Review"
    else:
        iso = (block.get("date") or "").strip()
        short_date = ""
        if iso:
            try:
                short_date = date.fromisoformat(iso).strftime("%b %-d")
            except ValueError:
                short_date = iso
        city = (block.get("city") or "").strip()
        primary_area = city.split("/")[0].strip() if city else ""
        base = f"{short_date} - {primary_area}" if (short_date and primary_area) else (short_date or primary_area or "Schedule")

    # Strip Excel-forbidden characters: \ / * ? : [ ]
    cleaned = re.sub(r"[\\/*?:\[\]]+", "", base).strip() or "Sheet"
    candidate = cleaned[:31].rstrip()
    suffix = 2
    while candidate.lower() in used_names:
        tag = f" ({suffix})"
        candidate = f"{cleaned[: 31 - len(tag)].rstrip()}{tag}"
        suffix += 1
    used_names.add(candidate.lower())
    return candidate


def _build_schedule_xlsx(schedule_blocks: list[dict], season_year: int) -> bytes:
    """Build a styled multi-sheet Excel (.xlsx) workbook with a Summary sheet + one sheet per tile."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    summary_ws = wb.active
    summary_ws.title = "Summary"

    # Shared festive styling palette
    green_banner_fill = PatternFill("solid", fgColor="0D4A35")
    red_banner_fill = PatternFill("solid", fgColor="991B1B")
    header_fill = PatternFill("solid", fgColor="1E293B")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    visited_fill = PatternFill("solid", fgColor="DCFCE7")
    total_fill = PatternFill("solid", fgColor="FEF3C7")

    banner_font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    link_font = Font(name="Calibri", size=10, color="1D4ED8", underline="single")

    thin_side = Side(border_style="thin", color="CBD5E1")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    def _auto_fit(ws, min_width: int = 8, max_width: int = 48) -> None:
        for col_idx in range(1, ws.max_column + 1):
            col_letter = get_column_letter(col_idx)
            longest = min_width
            for row_idx in range(2, ws.max_row + 1):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is None:
                    continue
                text = str(val)
                if text.startswith("="):
                    continue
                longest = max(longest, min(max_width, len(text) + 3))
            ws.column_dimensions[col_letter].width = longest

    used_names: set[str] = {"summary"}
    carols_blocks = [b for b in schedule_blocks if not b.get("is_rsvp")]
    rsvp_blocks = [b for b in schedule_blocks if b.get("is_rsvp")]

    # Pre-assign unique sheet names for every tile so Summary can hyperlink directly to each tab
    sheet_name_by_id: dict[str, str] = {}
    for block in carols_blocks + rsvp_blocks:
        key = str(block.get("id") or block.get("date") or id(block))
        sheet_name_by_id[key] = _excel_sheet_name(block, used_names)

    # --- 1. Summary Sheet ---
    summary_ws.merge_cells("A1:G1")
    summary_ws["A1"] = f"CIC Carols {season_year} — Schedule Summary (All Tiles)"
    summary_ws["A1"].font = banner_font
    summary_ws["A1"].fill = green_banner_fill
    summary_ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    summary_ws.row_dimensions[1].height = 28

    summary_headers = ["Date", "Day", "Area", "Santa", "Houses", "Visited", "Remaining"]
    for col_idx, label in enumerate(summary_headers, 1):
        cell = summary_ws.cell(row=2, column=col_idx, value=label)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center" if col_idx >= 5 else "left", vertical="center")
        cell.border = cell_border
    summary_ws.row_dimensions[2].height = 22
    summary_ws.freeze_panes = "A3"

    first_data_row = 3
    row_cursor = first_data_row
    for idx, block in enumerate(carols_blocks):
        key = str(block.get("id") or block.get("date") or id(block))
        tab_name = sheet_name_by_id[key]
        stops = block.get("stops") or []
        total_houses = len(stops)
        visited_houses = sum(1 for entry in stops if bool(entry.stop.address_visited))
        remaining_houses = total_houses - visited_houses

        vals = [
            block.get("display") or block.get("date") or "",
            block.get("day") or "",
            block.get("city") or "",
            block.get("santa") or "",
            total_houses,
            visited_houses,
            remaining_houses,
        ]
        row_fill = zebra_fill if idx % 2 == 1 else None
        for col_idx, val in enumerate(vals, 1):
            c = summary_ws.cell(row=row_cursor, column=col_idx, value=val)
            c.font = link_font if col_idx == 1 else body_font
            c.border = cell_border
            c.alignment = Alignment(horizontal="center" if col_idx >= 5 else "left", vertical="center")
            if row_fill is not None:
                c.fill = row_fill
            if col_idx == 1:
                escaped_tab = tab_name.replace("'", "''")
                c.hyperlink = f"#'{escaped_tab}'!A1"
        row_cursor += 1

    last_data_row = row_cursor - 1
    if last_data_row >= first_data_row:
        summary_ws.cell(row=row_cursor, column=1, value="TOTAL")
        summary_ws.cell(row=row_cursor, column=5, value=f"=SUM(E{first_data_row}:E{last_data_row})")
        summary_ws.cell(row=row_cursor, column=6, value=f"=SUM(F{first_data_row}:F{last_data_row})")
        summary_ws.cell(row=row_cursor, column=7, value=f"=SUM(G{first_data_row}:G{last_data_row})")
        for col_idx in range(1, 8):
            c = summary_ws.cell(row=row_cursor, column=col_idx)
            c.font = bold_font
            c.fill = total_fill
            c.border = cell_border
            c.alignment = Alignment(horizontal="center" if col_idx >= 5 else "left", vertical="center")
        row_cursor += 2

    if rsvp_blocks:
        rsvp_block = rsvp_blocks[0]
        rsvp_key = str(rsvp_block.get("id") or rsvp_block.get("date") or id(rsvp_block))
        rsvp_tab = sheet_name_by_id[rsvp_key]
        rsvp_cell = summary_ws.cell(row=row_cursor, column=1, value="Christmas Celebration RSVPs")
        rsvp_cell.font = link_font
        rsvp_cell.hyperlink = f"#'{rsvp_tab.replace(chr(39), chr(39)*2)}'!A1"
        summary_ws.cell(row=row_cursor, column=3, value=rsvp_block.get("venue_address") or rsvp_block.get("city") or "").font = body_font
        summary_ws.cell(row=row_cursor, column=5, value=int(rsvp_block.get("count") or 0)).font = bold_font
        summary_ws.cell(row=row_cursor, column=6, value=f"{int(rsvp_block.get('total_people') or 0)} guests").font = bold_font

    _auto_fit(summary_ws, min_width=11, max_width=40)

    # --- 2. Individual Sheets for Every Carols Night Tile ---
    stop_headers = ["#", "Name", "Address", "Phone", "Email", "Visited", "Notes / Prayer", "Google Maps"]
    for block in carols_blocks:
        key = str(block.get("id") or block.get("date") or id(block))
        ws = wb.create_sheet(title=sheet_name_by_id[key])

        ws.merge_cells("A1:H1")
        ws["A1"] = _format_tile_title(block)
        ws["A1"].font = banner_font
        ws["A1"].fill = green_banner_fill
        ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 26

        for col_idx, label in enumerate(stop_headers, 1):
            c = ws.cell(row=2, column=col_idx, value=label)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center" if col_idx in (1, 6, 8) else "left", vertical="center")
            c.border = cell_border
        ws.row_dimensions[2].height = 22
        ws.freeze_panes = "A3"

        stops = block.get("stops") or []
        if not stops:
            ws.merge_cells("A3:H3")
            empty_cell = ws["A3"]
            empty_cell.value = "No houses scheduled yet"
            empty_cell.font = Font(name="Calibri", size=10, italic=True, color="64748B")
            empty_cell.alignment = Alignment(horizontal="center", vertical="center")
        else:
            for pos, entry in enumerate(stops, 1):
                stop = entry.stop
                addr = _format_stop_address(stop)
                is_visited = bool(stop.address_visited)
                row_num = pos + 2
                maps_url = (
                    "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote_plus(addr)
                    if addr
                    else ""
                )
                team_tag = _team_display_label(stop.referral)
                note_raw = (stop.prayer_request or "").strip()
                notes_display = (
                    f"{team_tag} · {note_raw}"
                    if (team_tag and note_raw)
                    else (team_tag or note_raw)
                )
                row_vals = [
                    pos,
                    stop.name or "",
                    addr,
                    (stop.contact_number or "").strip(),
                    (getattr(stop, "email_id", None) or "").strip(),
                    "Yes" if is_visited else "Pending",
                    notes_display,
                    "Open Map" if maps_url else "",
                ]
                fill = visited_fill if is_visited else (zebra_fill if pos % 2 == 0 else None)
                for col_idx, val in enumerate(row_vals, 1):
                    c = ws.cell(row=row_num, column=col_idx, value=val)
                    c.font = link_font if (col_idx == 8 and maps_url) else body_font
                    c.border = cell_border
                    c.alignment = Alignment(
                        horizontal="center" if col_idx in (1, 6, 8) else "left",
                        vertical="center",
                        wrap_text=(col_idx in (3, 7)),
                    )
                    if fill is not None:
                        c.fill = fill
                    if col_idx == 8 and maps_url:
                        c.hyperlink = maps_url

        _auto_fit(ws, min_width=10, max_width=46)
        ws.column_dimensions["A"].width = 6
        ws.column_dimensions["F"].width = 11
        ws.column_dimensions["H"].width = 13

    # --- 3. Christmas Celebration RSVPs Sheet ---
    for rsvp_block in rsvp_blocks:
        key = str(rsvp_block.get("id") or rsvp_block.get("date") or id(rsvp_block))
        ws = wb.create_sheet(title=sheet_name_by_id[key])
        entries = rsvp_block.get("rsvp_entries") or []
        total_people = int(rsvp_block.get("total_people") or 0)

        ws.merge_cells("A1:F1")
        ws["A1"] = f"Christmas Celebration {season_year} — RSVPs ({len(entries)} RSVPs · {total_people} guests)"
        ws["A1"].font = banner_font
        ws["A1"].fill = red_banner_fill
        ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 26

        rsvp_headers = ["#", "Name", "Guests", "Phone", "Email", "RSVP Tag"]
        for col_idx, label in enumerate(rsvp_headers, 1):
            c = ws.cell(row=2, column=col_idx, value=label)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center" if col_idx in (1, 3) else "left", vertical="center")
            c.border = cell_border
        ws.row_dimensions[2].height = 22
        ws.freeze_panes = "A3"

        if not entries:
            ws.merge_cells("A3:F3")
            ws["A3"] = "No RSVPs yet"
            ws["A3"].font = Font(name="Calibri", size=10, italic=True, color="64748B")
            ws["A3"].alignment = Alignment(horizontal="center", vertical="center")
        else:
            for pos, item in enumerate(entries, 1):
                stop = item["stop"]
                attendees = int(item.get("attendees") or 1)
                row_num = pos + 2
                vals = [
                    pos,
                    stop.name or "",
                    attendees,
                    (stop.contact_number or "").strip(),
                    (getattr(stop, "email_id", None) or "").strip(),
                    (stop.referral or "").strip(),
                ]
                fill = zebra_fill if pos % 2 == 0 else None
                for col_idx, val in enumerate(vals, 1):
                    c = ws.cell(row=row_num, column=col_idx, value=val)
                    c.font = body_font
                    c.border = cell_border
                    c.alignment = Alignment(horizontal="center" if col_idx in (1, 3) else "left", vertical="center")
                    if fill is not None:
                        c.fill = fill
            total_row = len(entries) + 3
            ws.cell(row=total_row, column=1, value="TOTAL")
            ws.cell(row=total_row, column=3, value=f"=SUM(C3:C{total_row - 1})")
            for col_idx in range(1, 7):
                c = ws.cell(row=total_row, column=col_idx)
                c.font = bold_font
                c.fill = total_fill
                c.border = cell_border
                c.alignment = Alignment(horizontal="center" if col_idx in (1, 3) else "left", vertical="center")

        _auto_fit(ws, min_width=10, max_width=40)
        ws.column_dimensions["A"].width = 6

    stream = io.BytesIO()
    wb.save(stream)
    return stream.getvalue()


@app.route("/schedule/export")
def export_schedule() -> Response:
    """Export schedule tiles with each tile's title followed by its addresses below (TXT, CSV, or multi-sheet XLSX)."""
    schedule_blocks, _using_postgres, season_year, _unscheduled_count = _build_schedule_blocks()
    fmt = (request.args.get("format") or "txt").strip().lower()
    date_filter = (request.args.get("date") or "").strip()

    if fmt in ("xlsx", "excel"):
        xlsx_blocks = (
            [b for b in schedule_blocks if b.get("date") == date_filter]
            if date_filter
            else schedule_blocks
        )
        file_suffix = date_filter if date_filter else str(season_year)
        xlsx_bytes = _build_schedule_xlsx(xlsx_blocks, season_year)
        return Response(
            xlsx_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="cic_carols_schedule_{file_suffix}.xlsx"'
            },
        )

    export_blocks = [b for b in schedule_blocks if not b.get("is_rsvp")]
    if date_filter:
        export_blocks = [b for b in export_blocks if b.get("date") == date_filter]

    file_suffix = date_filter if date_filter else str(season_year)

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        for idx, block in enumerate(export_blocks):
            if idx > 0:
                writer.writerow([])
            writer.writerow([_format_tile_title(block), "", "", ""])
            writer.writerow(["#", "Name", "Address", "Notes"])
            stops = block.get("stops") or []
            if not stops:
                writer.writerow(["", "No houses scheduled yet", "", ""])
            else:
                for pos, entry in enumerate(stops, 1):
                    stop = entry.stop
                    team_tag = _team_display_label(stop.referral)
                    note_raw = (stop.prayer_request or "").strip()
                    notes_display = (
                        f"{team_tag} · {note_raw}"
                        if (team_tag and note_raw)
                        else (team_tag or note_raw)
                    )
                    writer.writerow(
                        [
                            str(pos),
                            stop.name or "",
                            _format_stop_address(stop),
                            notes_display,
                        ]
                    )
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="cic_carols_schedule_{file_suffix}.csv"'
            },
        )

    lines: list[str] = [f"CIC Carols {season_year} Schedule", ""]
    for block in export_blocks:
        title = _format_tile_title(block)
        lines.append("=" * max(40, len(title)))
        lines.append(title)
        lines.append("=" * max(40, len(title)))
        stops = block.get("stops") or []
        if not stops:
            lines.append("  (No houses scheduled yet)")
        else:
            for pos, entry in enumerate(stops, 1):
                stop = entry.stop
                addr = _format_stop_address(stop) or "Address TBD"
                team_tag = _team_display_label(stop.referral)
                note = (stop.prayer_request or "").strip()
                tags = " · ".join(p for p in [team_tag, note] if p)
                name_line = f"{pos}. {stop.name}" + (f" [{tags}]" if tags else "")
                lines.append(name_line)
                lines.append(f"   {addr}")
        lines.append("")

    return Response(
        "\n".join(lines),
        mimetype="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="cic_carols_schedule_{file_suffix}.txt"'
        },
    )


@app.route("/songs")
def songs() -> str:
    """Songbook page with click-to-expand UI."""
    return render_template("songs.html")


@app.route("/api/stops/<int:item_id>/visited", methods=["POST"])  # pragma: no cover - AJAX toggle endpoint
def api_toggle_visited(item_id: int):
    """Toggle or set the visited flag for a stop by numeric id."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Editing requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        raw = str(payload.get("visited")).strip().lower()
        visited = True if raw in ("true", "t", "1", "yes", "on") else False
        data_source.update_stop_by_id(item_id, {"address_visited": visited})
        current = data_source.get_stop_by_id(item_id)
        final_visited = (
            bool(current.address_visited)
            if isinstance(current, CarolsStop) and current.address_visited is not None
            else visited
        )
        event_bus.publish("visited_toggled", {"id": item_id, "visited": final_visited})
        return jsonify(
            {
                "ok": True,
                "id": item_id,
                "visited": final_visited,
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to update: {exc}"}), 500


@app.route("/api/stops/<int:item_id>/delete", methods=["POST"])  # pragma: no cover - AJAX delete endpoint
def api_delete_stop(item_id: int):
    """Delete a stop by its id."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Deleting requires DATABASE_URL or PG_DSN."}), 400
    try:
        data_source.delete_stop_by_id(item_id)
        event_bus.publish("stop_deleted", {"id": item_id})
        return jsonify({"ok": True, "id": item_id})
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to delete: {exc}"}), 500


@app.route("/api/stops/<int:item_id>/email", methods=["POST"])  # pragma: no cover - AJAX update email
def api_update_email(item_id: int):
    """Update the email field for a stop by numeric id."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Editing requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        email_val = (payload.get("email") or "").strip() or None
        data_source.update_stop_by_id(item_id, {"email": email_val})
        current = data_source.get_stop_by_id(item_id)
        return jsonify(
            {
                "ok": True,
                "id": item_id,
                "email": getattr(current, "email_id", None),
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to update email: {exc}"}), 500


@app.route("/api/schedule/reorder", methods=["POST"])  # pragma: no cover - AJAX reorder endpoint
def api_reorder_schedule():
    """Rewrite visit_order for a given date/day based on client-provided id sequence."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Editing requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        ids = payload.get("ids") or []
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            return jsonify({"ok": False, "error": "ids must be a list of integers"}), 400
        date_val = payload.get("date") or None
        day_val = payload.get("day") or None
        data_source.reorder_stops(ids=ids, date=date_val, day=day_val)
        event_bus.publish("schedule_reordered", {"date": date_val, "ids": ids})
        return jsonify({"ok": True, "count": len(ids)})
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to reorder: {exc}"}), 500


@app.route("/api/schedule/optimize", methods=["POST"])
def api_optimize_schedule():
    """Optimize visit_order for a date using Nearest-Neighbor + 2-Opt TSP local search."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Route optimization requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        date_val = (payload.get("date") or "").strip()
        if not date_val:
            return jsonify({"ok": False, "error": "date is required"}), 400
        try:
            datetime.strptime(date_val, "%Y-%m-%d")
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid date format (use YYYY-MM-DD)"}), 400

        raw_first = payload.get("lock_first_id")
        lock_first_id = (
            int(str(raw_first).strip())
            if raw_first is not None and str(raw_first).strip().isdigit()
            else None
        )
        raw_lock = payload.get("lock_last_id")
        lock_last_id = (
            int(str(raw_lock).strip())
            if raw_lock is not None and str(raw_lock).strip().isdigit()
            else None
        )
        if lock_first_id is not None and lock_last_id is not None and lock_first_id == lock_last_id:
            return jsonify({"ok": False, "error": "Start house and End house must be different homes."}), 400

        stops = data_source.get_stops(date=date_val)
        ordered_current = sorted(stops, key=_sort_key)
        geocoded = _ensure_stops_geocoded(ordered_current)
        optimized, baseline_miles, optimized_miles = optimize_route_2opt(
            geocoded,
            lock_first_id=lock_first_id,
            lock_last_id=lock_last_id,
        )
        order_ids = [s.id for s in optimized if s.id is not None]
        if order_ids:
            data_source.reorder_stops(ids=order_ids, date=date_val)
        saved_miles = round(max(0.0, baseline_miles - optimized_miles), 2)
        event_bus.publish(
            "route_optimized",
            {
                "date": date_val,
                "order_ids": order_ids,
                "saved_miles": saved_miles,
                "lock_first_id": lock_first_id,
                "lock_last_id": lock_last_id,
            },
        )
        return jsonify(
            {
                "ok": True,
                "date": date_val,
                "count": len(order_ids),
                "order_ids": order_ids,
                "baseline_miles": baseline_miles,
                "optimized_miles": optimized_miles,
                "saved_miles": saved_miles,
                "lock_first_id": lock_first_id,
                "lock_last_id": lock_last_id,
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to optimize route: {exc}"}), 500


@app.route("/api/schedule/split_teams", methods=["POST"])
def api_split_teams():
    """Partition a large Carols night into two balanced spatial clusters (TEAM1/TEAM2 or TEAM A/TEAM B)
    with optional shared Start & End homes and 2-Opt routes.
    """
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Team splitting requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        date_val = (payload.get("date") or "").strip()
        if not date_val:
            return jsonify({"ok": False, "error": "date is required"}), 400
        try:
            datetime.strptime(date_val, "%Y-%m-%d")
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid date format (use YYYY-MM-DD)"}), 400

        raw_first = payload.get("lock_first_id")
        lock_first_id = (
            int(str(raw_first).strip())
            if raw_first is not None and str(raw_first).strip().isdigit()
            else None
        )
        raw_last = payload.get("lock_last_id")
        lock_last_id = (
            int(str(raw_last).strip())
            if raw_last is not None and str(raw_last).strip().isdigit()
            else None
        )
        if lock_first_id is not None and lock_last_id is not None and lock_first_id == lock_last_id:
            return jsonify({"ok": False, "error": "Start house and End house must be different homes."}), 400

        style = (payload.get("team_style") or "").strip().upper()
        tag1 = "TEAM A" if style in {"AB", "A/B", "TEAMA"} else "TEAM1"
        tag2 = "TEAM B" if style in {"AB", "A/B", "TEAMA"} else "TEAM2"

        stops = data_source.get_stops(date=date_val)
        if len(stops) < 2:
            return jsonify({"ok": False, "error": "Need at least 2 houses on this date to split into 2 teams."}), 400

        geocoded = _ensure_stops_geocoded(sorted(stops, key=_sort_key))
        start_stop = next((s for s in geocoded if lock_first_id is not None and s.id == lock_first_id), None)
        end_stop = next((s for s in geocoded if lock_last_id is not None and s.id == lock_last_id), None)
        team1, team2 = cluster_two_teams(
            geocoded,
            lock_first_id=lock_first_id,
            lock_last_id=lock_last_id,
        )

        order_val = 10
        team1_ids: list[int] = []
        team2_ids: list[int] = []
        if start_stop is not None and start_stop.id is not None:
            data_source.update_stop_by_id(start_stop.id, {"referral": "BOTH_START", "visit_order": order_val})
            order_val += 10
        for s in team1:
            if s.id is not None:
                data_source.update_stop_by_id(s.id, {"referral": tag1, "visit_order": order_val})
                team1_ids.append(s.id)
                order_val += 10
        for s in team2:
            if s.id is not None:
                data_source.update_stop_by_id(s.id, {"referral": tag2, "visit_order": order_val})
                team2_ids.append(s.id)
                order_val += 10
        if end_stop is not None and end_stop.id is not None:
            data_source.update_stop_by_id(end_stop.id, {"referral": "BOTH_END", "visit_order": order_val})

        event_bus.publish(
            "teams_split",
            {
                "date": date_val,
                "team1_ids": team1_ids,
                "team2_ids": team2_ids,
                "lock_first_id": lock_first_id,
                "lock_last_id": lock_last_id,
            },
        )
        return jsonify(
            {
                "ok": True,
                "date": date_val,
                "team1_label": tag1,
                "team2_label": tag2,
                "team1_count": len(team1_ids),
                "team2_count": len(team2_ids),
                "team1_ids": team1_ids,
                "team2_ids": team2_ids,
                "lock_first_id": lock_first_id,
                "lock_last_id": lock_last_id,
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to split teams: {exc}"}), 500


@app.route("/api/schedule/quick_add", methods=["POST"])  # pragma: no cover - AJAX quick add endpoint
def api_quick_add():
    """Quickly add a new stop with just Name and Address for a given date."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return jsonify({"ok": False, "error": "Adding requires DATABASE_URL or PG_DSN."}), 400
    try:
        payload = request.get_json(force=True) or {}
        date_val = (payload.get("date") or "").strip()
        name = (payload.get("name") or "").strip()
        address = (payload.get("address") or "").strip()
        referral = (payload.get("referral") or "church").strip() or "church"
        if not date_val or not name or not address:
            return jsonify({"ok": False, "error": "date, name and address are required"}), 400
        try:
            d = datetime.strptime(date_val, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid date format (use YYYY-MM-DD)"}), 400
        day_name = d.strftime("%A")
        new_id = data_source.add_stop(
            name=name,
            address=address,
            day=day_name,
            date=date_val,
            scheduled_time=None,
            visit_order=None,
            address_visited=False,
            referral=referral,
        )
        st_q, city_q, state_q = _split_address_components(address)
        _async_geocode_stop(new_id, st_q, city_q, state_q, None)
        event_bus.publish("stop_added", {"id": new_id, "date": date_val})
        return jsonify(
            {
                "ok": True,
                "id": new_id,
                "name": name,
                "address": address,
                "date": date_val,
                "day": day_name,
                "referral": referral,
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Failed to add: {exc}"}), 500


@app.route("/registration", methods=["GET", "POST"])
def registration() -> str:
    """Public Carols home visit registration form.

    Collects family name, full home address (street, city, state, zipcode), phone number,
    optional email, family members, prayer request, and invited-by referral.
    Automatically assigns the matching 2026 Carols Area Night so /schedule updates immediately,
    and deduplicates repeated submissions of the same street address idempotently.
    """
    using_postgres = isinstance(data_source, PostgresDataSource)
    message: Optional[str] = None
    error: Optional[str] = None
    carols_nights = [
        {
            "date": iso_key,
            "area": area_name,
            "label": f"{date.fromisoformat(iso_key).strftime('%a, %b %-d')} — {area_name}",
        }
        for iso_key, area_name in CAROLS_2026_AREA_MAP.items()
    ]
    if request.method == "POST":
        if not using_postgres:
            error = "Registration requires DATABASE_URL or PG_DSN to be configured."
        else:
            first = (request.form.get("first_name") or "").strip()
            last = (request.form.get("last_name") or "").strip()
            street = (request.form.get("address") or "").strip()
            city = (request.form.get("city") or "").strip() or None
            state = (request.form.get("state") or "IL").strip() or "IL"
            zipcode = (request.form.get("zipcode") or "").strip() or None
            phone = (request.form.get("phone") or "").strip() or None
            email = (request.form.get("email") or "").strip() or None
            family_raw = (request.form.get("family_members") or "").strip()
            prayer_request = (request.form.get("prayer_request") or "").strip() or None
            raw_ref = (request.form.get("referral") or "").strip()
            preferred_date = (request.form.get("preferred_date") or "").strip() or None

            if not first:
                error = "First name is required."
            elif not street or not city:
                error = "Street address and City are required so our Carols team can visit your home."
            elif not phone:
                error = "Phone number is required so we can notify you when the Carols team is on the way."
            else:
                try:
                    name = f"{first} {last}".strip()
                    full_address = _compose_address(street, city, state)
                    family_members = [p.strip() for p in family_raw.split(",") if p.strip()] or None
                    if raw_ref:
                        referral_val = raw_ref if "cic" in raw_ref.lower() else f"{raw_ref}-CIC"
                    else:
                        referral_val = "Carols-CIC"

                    assigned_date, assigned_day, proximity_miles, geocoded_coords = (
                        _auto_assign_carols_date_with_coords(
                            city=city,
                            zipcode=zipcode,
                            preferred_date=preferred_date,
                            street=street,
                            state=state,
                        )
                    )

                    # Idempotent deduplication: update existing home if same street address was already submitted
                    existing = data_source.find_stop_by_normalized_address(full_address)
                    if isinstance(existing, CarolsStop) and existing.id is not None:
                        updates: dict = {"name": name, "contact_number": phone}
                        if email:
                            updates["email"] = email
                        if family_members:
                            updates["family_members"] = family_members
                        if prayer_request:
                            updates["prayer_request"] = prayer_request
                        if zipcode:
                            updates["zipcode"] = zipcode
                        if geocoded_coords is not None:
                            updates["latitude"] = geocoded_coords[0]
                            updates["longitude"] = geocoded_coords[1]
                        effective_date = existing.date
                        if (not existing.date or preferred_date) and assigned_date:
                            updates["date"] = assigned_date
                            updates["day"] = assigned_day
                            effective_date = assigned_date
                        data_source.update_stop_by_id(existing.id, updates)
                        event_bus.publish("registration_updated", {"id": existing.id, "date": effective_date})
                        if effective_date:
                            pretty_date = date.fromisoformat(effective_date).strftime("%A, %b %-d")
                            area_label = CAROLS_2026_AREA_MAP.get(effective_date, city or "")
                            area_suffix = f" ({area_label})" if area_label else ""
                            message = (
                                f"Your home address was already on the schedule for {pretty_date}{area_suffix} — "
                                f"we updated your contact and family details without creating a duplicate!"
                            )
                        else:
                            message = (
                                "Your home address was already registered — we updated your contact and family details!"
                            )
                    else:
                        extra_coords = (
                            {"latitude": geocoded_coords[0], "longitude": geocoded_coords[1]}
                            if geocoded_coords is not None
                            else {}
                        )
                        new_id = data_source.add_stop(
                            name=name,
                            address=full_address,
                            family_members=family_members,
                            contact_number=phone,
                            email=email,
                            prayer_request=prayer_request,
                            zipcode=zipcode,
                            day=assigned_day,
                            date=assigned_date,
                            scheduled_time=None,
                            visit_order=None,
                            address_visited=False,
                            referral=referral_val,
                            **extra_coords,
                        )
                        if geocoded_coords is None:
                            _async_geocode_stop(new_id, street, city, state, zipcode)
                        event_bus.publish("registration_created", {"id": new_id, "date": assigned_date})
                        if assigned_date:
                            pretty_date = date.fromisoformat(assigned_date).strftime("%A, %b %-d")
                            area_label = CAROLS_2026_AREA_MAP.get(assigned_date, city or "")
                            area_suffix = f" ({area_label})" if area_label else ""
                            if proximity_miles is not None and area_label:
                                message = (
                                    f"Thank you! Based on proximity (~{proximity_miles} mi from {area_label}), "
                                    f"your home has been added to the Carols Schedule for {pretty_date}{area_suffix}."
                                )
                            else:
                                message = (
                                    f"Thank you! Your home has been registered and added to the Carols Schedule "
                                    f"for {pretty_date}{area_suffix}."
                                )
                        else:
                            message = (
                                "Thank you! Your home address has been registered for a Christmas Carols visit. "
                                "Our team will review your location and assign the closest Carols night shortly!"
                            )
                except Exception as exc:
                    error = f"Failed to submit registration: {exc}"
    return render_template(
        "registration.html",
        using_postgres=using_postgres,
        message=message,
        error=error,
        default_state="IL",
        carols_nights=carols_nights,
    )


@app.route("/rsvp")
def christmas_rsvp_redirect():
    """Short convenience alias redirecting to /christmas-rsvp."""
    return redirect(url_for("christmas_rsvp"))


@app.route("/christmas-rsvp", methods=["GET", "POST"])
def christmas_rsvp() -> str:
    """Public RSVP page for Christmas Celebration 2026 at New Hope Indian Church.

    Persists entries into the existing carols.carols_schedule table using referral='RSVPXMAS<N>'
    to distinguish program RSVPs and capture the number of people attending without schema changes.
    """
    using_postgres = isinstance(data_source, PostgresDataSource)
    message: Optional[str] = None
    error: Optional[str] = None
    form_data: dict[str, str] = {}

    if request.method == "POST":
        first = (request.form.get("first_name") or "").strip()
        last = (request.form.get("last_name") or "").strip()
        email = (request.form.get("email") or "").strip() or None
        phone = (request.form.get("phone") or "").strip()
        attendees_raw = (request.form.get("attendees") or "1").strip()
        form_data = {
            "first_name": first,
            "last_name": last,
            "email": email or "",
            "phone": phone,
            "attendees": attendees_raw or "1",
        }

        if not using_postgres:
            error = "RSVP submission requires DATABASE_URL or PG_DSN to be configured."
        elif not first:
            error = "First Name is required."
        elif not phone:
            error = "Phone Number is required."
        else:
            try:
                attendees = int(attendees_raw)
            except ValueError:
                attendees = 0
            if attendees < 1 or attendees > 50:
                error = "Please enter a valid number of people attending (1 to 50)."
            else:
                try:
                    name = f"{first} {last}".strip()
                    referral_val = f"{RSVP_XMAS_PREFIX}{attendees}"
                    phone_digits = _normalize_phone_digits(phone)

                    existing_rsvp: Optional[CarolsStop] = None
                    if phone_digits:
                        for stop in data_source.get_stops():
                            if _is_christmas_rsvp(stop) and _normalize_phone_digits(stop.contact_number) == phone_digits:
                                existing_rsvp = stop
                                break

                    people_label = "person" if attendees == 1 else "people"
                    if isinstance(existing_rsvp, CarolsStop) and existing_rsvp.id is not None:
                        updates: dict = {
                            "name": name,
                            "contact_number": phone,
                            "referral": referral_val,
                        }
                        if email:
                            updates["email"] = email
                        data_source.update_stop_by_id(existing_rsvp.id, updates)
                        event_bus.publish(
                            "rsvp_updated",
                            {"id": existing_rsvp.id, "attendees": attendees, "referral": referral_val},
                        )
                        message = (
                            f"Welcome back, {name}! We updated your Christmas Celebration 2026 RSVP "
                            f"to {attendees} {people_label} attending."
                        )
                    else:
                        new_id = data_source.add_stop(
                            name=name,
                            address=None,
                            family_members=None,
                            contact_number=phone,
                            email=email,
                            prayer_request=None,
                            zipcode=None,
                            day=None,
                            date=None,
                            scheduled_time=None,
                            visit_order=None,
                            address_visited=False,
                            referral=referral_val,
                        )
                        event_bus.publish(
                            "rsvp_created",
                            {"id": new_id, "attendees": attendees, "referral": referral_val},
                        )
                        message = (
                            f"Thank you, {name}! Your RSVP for {attendees} {people_label} to "
                            f"Christmas Celebration 2026 at New Hope Indian Church is confirmed."
                        )
                    form_data = {}
                except Exception as exc:
                    error = f"Failed to submit RSVP: {exc}"

    return render_template(
        "christmas_rsvp.html",
        using_postgres=using_postgres,
        message=message,
        error=error,
        form_data=form_data,
    )


@app.route("/add", methods=["GET", "POST"])
def add() -> str:
    """Add a new address to the schedule (DB insert)."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    message: Optional[str] = None
    error: Optional[str] = None
    if request.method == "POST":
        if not using_postgres:
            error = "Database inserts are only available when DATABASE_URL or PG_DSN is configured."
        else:
            name = (request.form.get("name") or "").strip()
            street_address = (request.form.get("address") or "").strip()
            city = (request.form.get("city") or "").strip() or None
            state = (request.form.get("state") or "IL").strip() or "IL"
            family_members_raw = (request.form.get("family_members") or "").strip()
            contact_number = (request.form.get("contact_number") or "").strip() or None
            email = (request.form.get("email") or "").strip() or None
            prayer_request = (request.form.get("prayer_request") or "").strip() or None
            zipcode = (request.form.get("zipcode") or "").strip() or None
            date_str = (request.form.get("date") or "").strip()
            _st_raw = (request.form.get("scheduled_time") or "").strip()
            scheduled_time = _st_raw if _parse_hhmm(_st_raw) else None
            visit_order_raw = (request.form.get("visit_order") or "").strip()
            address_visited_raw = (request.form.get("address_visited") or "").strip().lower()
            address_visited = True if address_visited_raw in ("true", "t", "1", "yes", "on") else False

            if not name or not street_address:
                error = "Full Name and Address are required."
            elif not date_str:
                error = "Please choose a date."
            else:
                family_members = [p.strip() for p in family_members_raw.split(",") if p.strip()] or None
                try:
                    selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                    day = selected_date.strftime("%A")
                    address = _compose_address(street_address, city, state or "IL")
                    referral = (request.form.get("referral") or "church").strip() or "church"
                    visit_order = int(visit_order_raw) if visit_order_raw.isdigit() else None
                    new_id = data_source.add_stop(
                        name=name,
                        address=address,
                        family_members=family_members,
                        contact_number=contact_number,
                        email=email,
                        prayer_request=prayer_request,
                        zipcode=zipcode,
                        day=day,
                        date=date_str,
                        scheduled_time=scheduled_time,
                        visit_order=visit_order,
                        address_visited=address_visited,
                        referral=referral,
                    )
                    _async_geocode_stop(new_id, street_address, city, state, zipcode)
                    event_bus.publish("stop_added", {"id": new_id, "date": date_str})
                    message = "Address added successfully."
                except Exception as exc:  # pragma: no cover
                    error = f"Failed to add address: {exc}"
    return render_template("add.html", using_postgres=using_postgres, message=message, error=error, default_state="IL")


@app.route("/edit", methods=["GET", "POST"])
def edit() -> str:
    """Edit an existing address entry."""
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return render_template("edit.html", using_postgres=False, error="Editing requires DATABASE_URL or PG_DSN.")

    name = (request.args.get("name") or request.form.get("name_key") or "").strip()
    address = (request.args.get("address") or request.form.get("address_key") or "").strip()
    day = (request.args.get("day") or request.form.get("day_key") or "").strip() or None
    scheduled_time = (request.args.get("scheduled_time") or request.form.get("time_key") or "").strip() or None

    current = data_source.get_stop(name=name, address=address, day=day, scheduled_time=scheduled_time)
    if request.method == "POST":
        updates = {
            "name": (request.form.get("name") or "").strip() or (current.name if current else None),
            "address": (request.form.get("address") or "").strip() or (current.address if current else None),
            "family_members": [p.strip() for p in (request.form.get("family_members") or "").split(",") if p.strip()],
            "contact_number": (request.form.get("contact_number") or "").strip() or None,
            "email": (request.form.get("email") or "").strip() or None,
            "prayer_request": (request.form.get("prayer_request") or "").strip() or None,
            "zipcode": (request.form.get("zipcode") or "").strip() or None,
            "day": (request.form.get("day") or "").strip() or None,
            "scheduled_time": (request.form.get("scheduled_time") or "").strip() or None,
            "visit_order": (
                int(request.form.get("visit_order"))
                if (request.form.get("visit_order") or "").isdigit()
                else None
            ),
        }
        if updates["scheduled_time"] and not _parse_hhmm(str(updates["scheduled_time"])):
            updates["scheduled_time"] = None
        try:
            data_source.update_stop(
                name=name,
                address=address,
                day=day,
                scheduled_time=scheduled_time,
                updates=updates,
            )
            event_bus.publish("stop_updated", {"name": updates.get("name") or name})
            current = data_source.get_stop(
                name=updates["name"] or name,
                address=updates["address"] or address,
                day=updates["day"] or day,
                scheduled_time=updates["scheduled_time"] or scheduled_time,
            )
            message = "Updated successfully."
            return render_template("edit.html", using_postgres=True, entry=current, message=message)
        except Exception as exc:  # pragma: no cover
            return render_template("edit.html", using_postgres=True, entry=current, error=f"Failed to update: {exc}")

    return render_template("edit.html", using_postgres=True, entry=current)


@app.route("/edit/<int:item_id>", methods=["GET", "POST"])
def edit_by_id(item_id: int) -> str:
    using_postgres = isinstance(data_source, PostgresDataSource)
    if not using_postgres:
        return render_template("edit.html", using_postgres=False, error="Editing requires DATABASE_URL or PG_DSN.")

    current = data_source.get_stop_by_id(item_id)
    street_addr = ""
    city_prefill: Optional[str] = None
    state_prefill: Optional[str] = None
    if current:
        street_addr, city_prefill, state_prefill = _split_address_components(current.address)
    if request.method == "POST":
        updates = {
            "name": (request.form.get("name") or "").strip() or (current.name if current else None),
            "family_members": [p.strip() for p in (request.form.get("family_members") or "").split(",") if p.strip()],
            "contact_number": (request.form.get("contact_number") or "").strip() or None,
            "email": (request.form.get("email") or "").strip() or None,
            "prayer_request": (request.form.get("prayer_request") or "").strip() or None,
            "zipcode": (request.form.get("zipcode") or "").strip() or None,
            "date": (request.form.get("date") or "").strip() or None,
            "scheduled_time": (request.form.get("scheduled_time") or "").strip() or None,
            "visit_order": (
                int(request.form.get("visit_order"))
                if (request.form.get("visit_order") or "").isdigit()
                else None
            ),
            "referral": (request.form.get("referral") or "church").strip() or "church",
        }
        if updates.get("date"):
            try:
                d = datetime.strptime(str(updates["date"]), "%Y-%m-%d").date()
                updates["day"] = d.strftime("%A")
            except ValueError:
                pass
        if updates["scheduled_time"] and not _parse_hhmm(str(updates["scheduled_time"])):
            updates["scheduled_time"] = None
        visited_raw = (request.form.get("address_visited") or "").strip().lower()
        updates["address_visited"] = True if visited_raw in ("true", "t", "1", "yes", "on") else False
        street_in = (request.form.get("address") or "").strip()
        city_in = (request.form.get("city") or "").strip() or None
        state_in = (request.form.get("state") or (state_prefill or "IL")).strip() or "IL"
        if street_in or city_in or state_in:
            updates["address"] = _compose_address(
                street_in or street_addr,
                city_in or city_prefill,
                state_in or state_prefill or "IL",
            )
        try:
            data_source.update_stop_by_id(item_id, updates)
            event_bus.publish("stop_updated", {"id": item_id, "date": updates.get("date")})
            current = data_source.get_stop_by_id(item_id)
            if current:
                street_addr, city_prefill, state_prefill = _split_address_components(current.address)
            message = "Updated successfully."
            return render_template(
                "edit.html",
                using_postgres=True,
                entry=current,
                message=message,
                street_address=street_addr,
                city=city_prefill or "",
                state=state_prefill or "IL",
            )
        except Exception as exc:  # pragma: no cover
            return render_template(
                "edit.html",
                using_postgres=True,
                entry=current,
                error=f"Failed to update: {exc}",
                street_address=street_addr,
                city=city_prefill or "",
                state=state_prefill or "IL",
            )
    return render_template(
        "edit.html",
        using_postgres=True,
        entry=current,
        street_address=street_addr,
        city=city_prefill or "",
        state=state_prefill or "IL",
    )
