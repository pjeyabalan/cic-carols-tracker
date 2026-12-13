from datetime import datetime

from tracker.data_sources import CarolsStop
from tracker.gps import (
    Coordinate,
    cluster_two_teams,
    forecast_dynamic_etas,
    optimize_route_2opt,
    simulate_live_updates,
    simulate_route,
)


def _make_stop(
    name: str,
    zipcode: str = "60089",
    *,
    stop_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    visited: bool = False,
) -> CarolsStop:
    return CarolsStop(
        id=stop_id,
        name=name,
        family_members=["Test"],
        contact_number="",
        email_id=None,
        prayer_request="",
        address=f"123 {name} St",
        zipcode=zipcode,
        address_visited=visited,
        latitude=lat,
        longitude=lon,
    )


def test_route_plan_has_points() -> None:
    stops = [_make_stop("Home A", "01101"), _make_stop("Home B", "01102")]
    plan = simulate_route(stops, start_coordinate=Coordinate(40.0, -74.0), speed_kmh=30)
    assert len(plan.points) == len(stops)


def test_live_updates_cover_stops() -> None:
    stops = [_make_stop("Home A", "01101")]
    plan = simulate_route(stops, start_coordinate=Coordinate(40.0, -74.0), speed_kmh=30)
    updates = list(simulate_live_updates(plan, update_interval_seconds=5))
    assert updates
    assert updates[-1]["next_stop"] == stops[-1].name


def test_optimize_route_2opt_uncrosses_zigzag_path() -> None:
    # Deliberately scrambled north-south-north-south zig-zag order
    stops = [
        _make_stop("North-1", stop_id=1, lat=42.20, lon=-87.96),
        _make_stop("South-1", stop_id=2, lat=42.06, lon=-87.96),
        _make_stop("North-2", stop_id=3, lat=42.19, lon=-87.95),
        _make_stop("South-2", stop_id=4, lat=42.07, lon=-87.95),
        _make_stop("Mid", stop_id=5, lat=42.13, lon=-87.955),
    ]
    optimized, baseline_miles, optimized_miles = optimize_route_2opt(stops)
    assert len(optimized) == 5
    assert optimized_miles < baseline_miles
    assert (baseline_miles - optimized_miles) > 10.0


def test_optimize_route_2opt_locks_pinned_final_home() -> None:
    stops = [
        _make_stop("House A", stop_id=10, lat=42.18, lon=-87.96),
        _make_stop("Dinner Host", stop_id=20, lat=42.14, lon=-87.95),
        _make_stop("House B", stop_id=30, lat=42.06, lon=-87.96),
        _make_stop("House C", stop_id=40, lat=42.17, lon=-87.96),
    ]
    optimized, _, _ = optimize_route_2opt(stops, lock_last_id=20)
    assert optimized[-1].id == 20
    assert optimized[-1].name == "Dinner Host"


def test_optimize_route_2opt_locks_both_start_and_end_homes() -> None:
    stops = [
        _make_stop("Middle North", stop_id=10, lat=42.19, lon=-87.96),
        _make_stop("Pinned End", stop_id=20, lat=42.05, lon=-87.96),
        _make_stop("Pinned Start", stop_id=30, lat=42.22, lon=-87.96),
        _make_stop("Middle South", stop_id=40, lat=42.10, lon=-87.96),
        _make_stop("Middle Center", stop_id=50, lat=42.15, lon=-87.96),
    ]
    optimized, _, _ = optimize_route_2opt(stops, lock_first_id=30, lock_last_id=20)
    assert [s.id for s in optimized] == [30, 10, 50, 40, 20]


def test_cluster_two_teams_balanced_and_geographically_separated() -> None:
    # 4 homes in Hawthorn Woods (west) + 4 homes in Vernon Hills (east)
    stops = [
        _make_stop("HW-1", stop_id=1, lat=42.220, lon=-88.070),
        _make_stop("VH-1", stop_id=2, lat=42.225, lon=-87.950),
        _make_stop("HW-2", stop_id=3, lat=42.228, lon=-88.065),
        _make_stop("VH-2", stop_id=4, lat=42.232, lon=-87.945),
        _make_stop("HW-3", stop_id=5, lat=42.215, lon=-88.075),
        _make_stop("VH-3", stop_id=6, lat=42.218, lon=-87.955),
        _make_stop("HW-4", stop_id=7, lat=42.222, lon=-88.068),
        _make_stop("VH-4", stop_id=8, lat=42.229, lon=-87.948),
    ]
    team1, team2 = cluster_two_teams(stops)
    assert len(team1) == 4
    assert len(team2) == 4
    t1_prefixes = {s.name.split("-")[0] for s in team1}
    t2_prefixes = {s.name.split("-")[0] for s in team2}
    assert len(t1_prefixes) == 1
    assert len(t2_prefixes) == 1
    assert t1_prefixes != t2_prefixes


def test_cluster_two_teams_with_shared_start_and_end_homes() -> None:
    stops = [
        _make_stop("Shared Start", stop_id=17, lat=42.084, lon=-88.013),
        _make_stop("Shared End", stop_id=26, lat=42.081, lon=-88.042),
        _make_stop("NE-1", stop_id=1, lat=42.133, lon=-88.009),
        _make_stop("NE-2", stop_id=2, lat=42.134, lon=-88.006),
        _make_stop("NE-3", stop_id=3, lat=42.142, lon=-88.010),
        _make_stop("SW-1", stop_id=4, lat=42.060, lon=-88.036),
        _make_stop("SW-2", stop_id=5, lat=42.070, lon=-88.050),
        _make_stop("SW-3", stop_id=6, lat=42.083, lon=-88.060),
    ]
    team_a, team_b = cluster_two_teams(stops, lock_first_id=17, lock_last_id=26)
    a_ids = {s.id for s in team_a}
    b_ids = {s.id for s in team_b}
    assert 17 not in a_ids and 17 not in b_ids
    assert 26 not in a_ids and 26 not in b_ids
    assert a_ids | b_ids == {1, 2, 3, 4, 5, 6}
    assert abs(len(team_a) - len(team_b)) <= 1


def test_forecast_dynamic_etas_generates_live_arrival_estimates() -> None:
    stops = [
        _make_stop("Visited Home", stop_id=1, lat=42.16, lon=-87.96, visited=True),
        _make_stop("Current Home", stop_id=2, lat=42.15, lon=-87.96, visited=False),
        _make_stop("Next Home", stop_id=3, lat=42.12, lon=-87.96, visited=False),
    ]
    ref = datetime(2026, 12, 1, 19, 0, 0)
    etas = forecast_dynamic_etas(stops, ref)
    assert 0 not in etas
    assert 1 in etas and etas[1].startswith("~")
    assert 2 in etas and etas[2].startswith("~")


def test_forecast_dynamic_etas_ignores_stale_scheduled_time_and_anchors_weekday_and_weekend() -> None:
    # Previewing Tue Dec 1 late on Nov 30 with stale out-of-order scheduled_time values (e.g. 17:30 after 18:30)
    weekday_stops = [
        CarolsStop(
            id=1,
            name="Stop 1",
            family_members=[],
            address="9546 Dee Rd, Des Plaines, IL",
            zipcode="60016",
            date="2026-12-01",
            day="Tuesday",
            scheduled_time="18:30",
            visit_order=10,
            address_visited=False,
        ),
        CarolsStop(
            id=2,
            name="Stop 2",
            family_members=[],
            address="8997 Kennedy Dr, Des Plaines, IL",
            zipcode="60016",
            date="2026-12-01",
            day="Tuesday",
            scheduled_time=None,
            visit_order=20,
            address_visited=False,
        ),
        CarolsStop(
            id=3,
            name="Stop 3",
            family_members=[],
            address="9275 W Noel St, Des Plaines, IL",
            zipcode="60016",
            date="2026-12-01",
            day="Tuesday",
            scheduled_time="17:30",
            visit_order=30,
            address_visited=False,
        ),
    ]
    ref_prev_night = datetime(2026, 11, 30, 22, 35, 0)
    etas = forecast_dynamic_etas(weekday_stops, ref_prev_night)
    # Weekday evening (6:30 PM start): 18 min baseline between homes (+20 min gathering buffer after first home)
    assert etas[0] == "~6:30 PM"
    assert etas[1] == "~7:08 PM"
    assert etas[2] == "~7:26 PM"
    parsed_times = [datetime.strptime(etas[i].lstrip("~"), "%I:%M %p") for i in range(3)]
    assert parsed_times[0] < parsed_times[1] < parsed_times[2]

    # Weekend daytime (Sat/Sun 3:30 PM start): 30 min baseline between homes (+20 min gathering buffer after first home)
    weekend_stops = [
        CarolsStop(
            id=10,
            name="Sat Stop 1",
            family_members=[],
            address="100 Main St, Buffalo Grove, IL",
            zipcode="60089",
            date="2026-12-05",
            day="Saturday",
            scheduled_time="17:00",
            visit_order=10,
            address_visited=False,
        ),
        CarolsStop(
            id=11,
            name="Sat Stop 2",
            family_members=[],
            address="200 Oak Ave, Buffalo Grove, IL",
            zipcode="60089",
            date="2026-12-05",
            day="Saturday",
            scheduled_time="13:30",
            visit_order=20,
            address_visited=False,
        ),
        CarolsStop(
            id=12,
            name="Sat Stop 3",
            family_members=[],
            address="300 Pine St, Buffalo Grove, IL",
            zipcode="60089",
            date="2026-12-05",
            day="Saturday",
            scheduled_time=None,
            visit_order=30,
            address_visited=False,
        ),
    ]
    weekend_etas = forecast_dynamic_etas(weekend_stops, ref_prev_night)
    assert weekend_etas[0] == "~3:30 PM"
    assert weekend_etas[1] == "~4:20 PM"
    assert weekend_etas[2] == "~4:50 PM"
    w_times = [datetime.strptime(weekend_etas[i].lstrip("~"), "%I:%M %p") for i in range(3)]
    assert w_times[0] < w_times[1] < w_times[2]


def test_forecast_dynamic_etas_ignores_bad_state_centroid_coordinates() -> None:
    stops = [
        _make_stop("Stop 1", stop_id=1, lat=42.118, lon=-87.988),
        _make_stop("Bad Geocode Stop", stop_id=2, lat=40.0796606, lon=-89.4337288),
    ]
    ref = datetime(2026, 12, 4, 13, 0, 0)
    etas = forecast_dynamic_etas(stops, ref)
    assert etas[0] == "~6:30 PM"
    # Must NOT jump to next morning (~8:45 AM) from Illinois centroid; stays in evening
    assert etas[1].endswith("PM")

