"""
The HR-Pulse link, RotaPulse's side (Phase 1, 10 December 2026).

Contract: hrpulse docs/rotapulse-link-brief.md section 11. HR-Pulse drives;
RotaPulse answers /internal/link/status, /snapshot, /apply and /state, pokes
HR-Pulse after leave changes at a LINKED venue, shows the mode pill and the
link page, and tags each person on the Staff page.
"""

import json
from datetime import timedelta

import pytest

from app import config, db as db_module, hrpulse_link
from app.uk_time import uk_today
from tests.conftest import TEST_PUB_ID, create_active_staff, login_as_person, login_as_pub

AUTH = {"Authorization": "Bearer test-secret"}
MON_TO_FRI = '{"mon":true,"tue":true,"wed":true,"thu":true,"fri":true,"sat":false,"sun":false}'


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(config, "INTERNAL_API_SECRET", "test-secret")


@pytest.fixture
def pokes(monkeypatch):
    """Records the pub_ids HR-Pulse would have been poked for, synchronously."""
    sent = []
    monkeypatch.setattr(hrpulse_link, "_dispatch", lambda pub_id: sent.append(pub_id))
    return sent


def _q(app, sql, args=()):
    with app.app_context():
        return db_module.get_db().execute(sql, args).fetchall()


def _x(app, sql, args=()):
    with app.app_context():
        conn = db_module.get_db()
        conn.execute(sql, args)
        conn.commit()


def _staff(app, venue, name="Sam Jones", email=None):
    person_id, membership_id, email = create_active_staff(app, venue["id"], name=name, email=email)
    _x(app, "UPDATE rota_staff_detail SET availability = ? WHERE venue_membership_id = ?",
       (MON_TO_FRI, membership_id))
    return person_id, membership_id


def _link(app, venue, linked=1, available=1, linking=0, error=None):
    _x(app, """UPDATE venue_settings SET hrpulse_linked = ?, hrpulse_available = ?, hrpulse_linking = ?,
               hrpulse_link_error = ? WHERE venue_id = ?""", (linked, available, linking, error, venue["id"]))


def _leave(app, venue, person_id, start, end, status="approved", days=None, leave_type="paid"):
    with app.app_context():
        conn = db_module.get_db()
        cur = conn.execute(
            """INSERT INTO leave_request (person_id, venue_id, start_date, end_date, status, leave_type, days_counted)
               VALUES (?, ?, ?, ?, ?, ?, ?)""", (person_id, venue["id"], start, end, status, leave_type, days))
        conn.commit()
        return cur.lastrowid


def _plan(venue, plan_id="plan-1", **extra):
    body = {"pub_id": venue["pub_id"], "venue_id": venue["id"], "plan_id": plan_id, "company_id": 7,
            "holiday_year_start": "04-01", "hr_link_url": "https://hr.example/settings/link",
            "members": [], "create": [], "leave_in": []}
    body.update(extra)
    return body


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("method,path", [
    ("get", f"/internal/link/status?pub_id={TEST_PUB_ID}"),
    ("get", f"/internal/link/snapshot?pub_id={TEST_PUB_ID}&venue_id=1"),
    ("post", "/internal/link/apply"),
    ("post", "/internal/link/state"),
])
def test_every_link_endpoint_needs_the_bearer_secret(client, venue, method, path):
    resp = getattr(client, method)(path, json={"pub_id": TEST_PUB_ID})
    assert resp.status_code == 401
    resp = getattr(client, method)(path, json={"pub_id": TEST_PUB_ID}, headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


def test_unset_secret_fails_closed(client, venue, monkeypatch):
    monkeypatch.setattr(config, "INTERNAL_API_SECRET", None)
    resp = client.get(f"/internal/link/status?pub_id={TEST_PUB_ID}", headers={"Authorization": "Bearer None"})
    assert resp.status_code == 401


# --------------------------------------------------------------------------- #
# 1. status
# --------------------------------------------------------------------------- #

def test_status_lists_venues_with_real_access(app, client, venue):
    resp = client.get(f"/internal/link/status?pub_id={TEST_PUB_ID}", headers=AUTH)
    assert resp.json == {"venues": [{"venue_id": venue["id"], "name": "Test Venue", "active": True}]}

    _x(app, "UPDATE rota_subscription SET plan = 'inactive' WHERE venue_id = ?", (venue["id"],))
    assert client.get(f"/internal/link/status?pub_id={TEST_PUB_ID}", headers=AUTH).json["venues"][0]["active"] is False

    # Comped counts as access, exactly as it does for the screens.
    _x(app, "UPDATE rota_subscription SET subscription_status = 'comp' WHERE venue_id = ?", (venue["id"],))
    assert client.get(f"/internal/link/status?pub_id={TEST_PUB_ID}", headers=AUTH).json["venues"][0]["active"] is True


def test_status_for_a_pub_with_no_venue_is_an_empty_list(client, venue):
    assert client.get("/internal/link/status?pub_id=9999", headers=AUTH).json == {"venues": []}


# --------------------------------------------------------------------------- #
# 2. snapshot
# --------------------------------------------------------------------------- #

def test_snapshot_404s_for_another_pubs_venue(client, venue):
    assert client.get(f"/internal/link/snapshot?pub_id=9999&venue_id={venue['id']}", headers=AUTH).status_code == 404


def test_snapshot_shape_allowance_and_approved_leave_only(app, client, venue):
    person_id, membership_id = _staff(app, venue, "Sam Jones", "sam@example.com")
    _x(app, "UPDATE rota_staff_detail SET start_date = '2020-05-01', home_address = '1 High St' "
            "WHERE venue_membership_id = ?", (membership_id,))
    year_start = date_year_start = uk_today().replace(month=1, day=1)
    _x(app, "INSERT INTO leave_carry_over (venue_membership_id, year_start_date, days) VALUES (?, ?, 2.5)",
       (membership_id, date_year_start.isoformat()))
    approved = _leave(app, venue, person_id, "2025-03-03", "2025-03-04", days=2)
    _leave(app, venue, person_id, "2025-06-02", "2025-06-02", status="pending")
    _leave(app, venue, person_id, "2025-07-07", "2025-07-07", status="declined")
    sick = _leave(app, venue, person_id, "2025-08-04", "2025-08-05", leave_type="sick")   # no frozen count

    erased_pid, erased_mid = _staff(app, venue, "Gone Person")
    _leave(app, venue, erased_pid, "2025-03-03", "2025-03-03", days=1)
    _x(app, "UPDATE person SET erased_at = datetime('now') WHERE id = ?", (erased_pid,))

    body = client.get(f"/internal/link/snapshot?pub_id={TEST_PUB_ID}&venue_id={venue['id']}", headers=AUTH).json
    assert body["venue_id"] == venue["id"] and body["name"] == "Test Venue" and body["active"] is True
    assert body["holiday_year_start"] == "01-01"
    assert body["year_start"] == year_start.isoformat()
    assert body["leave_figures_provisional"] is False

    by_id = {m["membership_id"]: m for m in body["members"]}
    assert erased_mid not in by_id
    assert by_id[venue["owner_membership_id"]]["is_owner"] is True
    sam = by_id[membership_id]
    assert set(sam) == {"membership_id", "person_id", "name", "email", "mobile", "date_of_birth", "start_date",
                        "home_address", "hourly_pay_rate", "status", "is_owner", "hr_link_status",
                        "hrpulse_person_id", "leave_off", "allowance_days", "allowance_is_override",
                        "carried_over_days"}
    assert sam["email"] == "sam@example.com" and sam["start_date"] == "2020-05-01"
    assert sam["status"] == "active" and sam["is_owner"] is False and sam["hr_link_status"] is None
    # 5 days a week on the 28/5 defaults: the same 28 the Leave screen shows.
    assert sam["allowance_days"] == 28.0 and sam["allowance_is_override"] is False
    assert sam["carried_over_days"] == 2.5 and sam["leave_off"] is False

    leave_ids = {row["leave_id"]: row for row in body["leave"]}
    assert set(leave_ids) == {approved, sick}       # approved only; the erased person's leave is gone
    assert leave_ids[approved] == {"leave_id": approved, "membership_id": membership_id,
                                   "start_date": "2025-03-03", "end_date": "2025-03-04",
                                   "leave_type": "paid", "days": 2.0}
    assert leave_ids[sick]["days"] == 2.0 and leave_ids[sick]["leave_type"] == "sick"   # counted live


def test_snapshot_override_and_leave_off(app, client, venue):
    _p, overridden = _staff(app, venue, "Override Person")
    _x(app, "UPDATE rota_staff_detail SET allowance_days = 20 WHERE venue_membership_id = ?", (overridden,))
    _p2, casual = _staff(app, venue, "Casual Person")
    _x(app, "UPDATE rota_staff_detail SET leave_off = 1 WHERE venue_membership_id = ?", (casual,))
    by_id = {m["membership_id"]: m for m in client.get(
        f"/internal/link/snapshot?pub_id={TEST_PUB_ID}&venue_id={venue['id']}", headers=AUTH).json["members"]}
    assert by_id[overridden]["allowance_days"] == 20.0 and by_id[overridden]["allowance_is_override"] is True
    assert by_id[casual]["leave_off"] is True and by_id[casual]["allowance_days"] is None


# --------------------------------------------------------------------------- #
# 3. apply
# --------------------------------------------------------------------------- #

def test_apply_updates_creates_and_copies_leave_in_one_go(app, client, venue, pokes):
    person_id, membership_id = _staff(app, venue, "Sam Jones", "sam@example.com")
    _x(app, "UPDATE rota_staff_detail SET usual_daily_hours = 8 WHERE venue_membership_id = ?", (membership_id,))
    _p, rota_only = _staff(app, venue, "Self Employed")

    body = _plan(venue, members=[
        {"membership_id": membership_id, "hr_link_status": "both", "hrpulse_person_id": 501,
         "updates": {"name": "Samuel Jones", "email": "SAM.J@Example.com", "start_date": "2021-02-01"},
         "allowance_days": 25},
        {"membership_id": rota_only, "hr_link_status": "rota_only", "hrpulse_person_id": None, "updates": {}},
    ], create=[
        {"hrpulse_person_id": 777, "name": "New Starter", "email": "New@Example.com", "mobile": "07700900000",
         "date_of_birth": "1999-01-02", "start_date": "2027-01-04", "home_address": "2 Low Rd"},
    ], leave_in=[
        {"ref": "hr-1", "membership_id": membership_id, "start_date": "2026-02-02", "end_date": "2026-02-03",
         "leave_type": "paid", "days": 2},
        {"ref": "hr-2", "hrpulse_person_id": 777, "start_date": "2026-03-02", "end_date": "2026-03-02",
         "leave_type": "unpaid", "days": 1},
    ])
    resp = client.post("/internal/link/apply", json=body, headers=AUTH)
    assert resp.status_code == 200, resp.json
    out = resp.json
    assert out["ok"] is True
    assert [c["hrpulse_person_id"] for c in out["created"]] == [777]
    assert [r["ref"] for r in out["leave_in"]] == ["hr-1", "hr-2"]

    person = _q(app, "SELECT * FROM person WHERE id = ?", (person_id,))[0]
    assert person["name"] == "Samuel Jones" and person["email"] == "sam.j@example.com"
    detail = _q(app, "SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?", (membership_id,))[0]
    assert detail["start_date"] == "2021-02-01" and float(detail["allowance_days"]) == 25
    m = _q(app, "SELECT * FROM venue_membership WHERE id = ?", (membership_id,))[0]
    assert m["hr_link_status"] == "both" and m["hrpulse_person_id"] == 501
    assert _q(app, "SELECT hr_link_status FROM venue_membership WHERE id = ?", (rota_only,))[0][0] == "rota_only"

    # The new starter: active member, staff level, invited but never sent.
    new = out["created"][0]
    p = _q(app, "SELECT * FROM person WHERE id = ?", (new["person_id"],))[0]
    assert p["email"] == "new@example.com" and p["date_of_birth"] == "1999-01-02"
    nm = _q(app, "SELECT * FROM venue_membership WHERE id = ?", (new["membership_id"],))[0]
    assert nm["status"] == "active" and nm["hr_link_status"] == "both" and nm["hrpulse_person_id"] == 777
    access = _q(app, "SELECT * FROM app_access WHERE venue_membership_id = ?", (new["membership_id"],))
    assert len(access) == 1
    assert access[0]["permission_level"] == "staff" and access[0]["status"] == "invited"
    assert access[0]["invite_token_hash"] is None and access[0]["invited_at"] is None
    nd = _q(app, "SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?", (new["membership_id"],))[0]
    assert nd["start_date"] == "2027-01-04" and nd["home_address"] == "2 Low Rd"

    leave = {r["id"]: r for r in _q(app, "SELECT * FROM leave_request WHERE note = 'Copied from HR-Pulse when linking'")}
    first = leave[out["leave_in"][0]["leave_id"]]
    assert first["status"] == "approved" and float(first["days_counted"]) == 2
    assert float(first["hours_counted"]) == 16.0          # 2 days x their usual 8 hours
    second = leave[out["leave_in"][1]["leave_id"]]
    assert second["person_id"] == new["person_id"] and second["leave_type"] == "unpaid"

    settings = _q(app, "SELECT * FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0]
    assert settings["holiday_year_start_date"] == "04-01"
    assert settings["hrpulse_linked"] == 1 and settings["hrpulse_available"] == 1
    assert settings["hrpulse_linking"] == 0 and settings["hrpulse_company_id"] == 7
    assert settings["hrpulse_link_url"] == "https://hr.example/settings/link"
    assert settings["hrpulse_synced_at"]

    changes = {(r["membership_id"], r["field"]): r for r in _q(app, "SELECT * FROM hrpulse_link_change")}
    assert changes[(membership_id, "name")]["old_value"] == "Sam Jones"
    assert changes[(membership_id, "name")]["new_value"] == "Samuel Jones"
    assert changes[(membership_id, "allowance_days")]["new_value"] == "25.0"
    assert changes[(None, "holiday_year_start")]["old_value"] == "01-01"
    assert (new["membership_id"], "created") in changes
    assert all(r["plan_id"] == "plan-1" for r in changes.values())
    assert pokes == []          # HR-Pulse drove this; no poke back


def test_apply_is_idempotent_on_plan_id(app, client, venue):
    _p, membership_id = _staff(app, venue)
    body = _plan(venue, members=[{"membership_id": membership_id, "hr_link_status": "both",
                                  "hrpulse_person_id": 9, "updates": {"name": "Renamed"}}],
                 create=[{"hrpulse_person_id": 10, "name": "Once Only"}],
                 leave_in=[{"ref": "a", "membership_id": membership_id, "start_date": "2026-01-05",
                            "end_date": "2026-01-05", "leave_type": "paid", "days": 1}])
    first = client.post("/internal/link/apply", json=body, headers=AUTH)
    counts = [len(_q(app, f"SELECT * FROM {t}")) for t in ("person", "leave_request", "hrpulse_link_change")]
    second = client.post("/internal/link/apply", json=body, headers=AUTH)
    assert second.status_code == 200 and second.json == first.json
    assert [len(_q(app, f"SELECT * FROM {t}")) for t in ("person", "leave_request", "hrpulse_link_change")] == counts
    assert len(_q(app, "SELECT * FROM hrpulse_link_apply")) == 1


def test_apply_refuses_a_membership_from_another_venue_and_writes_nothing(app, client, venue):
    _p, membership_id = _staff(app, venue)
    with app.app_context():
        conn = db_module.get_db()
        other = conn.execute("INSERT INTO venue (pub_id, name, slug) VALUES (77, 'Other', 'other')").lastrowid
        pid = conn.execute("INSERT INTO person (name) VALUES ('Stranger')").lastrowid
        foreign = conn.execute("INSERT INTO venue_membership (person_id, venue_id) VALUES (?, ?)",
                               (pid, other)).lastrowid
        conn.commit()
    body = _plan(venue, members=[
        {"membership_id": membership_id, "hr_link_status": "both", "hrpulse_person_id": 1,
         "updates": {"name": "Changed"}},
        {"membership_id": foreign, "hr_link_status": "both", "hrpulse_person_id": 2, "updates": {}},
    ])
    resp = client.post("/internal/link/apply", json=body, headers=AUTH)
    assert resp.status_code == 400
    assert _q(app, "SELECT name FROM person WHERE id = ?", (_p,))[0][0] != "Changed"
    assert _q(app, "SELECT * FROM hrpulse_link_apply") == []
    assert _q(app, "SELECT * FROM hrpulse_link_change") == []
    assert _q(app, "SELECT hrpulse_linked FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 0


def test_apply_with_unknown_leave_person_rolls_everything_back(app, client, venue):
    _p, membership_id = _staff(app, venue)
    body = _plan(venue, members=[{"membership_id": membership_id, "hr_link_status": "both",
                                  "hrpulse_person_id": 1, "updates": {"name": "Changed"}}],
                 leave_in=[{"ref": "x", "hrpulse_person_id": 4040, "start_date": "2026-01-05",
                            "end_date": "2026-01-05", "leave_type": "paid", "days": 1}])
    assert client.post("/internal/link/apply", json=body, headers=AUTH).status_code == 400
    assert _q(app, "SELECT name FROM person WHERE id = ?", (_p,))[0][0] != "Changed"
    assert _q(app, "SELECT * FROM hrpulse_link_change") == []


def test_apply_refuses_creating_past_the_staff_cap(app, client, venue, monkeypatch):
    from app import billing

    _staff(app, venue, "One")
    _staff(app, venue, "Two")
    monkeypatch.setattr(billing, "effective_max_staff", lambda: 3)
    from app import internal
    monkeypatch.setattr(internal, "effective_max_staff", lambda: 3)
    body = _plan(venue, create=[{"hrpulse_person_id": 1, "name": "Three"}, {"hrpulse_person_id": 2, "name": "Four"}])
    resp = client.post("/internal/link/apply", json=body, headers=AUTH)
    assert resp.status_code == 409 and resp.json["error"] == "staff_cap"
    assert _q(app, "SELECT * FROM person WHERE name IN ('Three', 'Four')") == []
    # One fits.
    body = _plan(venue, plan_id="plan-2", create=[{"hrpulse_person_id": 1, "name": "Three"}])
    assert client.post("/internal/link/apply", json=body, headers=AUTH).status_code == 200


def test_apply_never_creates_the_owners_staff_record(app, client, venue):
    body = _plan(venue, members=[{"membership_id": venue["owner_membership_id"], "hr_link_status": "both",
                                  "hrpulse_person_id": 3, "updates": {"start_date": "2019-01-01"}}])
    assert client.post("/internal/link/apply", json=body, headers=AUTH).status_code == 200
    assert _q(app, "SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?",
              (venue["owner_membership_id"],)) == []


# --------------------------------------------------------------------------- #
# 4. state
# --------------------------------------------------------------------------- #

def test_state_upserts_and_sets_people_ids(app, client, venue):
    _p, membership_id = _staff(app, venue)
    payload = {"pub_id": TEST_PUB_ID, "venue_id": venue["id"], "company_id": 5, "linked": True,
               "available": True, "linking": False, "error": None, "synced_at": "2026-12-10T14:30:00+00:00",
               "hr_link_url": "https://hr.example/link",
               "people": [{"membership_id": membership_id, "hrpulse_person_id": 88, "hr_link_status": "both"}]}
    for _ in range(2):
        assert client.post("/internal/link/state", json=payload, headers=AUTH).status_code == 200
    s = _q(app, "SELECT * FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0]
    assert (s["hrpulse_linked"], s["hrpulse_available"], s["hrpulse_company_id"]) == (1, 1, 5)
    assert s["hrpulse_link_url"] == "https://hr.example/link"
    m = _q(app, "SELECT * FROM venue_membership WHERE id = ?", (membership_id,))[0]
    assert (m["hr_link_status"], m["hrpulse_person_id"]) == ("both", 88)

    # Unlinking keeps the people ids.
    payload.update(linked=False, people=[{"membership_id": membership_id, "hrpulse_person_id": None,
                                          "hr_link_status": None}])
    client.post("/internal/link/state", json=payload, headers=AUTH)
    m = _q(app, "SELECT * FROM venue_membership WHERE id = ?", (membership_id,))[0]
    assert m["hrpulse_person_id"] == 88 and m["hr_link_status"] is None
    assert _q(app, "SELECT hrpulse_linked FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 0


def test_state_without_a_venue_reaches_every_venue_of_the_pub(app, client, venue):
    resp = client.post("/internal/link/state", json={"pub_id": TEST_PUB_ID, "venue_id": None, "available": True,
                                                     "linked": False, "linking": False}, headers=AUTH)
    assert resp.status_code == 200
    assert _q(app, "SELECT hrpulse_available FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 1


def test_state_refuses_a_foreign_venue_or_membership(app, client, venue):
    assert client.post("/internal/link/state", json={"pub_id": 9999, "venue_id": venue["id"]},
                       headers=AUTH).status_code == 404
    assert client.post("/internal/link/state", json={
        "pub_id": TEST_PUB_ID, "venue_id": venue["id"],
        "people": [{"membership_id": 98765, "hrpulse_person_id": 1, "hr_link_status": "both"}]},
        headers=AUTH).status_code == 400


# --------------------------------------------------------------------------- #
# 5. the poke
# --------------------------------------------------------------------------- #

def _future(days):
    return (uk_today() + timedelta(days=days)).isoformat()


def test_no_poke_while_standalone(app, client, venue, pokes):
    person_id, _m = _staff(app, venue)
    login_as_pub(client, TEST_PUB_ID)
    client.post(f"/v/{venue['slug']}/rota/leave/create",
                data={"person_id": person_id, "start_date": _future(10), "end_date": _future(11)})
    assert _q(app, "SELECT COUNT(*) FROM leave_request")[0][0] == 1
    assert pokes == []


def test_every_leave_write_site_pokes_when_linked(app, client, venue, pokes):
    person_id, membership_id = _staff(app, venue)
    _link(app, venue)
    login_as_pub(client, TEST_PUB_ID)
    slug = venue["slug"]

    client.post(f"/v/{slug}/rota/leave/create",
                data={"person_id": person_id, "start_date": _future(10), "end_date": _future(11)})
    assert pokes == [TEST_PUB_ID]

    pending = _leave(app, venue, person_id, _future(20), _future(20), status="pending")
    client.post(f"/v/{slug}/rota/leave/{pending}/approve")
    assert len(pokes) == 2

    client.post(f"/v/{slug}/rota/leave/{pending}/decline")       # cancel approved leave
    assert len(pokes) == 3

    client.post(f"/v/{slug}/rota/leave/history",
                data={"person_id": person_id, "start_date_0": "2026-01-05", "end_date_0": "2026-01-06"})
    assert len(pokes) == 4

    client.post(f"/v/{slug}/rota/leave/bulk", data={"start_date": _future(40), "end_date": _future(41)})
    assert len(pokes) == 5

    # Allowance and carry-over: only for an In-both member, and only when they change.
    edit = {"name": "Staff Person", "allowance_days": "", "carried_over_days": ""}
    client.post(f"/v/{slug}/admin/staff/{membership_id}/edit", data={**edit, "allowance_days": "22"})
    assert len(pokes) == 5                                       # not placed yet: no poke
    _x(app, "UPDATE venue_membership SET hr_link_status = 'both' WHERE id = ?", (membership_id,))
    client.post(f"/v/{slug}/admin/staff/{membership_id}/edit", data={**edit, "allowance_days": "22"})
    assert len(pokes) == 5                                       # unchanged: no poke
    client.post(f"/v/{slug}/admin/staff/{membership_id}/edit", data={**edit, "allowance_days": "24"})
    assert len(pokes) == 6
    client.post(f"/v/{slug}/admin/staff/{membership_id}/edit",
                data={**edit, "allowance_days": "24", "carried_over_days": "3"})
    assert len(pokes) == 7
    assert set(pokes) == {TEST_PUB_ID}


def test_the_poke_posts_to_hrpulse_and_swallows_failures(monkeypatch):
    calls = []

    def fake_post(path, payload):
        calls.append((path, payload))
        raise RuntimeError("HR-Pulse is down")

    monkeypatch.setattr(hrpulse_link, "_post", fake_post)
    hrpulse_link._send_changed(42)            # must not raise
    assert calls == [("/internal/link/rotapulse-changed", {"pub_id": 42})]


# --------------------------------------------------------------------------- #
# The pill, the link page and the staff tags
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("state,expected", [
    (dict(linked=1, available=1), "Linked with HR-Pulse"),
    (dict(linked=1, available=0), "Link paused — HR-Pulse subscription ended"),
    (dict(linked=1, available=1, error="2 holiday records failed"), "Link needs attention"),
    (dict(linked=0, available=1, linking=1), "Linking in progress — nothing is shared yet"),
    (dict(linked=0, available=1), "Not linked to HR-Pulse"),
    (dict(linked=0, available=0), "Standalone"),
])
def test_pill_wording_for_the_owner(app, client, venue, state, expected):
    _link(app, venue, **state)
    login_as_pub(client, TEST_PUB_ID)
    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert f'>{expected}</a>' in html


def test_managers_see_the_pill_but_not_standalone(app, client, venue):
    person_id, _m = create_active_staff(app, venue["id"], name="Manager Person", permission_level="rota_admin")[:2]
    login_as_person(client, person_id)
    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert "pp-link pp-link-" not in html
    _link(app, venue, linked=1, available=1)
    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert ">Linked with HR-Pulse</a>" in html


def test_staff_never_see_the_pill(app, client, venue):
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Plain Staff")
    _link(app, venue, linked=1, available=1)
    login_as_person(client, person_id)
    html = client.get(f"/v/{venue['slug']}/staff/").get_data(as_text=True)
    assert "pp-link pp-link-" not in html and "HR-Pulse" not in html


def test_link_page_for_owner_and_manager(app, client, venue):
    login_as_pub(client, TEST_PUB_ID)
    html = client.get(f"/v/{venue['slug']}/admin/settings/hrpulse").get_data(as_text=True)
    assert "Linking is started from HR-Pulse" in html and "Add HR-Pulse" in html and "25%" in html

    _x(app, "UPDATE venue_settings SET hrpulse_link_url = 'https://hr.example/link', "
            "hrpulse_synced_at = '2026-12-10T14:30:00+00:00' WHERE venue_id = ?", (venue["id"],))
    _link(app, venue, linked=1, available=1)
    html = client.get(f"/v/{venue['slug']}/admin/settings/hrpulse").get_data(as_text=True)
    assert 'href="https://hr.example/link"' in html
    assert "10 December 2026, 14:30" in html            # 14:30 UTC is 14:30 in December
    assert "Unlink" in html and "Add HR-Pulse" not in html

    person_id, _m, _e = create_active_staff(app, venue["id"], name="Manager Person", permission_level="rota_admin")
    login_as_person(client, person_id)
    html = client.get(f"/v/{venue['slug']}/admin/settings/hrpulse").get_data(as_text=True)
    assert "Only the account owner can unlink." in html
    assert 'action="/v/testvenue/admin/settings/hrpulse/unlink"' not in html


def test_unlink_calls_hrpulse_and_unlinks_locally(app, client, venue, monkeypatch):
    calls = []

    class Ok:
        status_code = 200

    monkeypatch.setattr(hrpulse_link, "_post", lambda path, payload: calls.append((path, payload)) or Ok())
    _link(app, venue, linked=1, available=1)
    _p, membership_id = _staff(app, venue)
    _x(app, "UPDATE venue_membership SET hrpulse_person_id = 5, hr_link_status = 'both' WHERE id = ?",
       (membership_id,))
    login_as_pub(client, TEST_PUB_ID)
    html = client.post(f"/v/{venue['slug']}/admin/settings/hrpulse/unlink", follow_redirects=True).get_data(as_text=True)
    assert calls == [("/internal/link/unlink", {"pub_id": TEST_PUB_ID})]
    assert "Unlinked from HR-Pulse" in html
    assert _q(app, "SELECT hrpulse_linked FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 0
    assert _q(app, "SELECT hrpulse_person_id FROM venue_membership WHERE id = ?", (membership_id,))[0][0] == 5


def test_a_failed_unlink_says_so_and_changes_nothing(app, client, venue):
    _link(app, venue, linked=1, available=1)      # conftest's _post refuses: HR-Pulse unreachable
    login_as_pub(client, TEST_PUB_ID)
    html = client.post(f"/v/{venue['slug']}/admin/settings/hrpulse/unlink", follow_redirects=True).get_data(as_text=True)
    assert "Couldn&#39;t reach HR-Pulse" in html or "Couldn't reach HR-Pulse" in html
    assert _q(app, "SELECT hrpulse_linked FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 1


def test_managers_cannot_unlink(app, client, venue):
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Manager Person", permission_level="rota_admin")
    _link(app, venue, linked=1, available=1)
    login_as_person(client, person_id)
    client.post(f"/v/{venue['slug']}/admin/settings/hrpulse/unlink")
    assert _q(app, "SELECT hrpulse_linked FROM venue_settings WHERE venue_id = ?", (venue["id"],))[0][0] == 1


def test_staff_tags_and_note_only_when_linked(app, client, venue):
    _p1, both = _staff(app, venue, "Both Person")
    _p2, rota = _staff(app, venue, "Rota Person")
    _staff(app, venue, "Unplaced Person")
    _x(app, "UPDATE venue_membership SET hr_link_status = 'both' WHERE id = ?", (both,))
    _x(app, "UPDATE venue_membership SET hr_link_status = 'rota_only' WHERE id = ?", (rota,))
    login_as_pub(client, TEST_PUB_ID)

    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert ">In both<" not in html and "Linked with HR-Pulse — holiday" not in html

    _link(app, venue, linked=1, available=1)
    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert "Linked with HR-Pulse — holiday booked here also shows in HR-Pulse." in html
    assert ">In both<" in html and ">Rota only<" in html and ">Not placed yet<" in html


def test_a_created_member_can_be_sent_their_first_invite(app, client, venue, monkeypatch):
    from app import admin_config

    sent = []
    monkeypatch.setattr(admin_config, "send_email", lambda to, subject, body: sent.append(to) or True)
    out = client.post("/internal/link/apply", json=_plan(venue, create=[
        {"hrpulse_person_id": 31, "name": "Later Starter", "email": "later@example.com"}]), headers=AUTH).json
    access_id = _q(app, "SELECT id FROM app_access WHERE venue_membership_id = ?",
                   (out["created"][0]["membership_id"],))[0][0]
    login_as_pub(client, TEST_PUB_ID)
    html = client.get(f"/v/{venue['slug']}/admin/staff").get_data(as_text=True)
    assert "Not invited yet" in html and ">Send invite<" in html
    assert sent == []
    html = client.post(f"/v/{venue['slug']}/admin/staff/{access_id}/resend-invite",
                       data={"invite_method": "email"}, follow_redirects=True).get_data(as_text=True)
    assert sent == ["later@example.com"] and "Invite sent to Later Starter" in html
    assert _q(app, "SELECT invite_token_hash FROM app_access WHERE id = ?", (access_id,))[0][0] is not None


def test_venue_delete_clears_the_link_tables(app, client, venue):
    _p, membership_id = _staff(app, venue)
    client.post("/internal/link/apply", json=_plan(venue, members=[
        {"membership_id": membership_id, "hr_link_status": "both", "hrpulse_person_id": 1,
         "updates": {"name": "Changed"}}]), headers=AUTH)
    assert _q(app, "SELECT COUNT(*) FROM hrpulse_link_change")[0][0] > 0
    with app.app_context():
        db_module.delete_venue_by_pub_id(db_module.get_db(), TEST_PUB_ID)
    assert _q(app, "SELECT COUNT(*) FROM hrpulse_link_change")[0][0] == 0
    assert _q(app, "SELECT COUNT(*) FROM hrpulse_link_apply")[0][0] == 0
