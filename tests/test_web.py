from unittest.mock import MagicMock

import tracker.web as web_mod
from tracker.data_sources import (
    CarolsStop,
    PostgresDataSource,
    normalize_address_key,
    resolve_pg_dsn,
)
from tracker.events import TrackerEventBus
from tracker.web import app


def test_homepage_loads() -> None:
    client = app.test_client()
    response = client.get("/home")
    assert response.status_code == 200
    assert b"Carols Tracker" in response.data


def test_house_cards_render() -> None:
    client = app.test_client()
    response = client.get("/tracker")
    assert b"house-card" in response.data
    assert b"google.com/maps/search" in response.data or b"Open in Maps" in response.data
    assert response.data.count(b"house-card") >= 5


def test_carols_registration_backup_form_has_address_fields() -> None:
    client = app.test_client()
    response = client.get("/registration-carols")
    assert response.status_code == 200
    assert b'name="address"' in response.data
    assert b'name="city"' in response.data
    assert b'name="state"' in response.data
    assert b'name="zipcode"' in response.data
    assert b'name="phone"' in response.data
    assert b'name="prayer_request"' in response.data


def test_carols_registration_backup_post_persists_full_address(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.add_stop.return_value = 42
    fake_pg.get_stops.return_value = []
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    response = client.post(
        "/registration-carols",
        data={
            "first_name": "Daniel",
            "last_name": "Rajan",
            "address": "742 Evergreen Terrace",
            "city": "Schaumburg",
            "state": "IL",
            "zipcode": "60193",
            "phone": "(847) 555-1234",
            "email": "daniel@example.com",
            "family_members": "Daniel, Priya, Joshua",
            "prayer_request": "Health and blessings for 2027",
            "referral": "Benny",
        },
    )
    assert response.status_code == 200
    assert b"added to the Carols Schedule" in response.data
    assert b"Schaumburg" in response.data
    fake_pg.add_stop.assert_called_once_with(
        name="Daniel Rajan",
        address="742 Evergreen Terrace, Schaumburg, IL",
        family_members=["Daniel", "Priya", "Joshua"],
        contact_number="(847) 555-1234",
        email="daniel@example.com",
        prayer_request="Health and blessings for 2027",
        zipcode="60193",
        day="Tuesday",
        date="2026-12-22",
        scheduled_time=None,
        visit_order=None,
        address_visited=False,
        referral="Benny-CIC",
    )


def test_registration_unknown_city_matches_nearest_area_by_proximity(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.add_stop.return_value = 99
    fake_pg.get_stops.return_value = []
    monkeypatch.setattr(web_mod, "data_source", fake_pg)
    # Simulate geocoded coordinates for Third Lake, IL (~5.6 mi from Gurnee)
    monkeypatch.setattr(web_mod, "_geocode_us_address", lambda **kw: (42.3575, -87.9881))

    client = app.test_client()
    response = client.post(
        "/registration-carols",
        data={
            "first_name": "Grace",
            "last_name": "Mathew",
            "address": "100 Lakeview Dr",
            "city": "Third Lake",
            "state": "IL",
            "zipcode": "60099",
            "phone": "(847) 555-9999",
        },
    )
    # Note: 60099 is in exact zip map, so pass an unlisted zip to exercise geocoding layer
    fake_pg.add_stop.reset_mock()
    response = client.post(
        "/registration-carols",
        data={
            "first_name": "Grace",
            "last_name": "Mathew",
            "address": "100 Lakeview Dr",
            "city": "Third Lake",
            "state": "IL",
            "zipcode": "60000",
            "phone": "(847) 555-9999",
        },
    )
    assert response.status_code == 200
    assert b"Based on proximity" in response.data
    assert b"Waukegan" in response.data
    fake_pg.add_stop.assert_called_once()
    kwargs = fake_pg.add_stop.call_args.kwargs
    assert kwargs["date"] == "2026-12-12"
    assert kwargs["day"] == "Saturday"


def test_schedule_displays_2026_areas_and_house_counts(monkeypatch) -> None:
    monkeypatch.setenv("CAROLS_YEAR", "2026")
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [
            CarolsStop(
                id=1,
                name="Daniel Rajan",
                family_members=[],
                address="742 Evergreen Terrace, Schaumburg, IL",
                zipcode="60193",
                date="2026-12-22",
                day="Tuesday",
                referral="Carols-CIC",
            )
        ]
        if date in (None, "2026-12-22")
        else []
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.get("/schedule")
    assert resp.status_code == 200
    for area in [
        b"Des Plaines / Mount Prospect / Chicago",
        b"Buffalo Grove",
        b"Arlington Heights",
        b"Mundelein",
        b"Elgin",
        b"Waukegan",
        b"Hoffman Estates",
        b"Palatine",
        b"Schaumburg",
        b"Hawthorn Woods",
    ]:
        assert area in resp.data
    assert b"1 house" in resp.data
    assert b"2026-12-01" in resp.data
    assert b"2026-12-23" in resp.data
    assert b"2026-12-17" not in resp.data
    for santa_member in [
        b"Siva",
        b"Sinduja",
        b"Sree",
        b"Pandi",
        b"Praveen",
        b"TBD",
    ]:
        assert santa_member in resp.data
    for removed_crew in [b"Jhonie", b"Manoj", b"Jackson", b"Merlin"]:
        assert removed_crew not in resp.data


def test_registrations_list_and_full_backup_export(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = [
        CarolsStop(
            id=101,
            name="Daniel Rajan",
            family_members=["Daniel", "Priya"],
            address="742 Evergreen Terrace, Buffalo Grove, IL",
            zipcode="60089",
            contact_number="(847) 555-1234",
            email_id="daniel@example.com",
            prayer_request="Family peace",
            date=None,
            address_visited=False,
            referral="Carols-CIC",
        )
    ]
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    reg_resp = client.get("/registrations")
    assert reg_resp.status_code == 200
    assert b"742 Evergreen Terrace, Buffalo Grove, IL" in reg_resp.data
    assert b"Assign Date / Edit" in reg_resp.data

    csv_resp = client.get("/api/backup/export_csv")
    assert csv_resp.status_code == 200
    assert b"742 Evergreen Terrace, Buffalo Grove, IL" in csv_resp.data

    json_resp = client.get("/api/backup/export_json")
    assert json_resp.status_code == 200
    assert json_resp.get_json()["count"] == 1


def test_resolve_pg_dsn_render_url(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://carols_user:secret@dpg-xyz.oregon-postgres.render.com/carols")
    dsn = resolve_pg_dsn()
    assert dsn == "postgresql://carols_user:secret@dpg-xyz.oregon-postgres.render.com/carols?sslmode=require"


def test_normalize_address_key_canonicalizes_suffixes() -> None:
    a = normalize_address_key("742 Evergreen Terrace, Schaumburg, IL")
    b = normalize_address_key("  742 evergreen ter.   schaumburg il ")
    assert a == b


def test_registration_idempotent_duplicate_updates_instead_of_inserting(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    existing_stop = CarolsStop(
        id=55,
        name="Daniel Rajan",
        family_members=["Daniel"],
        address="742 Evergreen Ter, Schaumburg, IL",
        zipcode="60193",
        date="2026-12-08",
        day="Tuesday",
        referral="Carols-CIC",
    )
    fake_pg.find_stop_by_normalized_address.return_value = existing_stop
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.post(
        "/registration-carols",
        data={
            "first_name": "Daniel",
            "last_name": "Rajan",
            "address": "742 Evergreen Terrace",
            "city": "Schaumburg",
            "state": "IL",
            "zipcode": "60193",
            "phone": "(847) 555-7777",
            "prayer_request": "Updated prayer request",
        },
    )
    assert resp.status_code == 200
    assert b"without creating a duplicate" in resp.data
    fake_pg.add_stop.assert_not_called()
    fake_pg.update_stop_by_id.assert_called_once()
    call_id, updates = fake_pg.update_stop_by_id.call_args.args
    assert call_id == 55
    assert updates["contact_number"] == "(847) 555-7777"
    assert updates["prayer_request"] == "Updated prayer request"


def test_api_optimize_schedule_reorders_and_saves_miles(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = [
        CarolsStop(id=1, name="North-1", family_members=[], address="1 N St, BG, IL", visit_order=10, latitude=42.20, longitude=-87.96),
        CarolsStop(id=2, name="South-1", family_members=[], address="2 S St, MP, IL", visit_order=20, latitude=42.06, longitude=-87.96),
        CarolsStop(id=3, name="North-2", family_members=[], address="3 N St, BG, IL", visit_order=30, latitude=42.19, longitude=-87.95),
        CarolsStop(id=4, name="South-2", family_members=[], address="4 S St, MP, IL", visit_order=40, latitude=42.07, longitude=-87.95),
    ]
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.post(
        "/api/schedule/optimize",
        json={"date": "2026-12-01", "lock_first_id": 3, "lock_last_id": 4},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["saved_miles"] > 5.0
    assert data["order_ids"][0] == 3
    assert data["order_ids"][-1] == 4
    fake_pg.reorder_stops.assert_called_once_with(ids=data["order_ids"], date="2026-12-01")


def test_api_split_teams_assigns_team1_and_team2(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = [
        CarolsStop(id=1, name="HW-1", family_members=[], address="1 HW, IL", latitude=42.22, longitude=-88.07),
        CarolsStop(id=2, name="VH-1", family_members=[], address="2 VH, IL", latitude=42.22, longitude=-87.95),
        CarolsStop(id=3, name="HW-2", family_members=[], address="3 HW, IL", latitude=42.23, longitude=-88.06),
        CarolsStop(id=4, name="VH-2", family_members=[], address="4 VH, IL", latitude=42.23, longitude=-87.94),
    ]
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.post("/api/schedule/split_teams", json={"date": "2026-12-11"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["team1_count"] == 2
    assert data["team2_count"] == 2
    assert fake_pg.update_stop_by_id.call_count == 4


def test_sse_event_bus_and_tracker_status_etas(monkeypatch) -> None:
    bus = TrackerEventBus()
    gen = bus.subscribe(heartbeat_seconds=0.05)
    # Trigger publish from main thread after priming generator in background or verify heartbeat + message
    import threading

    def _pub() -> None:
        bus.publish("visited_toggled", {"id": 7, "visited": True})

    t = threading.Timer(0.01, _pub)
    t.start()
    chunk = next(gen)
    gen.close()
    assert chunk.startswith("data: ")
    assert "visited_toggled" in chunk

    client = app.test_client()
    status_resp = client.get("/api/tracker_status?day=Friday")
    assert status_resp.status_code == 200
    payload = status_resp.get_json()
    assert "etas" in payload
    assert "visited_today" in payload
    assert "total_today" in payload

    stream_resp = client.get("/api/stream/tracker?day=Friday", buffered=False)
    assert stream_resp.status_code == 200
    assert stream_resp.mimetype == "text/event-stream"
    first_frame = next(stream_resp.response).decode("utf-8")
    stream_resp.close()
    assert '"event": "snapshot"' in first_frame


def test_christmas_rsvp_page_renders_and_rsvp_alias_redirects() -> None:
    client = app.test_client()
    alias = client.get("/rsvp")
    assert alias.status_code == 302
    assert "/christmas-rsvp" in alias.headers["Location"]

    resp = client.get("/christmas-rsvp")
    assert resp.status_code == 200
    assert b"Christmas Celebration 2026" in resp.data
    assert b"New Hope Indian Church" in resp.data
    assert b"1401 S Lake St, Mundelein, IL 60060" in resp.data
    assert b'id="snow-canvas"' in resp.data
    assert b'name="first_name"' in resp.data
    assert b'name="last_name"' in resp.data
    assert b'name="email"' in resp.data
    assert b'name="phone"' in resp.data
    assert b'name="attendees"' in resp.data


def test_christmas_rsvp_post_saves_rsvpxmas_tag_and_deduplicates_by_phone(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = []
    fake_pg.add_stop.return_value = 77
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.post(
        "/christmas-rsvp",
        data={
            "first_name": "Hannah",
            "last_name": "Thomas",
            "email": "hannah@example.com",
            "phone": "(847) 555-3210",
            "attendees": "4",
        },
    )
    assert resp.status_code == 200
    assert b"RSVP for 4 people" in resp.data
    fake_pg.add_stop.assert_called_once_with(
        name="Hannah Thomas",
        address=None,
        family_members=None,
        contact_number="(847) 555-3210",
        email="hannah@example.com",
        prayer_request=None,
        zipcode=None,
        day=None,
        date=None,
        scheduled_time=None,
        visit_order=None,
        address_visited=False,
        referral="RSVPXMAS4",
    )

    # Repeat RSVP from the same phone number updates existing row instead of duplicating
    fake_pg.add_stop.reset_mock()
    fake_pg.get_stops.return_value = [
        CarolsStop(
            id=77,
            name="Hannah Thomas",
            family_members=[],
            address="",
            contact_number="847-555-3210",
            email_id="hannah@example.com",
            referral="RSVPXMAS4",
        )
    ]
    resp2 = client.post(
        "/christmas-rsvp",
        data={
            "first_name": "Hannah",
            "last_name": "Thomas",
            "email": "hannah@example.com",
            "phone": "(847) 555-3210",
            "attendees": "6",
        },
    )
    assert resp2.status_code == 200
    assert b"updated your Christmas Celebration 2026 RSVP" in resp2.data
    assert b"6 people" in resp2.data
    fake_pg.add_stop.assert_not_called()
    fake_pg.update_stop_by_id.assert_called_once_with(
        77,
        {
            "name": "Hannah Thomas",
            "contact_number": "(847) 555-3210",
            "referral": "RSVPXMAS6",
            "email": "hannah@example.com",
        },
    )


def test_schedule_displays_christmas_rsvps_and_excludes_from_carols_registrations(monkeypatch) -> None:
    monkeypatch.setenv("CAROLS_YEAR", "2026")
    rsvp_1 = CarolsStop(
        id=201,
        name="Hannah Thomas",
        family_members=[],
        address="",
        contact_number="(847) 555-3210",
        email_id="hannah@example.com",
        referral="RSVPXMAS4",
    )
    rsvp_2 = CarolsStop(
        id=202,
        name="Samuel Paul",
        family_members=[],
        address="",
        contact_number="(847) 555-8888",
        email_id=None,
        referral="RSVPXMAS3",
    )
    carols_home = CarolsStop(
        id=203,
        name="Daniel Rajan",
        family_members=[],
        address="742 Evergreen Terrace, Schaumburg, IL",
        zipcode="60193",
        date="2026-12-22",
        day="Tuesday",
        referral="Carols-CIC",
    )
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [rsvp_1, rsvp_2, carols_home]
        if date is None
        else ([carols_home] if date == "2026-12-22" else [])
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    sched_resp = client.get("/schedule")
    assert sched_resp.status_code == 200
    assert b"Christmas Celebration" in sched_resp.data
    assert b"New Hope Indian Church" in sched_resp.data
    assert b"1401 S Lake St, Mundelein, IL 60060" in sched_resp.data
    assert b"2 RSVPs" in sched_resp.data
    assert b"7 guests" in sched_resp.data
    assert b"Hannah Thomas" in sched_resp.data
    assert b"Samuel Paul" in sched_resp.data
    assert b"RSVPXMAS4" in sched_resp.data
    assert b"4 people attending" in sched_resp.data

    reg_list = client.get("/registrations")
    assert reg_list.status_code == 200
    assert b"Daniel Rajan" in reg_list.data
    assert b"Hannah Thomas" not in reg_list.data


def test_tracker_defaults_to_today_and_allows_choosing_scheduled_dates(monkeypatch) -> None:
    from datetime import datetime

    monkeypatch.setenv("CAROLS_YEAR", "2026")
    # Simulate today being Mon Nov 30, 2026 (unscheduled day)
    monkeypatch.setattr(web_mod, "_now_local", lambda: datetime(2026, 11, 30, 18, 0, 0))

    dec1_stop = CarolsStop(
        id=301,
        name="Samuel Family",
        family_members=["Samuel"],
        address="100 Main St, Des Plaines, IL",
        zipcode="60016",
        date="2026-12-01",
        day="Tuesday",
        visit_order=10,
        address_visited=False,
        referral="church",
    )
    dec22_stop = CarolsStop(
        id=302,
        name="Daniel Rajan",
        family_members=["Daniel", "Priya"],
        address="742 Evergreen Terrace, Schaumburg, IL",
        zipcode="60193",
        date="2026-12-22",
        day="Tuesday",
        visit_order=10,
        address_visited=True,
        referral="church",
    )
    all_stops = [dec1_stop, dec22_stop]
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        all_stops
        if date is None
        else [s for s in all_stops if s.date == date]
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()

    # 1. Default /tracker loads today's date (2026-11-30) with all scheduled dates in dropdown
    resp_today = client.get("/tracker")
    assert resp_today.status_code == 200
    html_today = resp_today.data.decode("utf-8")
    assert 'id="tracker-date-select"' in html_today
    assert '<option value="2026-11-30" selected>Today' in html_today
    assert 'value="2026-12-01"' in html_today
    assert "Des Plaines / Mount Prospect / Chicago" in html_today
    assert 'value="2026-12-22"' in html_today
    assert "Schaumburg" in html_today
    assert "There are no carols scheduled today." in html_today
    assert 'class="today-btn"' not in html_today

    # 2. Choosing a scheduled date loads that date's stops & shows quick-return Today button
    resp_dec22 = client.get("/tracker?date=2026-12-22")
    assert resp_dec22.status_code == 200
    html_dec22 = resp_dec22.data.decode("utf-8")
    assert '<option value="2026-12-22" selected>' in html_dec22
    assert "Daniel Rajan" in html_dec22
    assert "Samuel Family" not in html_dec22
    assert "Visited (Tuesday, Dec 22):" in html_dec22
    assert 'class="today-btn"' in html_dec22
    assert 'data-date="2026-12-22"' in html_dec22


def test_tracker_when_today_is_a_scheduled_date_marks_it_today_without_duplicate(monkeypatch) -> None:
    from datetime import datetime

    monkeypatch.setenv("CAROLS_YEAR", "2026")
    monkeypatch.setattr(web_mod, "_now_local", lambda: datetime(2026, 12, 1, 18, 0, 0))

    dec1_stop = CarolsStop(
        id=401,
        name="Grace Family",
        family_members=[],
        address="200 Oak St, Mount Prospect, IL",
        zipcode="60056",
        date="2026-12-01",
        day="Tuesday",
        visit_order=10,
        address_visited=False,
        referral="church",
    )
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [dec1_stop] if date in (None, "2026-12-01") else []
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.get("/tracker")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert html.count('value="2026-12-01"') == 1
    assert '<option value="2026-12-01" selected>Today · Tue, Dec 1 — Des Plaines / Mount Prospect / Chicago (1 house)</option>' in html
    assert "Grace Family" in html
    assert "Visited today:" in html


def test_tracker_split_team_date_also_renders_date_selector(monkeypatch) -> None:
    from datetime import datetime

    monkeypatch.setenv("CAROLS_YEAR", "2026")
    monkeypatch.setattr(web_mod, "_now_local", lambda: datetime(2026, 11, 30, 18, 0, 0))

    t1 = CarolsStop(
        id=501,
        name="Team One Home",
        family_members=[],
        address="10 First St, Waukegan, IL",
        date="2026-12-11",
        day="Friday",
        visit_order=10,
        address_visited=False,
        referral="TEAM1",
    )
    t2 = CarolsStop(
        id=502,
        name="Team Two Home",
        family_members=[],
        address="20 Second St, Gurnee, IL",
        date="2026-12-11",
        day="Friday",
        visit_order=20,
        address_visited=False,
        referral="TEAM2",
    )
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [t1, t2] if date in (None, "2026-12-11") else []
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.get("/tracker?date=2026-12-11")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "TEAM 1" in html
    assert "TEAM 2" in html
    assert 'id="tracker-date-select"' in html
    assert '<option value="2026-12-11" selected>' in html
    assert 'class="today-btn"' in html


def test_updated_dec15_dec16_dec21_schedule_assignments(monkeypatch) -> None:
    assert "2026-12-02" not in web_mod.CAROLS_2026_AREA_MAP
    assert "2026-12-11" not in web_mod.CAROLS_2026_AREA_MAP
    assert "2026-12-13" not in web_mod.CAROLS_2026_AREA_MAP
    assert "2026-12-16" not in web_mod.CAROLS_2026_AREA_MAP
    assert web_mod.CAROLS_2026_AREA_MAP["2026-12-12"] == "Waukegan"
    assert web_mod.CAROLS_2026_AREA_MAP["2026-12-15"] == "Palatine"
    assert web_mod.CAROLS_2026_AREA_MAP["2026-12-21"] == "Hoffman Estates"

    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [CarolsStop(id=i, name=f"Home {i}", family_members=[], address=f"{i} St, Mundelein, IL") for i in range(10)]
        if date in ("2026-12-06", "2026-12-12")
        else []
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    d_bg, day_bg, _ = web_mod._auto_assign_carols_date(city="Buffalo Grove", zipcode="60089")
    assert (d_bg, day_bg) == ("2026-12-05", "Saturday")

    d_pal, day_pal, _ = web_mod._auto_assign_carols_date(city="Palatine", zipcode="60067")
    assert (d_pal, day_pal) == ("2026-12-15", "Tuesday")

    d_pal_zip, day_pal_zip, _ = web_mod._auto_assign_carols_date(city=None, zipcode="60008")
    assert (d_pal_zip, day_pal_zip) == ("2026-12-15", "Tuesday")

    d_mun, day_mun, _ = web_mod._auto_assign_carols_date(city="Mundelein", zipcode="60060")
    assert (d_mun, day_mun) == ("2026-12-23", "Wednesday")

    d_he, day_he, _ = web_mod._auto_assign_carols_date(city="Hoffman Estates", zipcode="60169")
    assert (d_he, day_he) == ("2026-12-21", "Monday")

    d_he_zip, day_he_zip, _ = web_mod._auto_assign_carols_date(city=None, zipcode="60107")
    assert (d_he_zip, day_he_zip) == ("2026-12-21", "Monday")


def test_schedule_export_csv_only(monkeypatch) -> None:
    monkeypatch.setenv("CAROLS_YEAR", "2026")
    stop1 = CarolsStop(
        id=10,
        name="Bro. Prabhu & Sis. Jeni",
        family_members=[],
        address="3205 Trillium Cir, Rolling Meadows, IL",
        zipcode="60008",
        date="2026-12-15",
        day="Tuesday",
        visit_order=10,
        prayer_request="Confirmed",
    )
    rsvp_stop = CarolsStop(
        id=99,
        name="RSVP Guest",
        family_members=[],
        address="",
        date=None,
        referral="RSVPXMAS3",
    )
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        [stop1] if date == "2026-12-15" else ([stop1, rsvp_stop] if date is None else [])
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()

    # Schedule page exposes only CSV export links (no TXT or Excel)
    sched_resp = client.get("/schedule")
    assert sched_resp.status_code == 200
    assert b"/schedule/export?format=csv" in sched_resp.data
    assert b"Export CSV" in sched_resp.data
    assert b"Export TXT" not in sched_resp.data
    assert b"Export Excel" not in sched_resp.data
    assert b"format=txt" not in sched_resp.data
    assert b"format=xlsx" not in sched_resp.data

    # Default export returns CSV with tile title followed by address below, excluding RSVP
    default_resp = client.get("/schedule/export")
    assert default_resp.status_code == 200
    assert "text/csv" in default_resp.content_type
    default_body = default_resp.data.decode("utf-8")
    assert "Tuesday, Dec 15 · Palatine (1 house) · Santa: Siva, Praveen" in default_body
    assert "3205 Trillium Cir, Rolling Meadows, IL 60008" in default_body
    assert default_body.index("Tuesday, Dec 15 · Palatine") < default_body.index("3205 Trillium Cir, Rolling Meadows, IL 60008")
    assert "RSVP Guest" not in default_body

    # Date-filtered CSV export returns only that day
    csv_resp = client.get("/schedule/export?format=csv&date=2026-12-15")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.content_type
    csv_body = csv_resp.data.decode("utf-8")
    assert "Tuesday, Dec 15 · Palatine (1 house) · Santa: Siva, Praveen" in csv_body
    assert "3205 Trillium Cir, Rolling Meadows, IL 60008" in csv_body
    assert "Schaumburg" not in csv_body


def test_tracker_team_a_team_b_with_shared_start_and_end_homes(monkeypatch) -> None:
    from datetime import datetime

    monkeypatch.setenv("CAROLS_YEAR", "2026")
    monkeypatch.setattr(web_mod, "_now_local", lambda: datetime(2026, 12, 15, 18, 0, 0))

    stops = [
        CarolsStop(
            id=17,
            name="Bro. Prabhu & Sis. Jeni",
            family_members=[],
            address="3205 Trillium Cir, Rolling Meadows, IL",
            zipcode="60008",
            date="2026-12-15",
            day="Tuesday",
            visit_order=10,
            address_visited=False,
            referral="BOTH_START",
        ),
        CarolsStop(
            id=252,
            name="Julie Gedgaud",
            family_members=[],
            address="610 N William, Palatine, IL",
            zipcode="60067",
            date="2026-12-15",
            day="Tuesday",
            visit_order=20,
            address_visited=False,
            referral="TEAM A",
        ),
        CarolsStop(
            id=16,
            name="Bro. Jackson & Zeno",
            family_members=[],
            address="1724 Locust Pl, Apt 310, Schaumburg, IL",
            zipcode="60173",
            date="2026-12-15",
            day="Tuesday",
            visit_order=120,
            address_visited=False,
            referral="TEAM B",
        ),
        CarolsStop(
            id=26,
            name="Bro. Sree & Shobana",
            family_members=[],
            address="4724 Burr Oak Ct, Palatine, IL",
            zipcode="60067",
            date="2026-12-15",
            day="Tuesday",
            visit_order=220,
            address_visited=False,
            referral="BOTH_END",
        ),
    ]
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.side_effect = lambda date=None, **kw: (
        stops if date in (None, "2026-12-15") else []
    )
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.get("/tracker?date=2026-12-15")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "Starting Home — Both Teams" in html
    assert "TEAM A" in html
    assert "TEAM B" in html
    assert "Final Home — Both Teams" in html
    assert html.index("Bro. Prabhu &amp; Sis. Jeni") < html.index("TEAM A")
    assert html.index("TEAM B") < html.index("Bro. Sree &amp; Shobana")
    # While Starting Home is unvisited, ONLY the Starting Home twinkles as current-pending
    assert html.count('class="card pending current-pending"') == 1

    # Once Starting Home is visited, both Team A and Team B first stops twinkle simultaneously
    stops[0] = CarolsStop(
        id=17,
        name="Bro. Prabhu & Sis. Jeni",
        family_members=[],
        address="3205 Trillium Cir, Rolling Meadows, IL",
        zipcode="60008",
        date="2026-12-15",
        day="Tuesday",
        visit_order=10,
        address_visited=True,
        referral="BOTH_START",
    )
    resp2 = client.get("/tracker?date=2026-12-15")
    assert resp2.status_code == 200
    assert resp2.data.decode("utf-8").count('class="card pending current-pending"') == 2

    # Also verify /schedule renders badges and TXT export includes team labels
    sched_resp = client.get("/schedule")
    assert sched_resp.status_code == 200
    sched_html = sched_resp.data.decode("utf-8")
    assert "Starting Home · Both Teams" in sched_html
    assert "Final Home · Both Teams" in sched_html
    assert "team-badge team-a" in sched_html
    assert "team-badge team-b" in sched_html

    csv_resp = client.get("/schedule/export?format=csv&date=2026-12-15")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.content_type
    csv_text = csv_resp.data.decode("utf-8")
    assert "BOTH TEAMS · START" in csv_text
    assert "TEAM A" in csv_text
    assert "TEAM B" in csv_text
    assert "BOTH TEAMS · END" in csv_text


def test_api_split_teams_supports_shared_start_end_and_team_ab(monkeypatch) -> None:
    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = [
        CarolsStop(id=17, name="Start", family_members=[], address="Start St, IL", latitude=42.084, longitude=-88.013),
        CarolsStop(id=26, name="End", family_members=[], address="End St, IL", latitude=42.081, longitude=-88.042),
        CarolsStop(id=1, name="NE-1", family_members=[], address="1 NE, IL", latitude=42.133, longitude=-88.009),
        CarolsStop(id=2, name="NE-2", family_members=[], address="2 NE, IL", latitude=42.142, longitude=-88.010),
        CarolsStop(id=3, name="SW-1", family_members=[], address="1 SW, IL", latitude=42.060, longitude=-88.036),
        CarolsStop(id=4, name="SW-2", family_members=[], address="2 SW, IL", latitude=42.070, longitude=-88.050),
    ]
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    client = app.test_client()
    resp = client.post(
        "/api/schedule/split_teams",
        json={"date": "2026-12-15", "lock_first_id": 17, "lock_last_id": 26, "team_style": "AB"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["team1_label"] == "TEAM A"
    assert data["team2_label"] == "TEAM B"
    assert data["team1_count"] == 2
    assert data["team2_count"] == 2
    calls = {call.args[0]: call.args[1] for call in fake_pg.update_stop_by_id.call_args_list}
    assert calls[17]["referral"] == "BOTH_START"
    assert calls[17]["visit_order"] == 10
    assert calls[26]["referral"] == "BOTH_END"
    assert calls[26]["visit_order"] == 60
    assert {calls[i]["referral"] for i in (1, 2, 3, 4)} == {"TEAM A", "TEAM B"}


def test_dec19_newhope_registration_form_saves_xmasnh26_and_supports_name_lookup(monkeypatch) -> None:
    monkeypatch.setenv("CAROLS_YEAR", "2026")
    assert web_mod._parse_xmasnh26_headcount("XMASNH26") == 1
    assert web_mod._parse_xmasnh26_headcount("XMASNH26-4") == 4

    client = app.test_client()
    get_resp = client.get("/registration")
    assert get_resp.status_code == 200
    assert b"Dec 19, 2026" in get_resp.data
    assert b"Christmas Celebration" in get_resp.data
    assert b"New Hope Indian Church" in get_resp.data
    assert b"1401 S Lake St, Mundelein, IL 60060" in get_resp.data
    assert b'id="snow-canvas"' in get_resp.data
    assert b'id="lookup-panel"' in get_resp.data
    # Removed unnecessary fields
    assert b'name="attendees"' not in get_resp.data
    assert b'name="invited_by"' not in get_resp.data
    assert b'name="prayer_request"' not in get_resp.data

    fake_pg = MagicMock(spec=PostgresDataSource)
    fake_pg.get_stops.return_value = []
    fake_pg.add_stop.return_value = 301
    monkeypatch.setattr(web_mod, "data_source", fake_pg)

    post_resp = client.post(
        "/registration",
        data={
            "first_name": "Samuel",
            "last_name": "Mathew",
            "phone": "(847) 555-4455",
            "email": "samuel@example.com",
        },
    )
    assert post_resp.status_code == 200
    assert b"Dec 19 Christmas Celebration at New Hope Indian Church is confirmed" in post_resp.data
    fake_pg.add_stop.assert_called_once_with(
        name="Samuel Mathew",
        address=None,
        family_members=None,
        contact_number="(847) 555-4455",
        email="samuel@example.com",
        prayer_request=None,
        zipcode=None,
        day=None,
        date=None,
        scheduled_time=None,
        visit_order=None,
        address_visited=False,
        referral="XMASNH26",
    )

    # Deduplication by phone updates existing XMASNH26 registration instead of duplicating
    nh_entry = CarolsStop(
        id=301,
        name="Samuel Mathew",
        family_members=[],
        address="",
        contact_number="(847) 555-4455",
        email_id="samuel@example.com",
        prayer_request=None,
        referral="XMASNH26",
    )
    rsvp_entry = CarolsStop(
        id=302,
        name="Samantha Thomas",
        family_members=[],
        address="",
        contact_number="(847) 555-9900",
        email_id="samantha@example.com",
        referral="RSVPXMAS3",
    )
    carols_entry = CarolsStop(
        id=303,
        name="Bro. Pandi & Sis. Sinduja",
        family_members=[],
        address="123 Oak Ln, Buffalo Grove, IL",
        zipcode="60089",
        contact_number="(847) 555-1111",
        email_id="pandi@example.com",
        date="2026-12-05",
        referral="church",
    )
    fake_pg.add_stop.reset_mock()
    fake_pg.get_stops.return_value = [nh_entry, rsvp_entry, carols_entry]
    upd_resp = client.post(
        "/registration",
        data={
            "first_name": "Samuel",
            "last_name": "Mathew",
            "phone": "847-555-4455",
            "email": "samuel.new@example.com",
            "autofill_address": "123 Oak Ln, Buffalo Grove, IL",
            "autofill_zipcode": "60089",
        },
    )
    assert upd_resp.status_code == 200
    assert b"has been updated" in upd_resp.data
    fake_pg.add_stop.assert_not_called()
    fake_pg.update_stop_by_id.assert_called_once_with(
        301,
        {
            "name": "Samuel Mathew",
            "contact_number": "847-555-4455",
            "referral": "XMASNH26",
            "email": "samuel.new@example.com",
            "address": "123 Oak Ln, Buffalo Grove, IL",
            "zipcode": "60089",
        },
    )

    # Smart name lookup API: requires >= 4 chars, returns matching existing people to auto-fill
    short_lookup = client.get("/api/registration/lookup?q=Sam")
    assert short_lookup.status_code == 200
    assert short_lookup.get_json()["matches"] == []

    lookup_resp = client.get("/api/registration/lookup?q=Samu")
    assert lookup_resp.status_code == 200
    matches = lookup_resp.get_json()["matches"]
    assert len(matches) == 1
    assert matches[0]["first_name"] == "Samuel"
    assert matches[0]["last_name"] == "Mathew"
    assert matches[0]["phone"] == "(847) 555-4455"
    assert matches[0]["email"] == "samuel@example.com"

    # Carols / Church List record keeps full name in first_name, leaves last_name empty, and includes address/zipcode
    carols_lookup = client.get("/api/registration/lookup?q=Pandi")
    assert carols_lookup.status_code == 200
    carols_matches = carols_lookup.get_json()["matches"]
    assert len(carols_matches) == 1
    assert carols_matches[0]["first_name"] == "Bro. Pandi & Sis. Sinduja"
    assert carols_matches[0]["last_name"] == ""
    assert carols_matches[0]["address"] == "123 Oak Ln, Buffalo Grove, IL"
    assert carols_matches[0]["zipcode"] == "60089"

    # Submitting with hidden autofill address/zipcode stores them in the DB behind the scenes
    fake_pg.add_stop.reset_mock()
    autofill_post = client.post(
        "/registration",
        data={
            "first_name": "Bro. Pandi & Sis. Sinduja",
            "last_name": "",
            "phone": "(847) 555-1111",
            "email": "pandi@example.com",
            "autofill_address": "123 Oak Ln, Buffalo Grove, IL",
            "autofill_zipcode": "60089",
        },
    )
    assert autofill_post.status_code == 200
    fake_pg.add_stop.assert_called_once_with(
        name="Bro. Pandi & Sis. Sinduja",
        address="123 Oak Ln, Buffalo Grove, IL",
        family_members=None,
        contact_number="(847) 555-1111",
        email="pandi@example.com",
        prayer_request=None,
        zipcode="60089",
        day=None,
        date=None,
        scheduled_time=None,
        visit_order=None,
        address_visited=False,
        referral="XMASNH26",
    )

    rsvp_lookup = client.get("/api/registration/lookup?q=Sama")
    assert rsvp_lookup.status_code == 200
    rsvp_matches = rsvp_lookup.get_json()["matches"]
    assert len(rsvp_matches) == 1
    assert rsvp_matches[0]["name"] == "Samantha Thomas"
    assert rsvp_matches[0]["source"] == "Christmas RSVP"

    # Schedule shows dedicated Dec 19 · New Hope (XMASNH26) tile & excludes from Carols /registrations
    fake_pg.get_stops.side_effect = lambda date=None, **kw: ([nh_entry] if date is None else [])
    sched_resp = client.get("/schedule")
    assert sched_resp.status_code == 200
    assert b"Dec 19 \xc2\xb7 New Hope (XMASNH26)" in sched_resp.data
    assert b"xmas-newhope-2026" in sched_resp.data
    assert b"Samuel Mathew" in sched_resp.data
    assert b"XMASNH26" in sched_resp.data
    assert b"1 Registration" in sched_resp.data

    reg_list = client.get("/registrations")
    assert reg_list.status_code == 200
    assert b"Samuel Mathew" not in reg_list.data

    csv_resp = client.get("/schedule/export?date=xmas-newhope-2026&format=csv")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.content_type
    csv_text = csv_resp.data.decode("utf-8")
    assert "Samuel Mathew" in csv_text
    assert "XMASNH26" in csv_text







