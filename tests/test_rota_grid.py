from datetime import date, timedelta

from app import db as db_module
from app.uk_time import uk_today
from tests.conftest import create_active_staff, login_as_pub


def test_week_grid_shows_shift_cell(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _membership_id, _email = create_active_staff(app, venue["id"], name="Alex")

    today = date.today().isoformat()
    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/create",
        data={"person_id": person_id, "shift_date": today, "start_time": "09:00", "end_time": "17:00"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"09:00" in resp.data


def _shift_with_clock_in(app, venue, name, clock_in_hhmm):
    from datetime import date
    from app import db as db_module
    from tests.conftest import create_active_staff

    person_id, _m, _e = create_active_staff(app, venue["id"], name=name)
    today = date.today().isoformat()
    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) "
            "VALUES (?, ?, ?, '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id, today),
        ).lastrowid
        if clock_in_hhmm:
            conn.execute("INSERT INTO attendance (shift_id, clock_in_at) VALUES (?, ?)",
                         (shift_id, f"{today}T{clock_in_hhmm}:00"))
        conn.commit()
    return person_id


def test_a_late_start_is_flagged_on_the_grid(app, client, venue):
    """Customer request, 2026-10-01: a late start could only be seen by
    opening each shift in turn."""
    from tests.conftest import login_as_pub

    _shift_with_clock_in(app, venue, "Late Starter", "09:25")
    login_as_pub(client, venue["pub_id"])

    html = client.get(f"/v/{venue['slug']}/rota/").data.decode("utf-8")

    assert "shift-chip shift-chip-late" in html
    assert ">Late</span>" in html
    assert "Clocked in at 09:25, due at 09:00" in html


def test_late_means_more_than_ten_minutes(app, client, venue):
    """Owner's call, 2026-10-01: down from 15. The grid and the shift panel
    use the same figure, so they cannot disagree."""
    from datetime import date
    from tests.conftest import login_as_pub

    person_id = _shift_with_clock_in(app, venue, "Eleven Late", "09:11")
    login_as_pub(client, venue["pub_id"])

    assert "shift-chip-late" in client.get(f"/v/{venue['slug']}/rota/").data.decode("utf-8")
    panel = client.get(f"/v/{venue['slug']}/rota/cell/{person_id}/{date.today().isoformat()}")
    assert b">Late</span>" in panel.data


def test_early_and_a_late_clock_out_still_need_fifteen_minutes():
    from app.date_format import LATE_START_MINUTES, variance_label

    assert LATE_START_MINUTES == 10
    # Twelve minutes early: not worth a badge, as before.
    assert variance_label("2026-10-01T08:48:00", "09:00", "2026-10-01",
                          late_after_minutes=LATE_START_MINUTES) is None
    assert variance_label("2026-10-01T08:40:00", "09:00", "2026-10-01",
                          late_after_minutes=LATE_START_MINUTES) == "Early"
    # A clock-out twelve minutes over is not flagged; the panel does not pass
    # the tighter figure for the end of a shift.
    assert variance_label("2026-10-01T17:12:00", "17:00", "2026-10-01", "09:00") is None


def test_on_time_early_and_not_clocked_in_are_not_flagged(app, client, venue):
    from tests.conftest import login_as_pub

    _shift_with_clock_in(app, venue, "On Time", "09:10")     # exactly 10 is not "more than 10"
    _shift_with_clock_in(app, venue, "Early Bird", "08:30")
    _shift_with_clock_in(app, venue, "Not In Yet", None)
    login_as_pub(client, venue["pub_id"])

    html = client.get(f"/v/{venue['slug']}/rota/").data.decode("utf-8")

    assert "shift-chip-late" not in html
    assert ">Late</span>" not in html


def test_the_staff_full_rota_never_shows_who_was_late(app, client, venue):
    from tests.conftest import login_as_person

    person_id = _shift_with_clock_in(app, venue, "Late Starter", "09:25")
    login_as_person(client, person_id)

    html = client.get(f"/v/{venue['slug']}/staff/rota").data.decode("utf-8")

    assert "09:00" in html
    assert "Late</span>" not in html
    assert "shift-chip-late" not in html


def test_avatar_is_pinned_to_the_staff_name_not_each_shift_chip(app, client, venue):
    """Real request, 2026-08-18: the photo used to render inside every
    individual shift chip. Now it should appear once, next to the staff
    member's name in the leftmost column, regardless of how many shifts
    they have that week."""
    login_as_pub(client, venue["pub_id"])
    person_id, _membership_id, _email = create_active_staff(app, venue["id"], name="Alex")
    with app.app_context():
        conn = db_module.get_db()
        conn.execute("UPDATE person SET avatar_url = 'alex.png' WHERE id = ?", (person_id,))
        conn.commit()

    today = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for d in (today, tomorrow):
        client.post(
            f"/v/{venue['slug']}/rota/shift/create",
            data={"person_id": person_id, "shift_date": d, "start_time": "09:00", "end_time": "17:00"},
        )

    resp = client.get(f"/v/{venue['slug']}/rota/")
    body = resp.data.decode()
    assert body.count('class="avatar"') == 1  # one photo total, not one per shift
    assert 'rota-name-cell' in body
    name_cell = body.split('class="rota-name-cell"')[1].split("</td>")[0]
    assert "avatar" in name_cell
    assert "media/avatar/alex.png" in name_cell


def test_event_tag_can_be_added_and_removed_from_the_grid(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    today = date.today().isoformat()

    resp = client.post(
        f"/v/{venue['slug']}/rota/event-tag/create",
        data={"tag_date": today, "label": "Quiz night"},
        follow_redirects=True,
    )
    assert b"Quiz night" in resp.data
    assert b"event-badge-remove" in resp.data  # the new remove control is present

    with app.app_context():
        conn = db_module.get_db()
        tag = conn.execute("SELECT id FROM event_tag WHERE venue_id = ? AND tag_date = ?", (venue["id"], today)).fetchone()

    resp = client.post(
        f"/v/{venue['slug']}/rota/event-tag/{tag['id']}/delete",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Quiz night" not in resp.data

    with app.app_context():
        conn = db_module.get_db()
        remaining = conn.execute("SELECT 1 FROM event_tag WHERE id = ?", (tag["id"],)).fetchone()
        assert remaining is None


def test_day_header_shows_total_cost_for_that_day(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _membership_id, _email = create_active_staff(app, venue["id"], name="CostCheck")

    today = date.today().isoformat()
    client.post(
        f"/v/{venue['slug']}/rota/shift/create",
        data={"person_id": person_id, "shift_date": today, "start_time": "09:00", "end_time": "17:00"},
    )
    resp = client.get(f"/v/{venue['slug']}/rota/")
    # 8 hours * £12.50/hr (create_active_staff's fixed rate) = £100.00
    assert b"day-cost" in resp.data
    assert "£100.00".encode() in resp.data


def test_staff_header_shows_total_cost_for_the_week(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _membership_id, _email = create_active_staff(app, venue["id"], name="WeekCostCheck")

    monday = date.today() - timedelta(days=date.today().weekday())
    for offset in (0, 1):  # two 8-hour shifts this week = £200.00 total
        shift_date = (monday + timedelta(days=offset)).isoformat()
        client.post(
            f"/v/{venue['slug']}/rota/shift/create",
            data={"person_id": person_id, "shift_date": shift_date, "start_time": "09:00", "end_time": "17:00"},
        )

    resp = client.get(f"/v/{venue['slug']}/rota/")
    text = resp.data.decode()
    thead_start = text.index("<thead>")
    staff_header = text[thead_start : text.index("Staff", thead_start)]
    assert "£200.00" in staff_header


def test_empty_cell_is_dashed_plus_reachable(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    create_active_staff(app, venue["id"], name="Sam")
    resp = client.get(f"/v/{venue['slug']}/rota/")
    assert resp.status_code == 200
    assert b"cell-empty" in resp.data


def test_day_off_override_shows_bed_icon(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _membership_id, _email = create_active_staff(app, venue["id"], name="Jo")
    today = date.today().isoformat()

    client.post(
        f"/v/{venue['slug']}/rota/day-off-override/create",
        data={"person_id": person_id, "override_date": today, "note": "Dentist"},
        follow_redirects=True,
    )
    resp = client.get(f"/v/{venue['slug']}/rota/")
    assert b"cell-dayoff" in resp.data


def test_non_admin_cannot_access_rota(client, venue):
    resp = client.get(f"/v/{venue['slug']}/rota/", follow_redirects=False)
    assert resp.status_code == 302


def _create_shift(app, venue_id, person_id, shift_date):
    with app.app_context():
        conn = db_module.get_db()
        cur = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, ?, '09:00', '17:00', 'scheduled')",
            (venue_id, person_id, shift_date),
        )
        conn.commit()
        return cur.lastrowid


def test_move_shift_to_different_person_and_date(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    from_person, _m1, _e1 = create_active_staff(app, venue["id"], name="From")
    to_person, _m2, _e2 = create_active_staff(app, venue["id"], name="To")
    shift_id = _create_shift(app, venue["id"], from_person, "2026-08-03")

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": to_person, "shift_date": "2026-08-04"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT * FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["person_id"] == to_person
        assert row["shift_date"] == "2026-08-04"


def test_move_shift_blocked_once_it_has_attendance_recorded(app, client, venue):
    """Real bug, confirmed live: attendance is keyed by shift_id, not by
    date, so moving a shift that had already been clocked in/out for used
    to silently carry that stale clock-in/out data to the new person/date
    -- a shift moved to today kept showing "clocked in" from several days
    earlier, which also made the missed-clock-in/staff-reminder checks
    wrongly think the (new) occurrence was already covered."""
    login_as_pub(client, venue["pub_id"])
    from_person, _m1, _e1 = create_active_staff(app, venue["id"], name="AlreadyWorked")
    to_person, _m2, _e2 = create_active_staff(app, venue["id"], name="MoveTarget")
    shift_id = _create_shift(app, venue["id"], from_person, "2026-08-03")

    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO attendance (shift_id, clock_in_at, clock_out_at) VALUES (?, '2026-08-03T09:00:00', '2026-08-03T17:00:00')",
            (shift_id,),
        )
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": to_person, "shift_date": "2026-08-10"},
    )
    assert resp.status_code == 409
    assert "already has clock-in" in resp.get_json()["error"].lower()

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT person_id, shift_date FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["person_id"] == from_person  # unchanged
        assert row["shift_date"] == "2026-08-03"  # unchanged


def test_move_shift_blocked_by_approved_leave(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    from_person, _m1, _e1 = create_active_staff(app, venue["id"], name="Mover")
    target_person, _m2, _e2 = create_active_staff(app, venue["id"], name="OnLeave")
    shift_id = _create_shift(app, venue["id"], from_person, "2026-08-03")

    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO leave_request (person_id, venue_id, start_date, end_date, status) VALUES (?, ?, '2026-08-04', '2026-08-04', 'approved')",
            (target_person, venue["id"]),
        )
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": target_person, "shift_date": "2026-08-04"},
    )
    assert resp.status_code == 409
    assert "leave" in resp.get_json()["error"].lower()

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT person_id FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["person_id"] == from_person  # unchanged


def test_move_shift_blocked_when_target_already_has_a_shift(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    from_person, _m1, _e1 = create_active_staff(app, venue["id"], name="Dragged")
    target_person, _m2, _e2 = create_active_staff(app, venue["id"], name="AlreadyBusy")
    shift_id = _create_shift(app, venue["id"], from_person, "2026-08-03")
    _create_shift(app, venue["id"], target_person, "2026-08-04")  # target already booked that day

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": target_person, "shift_date": "2026-08-04"},
    )
    assert resp.status_code == 409
    assert "already has a shift" in resp.get_json()["error"].lower()

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT person_id FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["person_id"] == from_person  # unchanged
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM shift WHERE person_id = ? AND shift_date = '2026-08-04'", (target_person,)
        ).fetchone()["n"]
        assert count == 1  # still just the original shift, nothing combined


def test_moving_a_shift_back_onto_its_own_slot_is_a_no_op_not_a_conflict(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="SelfMove")
    shift_id = _create_shift(app, venue["id"], person_id, "2026-08-03")

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": person_id, "shift_date": "2026-08-03"},
    )
    assert resp.status_code == 200


def test_move_shift_rejects_non_staff_target(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    from_person, _m1, _e1 = create_active_staff(app, venue["id"], name="Mover2")
    shift_id = _create_shift(app, venue["id"], from_person, "2026-08-03")

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": 999999, "shift_date": "2026-08-04"},
    )
    assert resp.status_code == 400


def test_dragging_a_scheduled_shift_onto_the_open_row_unassigns_it(app, client, venue):
    """The Open row is now a real drag target (2026-08-19): dropping a
    person's shift there is the drag equivalent of the existing "Mark as
    open" button — no person_id in the JSON body is what signals this
    (see week.html's Open-row cells, which have no data-person-id)."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Unavailable")
    role_id = venue["role_id"]
    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, venue_role_id, shift_date, start_time, end_time, status) "
            "VALUES (?, ?, ?, '2026-08-03', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id, role_id),
        ).lastrowid
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"shift_date": "2026-08-04"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT * FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["status"] == "open"
        assert row["person_id"] is None
        assert row["shift_date"] == "2026-08-04"
        # Role kept — this is what notify_open_shift's role-targeted alert relies on.
        assert row["venue_role_id"] == role_id


def test_dragging_an_open_shift_onto_a_person_claims_it(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Claimant")
    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) "
            "VALUES (?, NULL, '2026-08-03', '09:00', '17:00', 'open')",
            (venue["id"],),
        ).lastrowid
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": person_id, "shift_date": "2026-08-03"},
    )
    assert resp.status_code == 200

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT * FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["status"] == "scheduled"
        assert row["person_id"] == person_id


def test_dragging_an_open_shift_onto_a_person_still_blocked_by_conflicts(app, client, venue):
    """Claiming via drag goes through the exact same guards as any other
    move — approved leave here, but leave/already-has-a-shift/not-billable
    all apply identically regardless of which direction the shift moves."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="OnLeaveClaimant")
    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO leave_request (person_id, venue_id, start_date, end_date, status) VALUES (?, ?, '2026-08-03', '2026-08-03', 'approved')",
            (person_id, venue["id"]),
        )
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) "
            "VALUES (?, NULL, '2026-08-03', '09:00', '17:00', 'open')",
            (venue["id"],),
        ).lastrowid
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": person_id, "shift_date": "2026-08-03"},
    )
    assert resp.status_code == 409
    assert "leave" in resp.get_json()["error"].lower()

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT status, person_id FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert row["status"] == "open"  # unchanged
        assert row["person_id"] is None


def test_open_shift_day_lists_shifts_and_offers_add_form(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO shift (venue_id, person_id, venue_role_id, shift_date, start_time, end_time, status) "
            "VALUES (?, NULL, ?, '2026-08-03', '09:00', '17:00', 'open')",
            (venue["id"], venue["role_id"]),
        )
        conn.commit()

    resp = client.get(f"/v/{venue['slug']}/rota/open-shift/day/2026-08-03")
    assert resp.status_code == 200
    assert b"09:00-17:00" in resp.data
    assert b"Bar staff" in resp.data
    assert b"Add an open shift" in resp.data


def test_open_shift_day_works_for_a_date_with_no_open_shifts_yet(app, client, venue):
    """The new empty-cell tap target on the grid — the whole point is
    reaching the add form even when nothing exists there yet."""
    login_as_pub(client, venue["pub_id"])
    resp = client.get(f"/v/{venue['slug']}/rota/open-shift/day/2026-08-03")
    assert resp.status_code == 200
    assert b"Add an open shift" in resp.data


def test_open_shift_day_requires_admin_permission(client, venue):
    resp = client.get(f"/v/{venue['slug']}/rota/open-shift/day/2026-08-03")
    assert resp.status_code == 302


def test_move_shift_requires_admin_permission(client, venue):
    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/1/move",
        json={"person_id": 1, "shift_date": "2026-08-04"},
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_copy_week_to_a_week_further_along(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Copied")
    # Source week: Mon 2026-08-03. A shift on the Tuesday (offset +1 day).
    _create_shift(app, venue["id"], person_id, "2026-08-04")

    resp = client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-17"},  # two weeks later, not "next week"
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Copied 1 shift" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        rows = conn.execute(
            "SELECT * FROM shift WHERE person_id = ? AND shift_date = '2026-08-18'", (person_id,)  # same Tuesday offset
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["start_time"] == "09:00"
        assert rows[0]["end_time"] == "17:00"
        # Original shift must still exist, untouched.
        original = conn.execute("SELECT * FROM shift WHERE person_id = ? AND shift_date = '2026-08-04'", (person_id,)).fetchone()
        assert original is not None


def test_copy_week_skips_conflicting_target_shift(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="Conflicted")
    _create_shift(app, venue["id"], person_id, "2026-08-03")
    _create_shift(app, venue["id"], person_id, "2026-08-17")  # target already has a shift that same day

    resp = client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-17"},
        follow_redirects=True,
    )
    assert b"Skipped 1" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM shift WHERE person_id = ? AND shift_date = '2026-08-17'", (person_id,)
        ).fetchone()["n"]
        assert count == 1  # unchanged — not duplicated/combined


def test_copy_week_skips_person_on_approved_leave(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="LeaveTarget")
    _create_shift(app, venue["id"], person_id, "2026-08-03")

    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO leave_request (person_id, venue_id, start_date, end_date, status) VALUES (?, ?, '2026-08-17', '2026-08-17', 'approved')",
            (person_id, venue["id"]),
        )
        conn.commit()

    resp = client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-17"},
        follow_redirects=True,
    )
    assert b"Skipped 1" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT 1 FROM shift WHERE person_id = ? AND shift_date = '2026-08-17'", (person_id,)).fetchone()
        assert row is None


def test_copy_week_preserves_open_shifts(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    with app.app_context():
        conn = db_module.get_db()
        conn.execute(
            "INSERT INTO shift (venue_id, shift_date, start_time, end_time, status) VALUES (?, '2026-08-05', '18:00', '23:00', 'open')",
            (venue["id"],),
        )
        conn.commit()

    client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-17"},
    )

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute(
            "SELECT * FROM shift WHERE shift_date = '2026-08-19' AND status = 'open'"  # Wed offset preserved
        ).fetchone()
        assert row is not None
        assert row["person_id"] is None


def test_copy_week_into_same_week_is_rejected(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    resp = client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-03"},
        follow_redirects=True,
    )
    assert b"different week" in resp.data.lower()


def test_copy_week_requires_admin_permission(client, venue):
    resp = client.post(
        f"/v/{venue['slug']}/rota/copy-week",
        data={"source_week": "2026-08-03", "target_week": "2026-08-17"},
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_clear_week_deletes_shifts_in_that_week_only(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="ToClear")
    _create_shift(app, venue["id"], person_id, "2026-08-03")  # Monday of the week being cleared
    _create_shift(app, venue["id"], person_id, "2026-08-09")  # Sunday, same week
    _create_shift(app, venue["id"], person_id, "2026-08-10")  # Monday of the NEXT week — must survive

    resp = client.post(
        f"/v/{venue['slug']}/rota/clear-week",
        data={"week": "2026-08-03"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Cleared 2 shift" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        remaining = conn.execute(
            "SELECT shift_date FROM shift WHERE venue_id = ? ORDER BY shift_date", (venue["id"],)
        ).fetchall()
        assert [r["shift_date"] for r in remaining] == ["2026-08-10"]


def test_clear_week_clears_open_shifts_but_keeps_shifts_with_attendance(app, client, venue):
    """Recorded clock-in/out hours are payroll evidence. Clear week used to
    delete them along with their shift, so the hours silently vanished from
    Payroll — shifts with attendance are now kept and the flash says so."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="ClearWithAttendance")

    with app.app_context():
        conn = db_module.get_db()
        worked_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-04', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO attendance (shift_id, clock_in_at, clock_out_at) VALUES (?, '2026-08-04T09:00:00', '2026-08-04T17:00:00')",
            (worked_id,),
        )
        unworked_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-06', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id),
        ).lastrowid
        open_id = conn.execute(
            "INSERT INTO shift (venue_id, shift_date, start_time, end_time, status) VALUES (?, '2026-08-05', '18:00', '23:00', 'open')",
            (venue["id"],),
        ).lastrowid
        conn.commit()

    resp = client.post(f"/v/{venue['slug']}/rota/clear-week", data={"week": "2026-08-03"}, follow_redirects=True)
    assert b"Cleared 2 shift(s)" in resp.data
    assert b"Kept 1 shift(s) that already have clock-in/out hours recorded" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        remaining = [r["id"] for r in conn.execute("SELECT id FROM shift WHERE venue_id = ?", (venue["id"],)).fetchall()]
        assert remaining == [worked_id]
        assert unworked_id not in remaining and open_id not in remaining
        attendance = conn.execute("SELECT * FROM attendance WHERE shift_id = ?", (worked_id,)).fetchone()
        assert attendance is not None
        assert attendance["clock_in_at"] == "2026-08-04T09:00:00"
        assert attendance["clock_out_at"] == "2026-08-04T17:00:00"


def test_clear_week_leaves_recorded_hours_in_payroll(app, client, venue):
    """End-to-end version of the above: the hours a Payroll export shows for
    the week are the same before and after Clear week."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="PayrollSurvivor")

    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-04', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO attendance (shift_id, clock_in_at, clock_out_at) VALUES (?, '2026-08-04T09:00:00', '2026-08-04T17:00:00')",
            (shift_id,),
        )
        conn.commit()

    export_url = f"/v/{venue['slug']}/payroll/export.csv?start=2026-08-03&end=2026-08-09"
    before = client.get(export_url).data.decode()
    # 8 hours at create_active_staff's fixed £12.50/hr
    assert "PayrollSurvivor,8.00,12.50,100.00" in before

    client.post(f"/v/{venue['slug']}/rota/clear-week", data={"week": "2026-08-03"})

    after = client.get(export_url).data.decode()
    assert after == before


def test_clear_week_clears_shifts_with_swap_requests_and_notification_logs(app, client, venue):
    """Those tables reference shift by foreign key (enforced), so they have
    to go with a cleared shift or the DELETE fails."""
    login_as_pub(client, venue["pub_id"])
    person_a, _m, _e = create_active_staff(app, venue["id"], name="SwapFrom")
    person_b, _m, _e = create_active_staff(app, venue["id"], name="SwapTo")

    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-04', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_a),
        ).lastrowid
        conn.execute(
            "INSERT INTO shift_swap_request (shift_id, from_person_id, to_person_id) VALUES (?, ?, ?)",
            (shift_id, person_a, person_b),
        )
        conn.execute("INSERT INTO shift_open_notification (shift_id) VALUES (?)", (shift_id,))
        conn.execute(
            "INSERT INTO shift_notification_log (shift_id, notification_type) VALUES (?, 'missed_clock_in')",
            (shift_id,),
        )
        conn.commit()

    resp = client.post(f"/v/{venue['slug']}/rota/clear-week", data={"week": "2026-08-03"}, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Cleared 1 shift(s)" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        assert conn.execute("SELECT 1 FROM shift WHERE id = ?", (shift_id,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM shift_swap_request WHERE shift_id = ?", (shift_id,)).fetchone() is None


def test_clear_week_requires_admin_permission(client, venue):
    resp = client.post(
        f"/v/{venue['slug']}/rota/clear-week",
        data={"week": "2026-08-03"},
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_week_starts_unnotified(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    resp = client.get(f"/v/{venue['slug']}/rota/?week=2026-08-03")
    assert b"Unnotified" in resp.data
    assert b"Notify staff of this week" in resp.data


def test_week_grid_offers_a_clear_week_form_directly_on_the_page(app, client, venue):
    """Same fix as notify/copy above, requested alongside them — "Clear
    this week" also only ever lived in the buried nav dropdown."""
    login_as_pub(client, venue["pub_id"])
    resp = client.get(f"/v/{venue['slug']}/rota/?week=2026-08-03")
    assert resp.status_code == 200
    assert b"Clear week" in resp.data
    assert f'action="/v/{venue["slug"]}/rota/clear-week"'.encode() in resp.data
    assert b'name="week" value="2026-08-03"' in resp.data
    # The confirm box must say recorded hours are kept, not that "all shifts" go.
    assert b"clock-in/out hours already recorded will be kept" in resp.data


def test_week_grid_offers_a_copy_week_form_directly_on_the_page(app, client, venue):
    """Real report, 2026-08-19: an admin who'd used "copy week" before
    couldn't find it any more. It hadn't actually broken — it's always
    lived inside the "Rota" nav dropdown (base.html, two menus deep on
    mobile: hamburger -> Rota -> scroll to "Paste this week into") - easy
    to lose track of. Added a second, directly-visible copy of the same
    form right on the week page itself, same as the notify button above."""
    login_as_pub(client, venue["pub_id"])
    resp = client.get(f"/v/{venue['slug']}/rota/?week=2026-08-03")
    assert resp.status_code == 200
    assert b"Copy week" in resp.data
    assert f'action="/v/{venue["slug"]}/rota/copy-week"'.encode() in resp.data
    assert b'id="page_target_week"' in resp.data
    assert b'name="source_week" value="2026-08-03"' in resp.data


def test_week_grid_offers_a_notify_button_when_unnotified(app, client, venue):
    """Real report, 2026-08-19: the backend route and "Unnotified"/"Notified"
    badge both existed from the app's very first commit, but no version of
    this template ever actually had a button wired to notify_week — so the
    feature was never reachable at all despite looking finished. The other
    notify_week tests below only ever assert the button's text is ABSENT
    (after sending), which is trivially true whether or not it was ever
    present in the first place — this is the one asserting it's actually
    there, and posts to the exact URL it renders."""
    login_as_pub(client, venue["pub_id"])
    resp = client.get(f"/v/{venue['slug']}/rota/?week=2026-08-03")
    assert resp.status_code == 200
    assert b"Notify staff of this week" in resp.data
    assert f'action="/v/{venue["slug"]}/rota/notify-week"'.encode() in resp.data
    assert b'name="week" value="2026-08-03"' in resp.data


def test_notify_week_sends_and_marks_notified(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="ToNotify")
    _create_shift(app, venue["id"], person_id, "2026-08-03")
    _create_shift(app, venue["id"], person_id, "2026-08-05")

    resp = client.post(
        f"/v/{venue['slug']}/rota/notify-week",
        data={"week": "2026-08-03"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Notified 1 staff member" in resp.data
    assert b"Notified" in resp.data
    assert b"Notify staff of this week" not in resp.data  # button gone now it's sent

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute(
            "SELECT * FROM week_notification WHERE venue_id = ? AND week_start_date = '2026-08-03'", (venue["id"],)
        ).fetchone()
        assert row is not None
        assert row["recipient_count"] == 1


def test_notify_week_cannot_be_sent_twice(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="OnceOnly")
    _create_shift(app, venue["id"], person_id, "2026-08-03")

    client.post(f"/v/{venue['slug']}/rota/notify-week", data={"week": "2026-08-03"})
    resp = client.post(
        f"/v/{venue['slug']}/rota/notify-week",
        data={"week": "2026-08-03"},
        follow_redirects=True,
    )
    assert b"already been notified" in resp.data.lower()

    with app.app_context():
        conn = db_module.get_db()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM week_notification WHERE venue_id = ? AND week_start_date = '2026-08-03'",
            (venue["id"],),
        ).fetchone()["n"]
        assert count == 1  # not duplicated


def test_notify_week_with_no_shifts_is_not_marked_notified(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    resp = client.post(
        f"/v/{venue['slug']}/rota/notify-week",
        data={"week": "2026-08-03"},
        follow_redirects=True,
    )
    assert b"No scheduled shifts" in resp.data

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute(
            "SELECT 1 FROM week_notification WHERE venue_id = ? AND week_start_date = '2026-08-03'", (venue["id"],)
        ).fetchone()
        assert row is None  # still unnotified — nothing was actually sent


def test_notify_week_requires_admin_permission(client, venue):
    resp = client.post(
        f"/v/{venue['slug']}/rota/notify-week",
        data={"week": "2026-08-03"},
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_copy_week_dropdown_flags_weeks_that_already_have_shifts(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"])
    _create_shift(app, venue["id"], person_id, "2026-08-17")  # a Monday, within the dropdown's range

    resp = client.get(f"/v/{venue['slug']}/rota/?week=2026-08-03")
    text = resp.data.decode()

    busy_option_idx = text.index('value="2026-08-17"')
    busy_option = text[busy_option_idx : busy_option_idx + 200]
    assert 'data-has-shifts="true"' in busy_option
    assert "(has shifts)" in busy_option

    empty_option_idx = text.index('value="2026-08-24"')  # a different Monday, no shifts
    empty_option = text[empty_option_idx : empty_option_idx + 200]
    assert 'data-has-shifts="false"' in empty_option
    assert "(has shifts)" not in empty_option


# ---------- Cancelling approved leave ----------


def _approved_leave(app, venue_id, person_id, start_date, end_date):
    with app.app_context():
        conn = db_module.get_db()
        cur = conn.execute(
            """INSERT INTO leave_request (person_id, venue_id, start_date, end_date, status, decided_at)
               VALUES (?, ?, ?, ?, 'approved', datetime('now'))""",
            (person_id, venue_id, start_date, end_date),
        )
        conn.commit()
        return cur.lastrowid


def test_cell_panel_shows_approved_leave_with_a_cancel_button(app, client, venue):
    """Real report, 2026-08-19: no way to take someone off approved leave.
    It was never actually undoable through the UI — decline_leave itself
    already worked fine on an approved request, but leave_queue only ever
    listed pending ones, so an approved request became invisible (and
    therefore unreachable) everywhere except the grid's own palm-tree icon,
    which didn't link anywhere useful."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="OnLeave")
    leave_id = _approved_leave(app, venue["id"], person_id, "2026-08-17", "2026-08-21")

    resp = client.get(f"/v/{venue['slug']}/rota/cell/{person_id}/2026-08-18")
    assert resp.status_code == 200
    assert b"On approved leave" in resp.data
    assert f'action="/v/{venue["slug"]}/rota/leave/{leave_id}/decline"'.encode() in resp.data


def test_cell_panel_has_no_leave_section_when_not_on_leave(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="NotOnLeave")

    resp = client.get(f"/v/{venue['slug']}/rota/cell/{person_id}/2026-08-18")
    assert resp.status_code == 200
    assert b"On approved leave" not in resp.data


def test_declining_an_already_approved_leave_request_cancels_it(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="CancelMe")
    leave_id = _approved_leave(app, venue["id"], person_id, "2026-08-17", "2026-08-21")

    resp = client.post(f"/v/{venue['slug']}/rota/leave/{leave_id}/decline", follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        conn = db_module.get_db()
        row = conn.execute("SELECT status FROM leave_request WHERE id = ?", (leave_id,)).fetchone()
        assert row["status"] == "declined"


def test_leave_cancellation_unblocks_move_shift_onto_that_date(app, client, venue):
    """move_shift is one of the places that actually enforces the approved-
    leave block (unlike create_shift, which doesn't check it at all) —
    proves cancelling leave has a real effect, not just a status flip."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="MoveOntoLeave")
    other_id, _m2, _e2 = create_active_staff(app, venue["id"], name="MoveSource")
    leave_id = _approved_leave(app, venue["id"], person_id, "2026-08-17", "2026-08-21")
    shift_id = _create_shift(app, venue["id"], other_id, "2026-08-03")

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": person_id, "shift_date": "2026-08-18"},
    )
    assert resp.status_code == 409
    assert "leave" in resp.get_json()["error"].lower()

    client.post(f"/v/{venue['slug']}/rota/leave/{leave_id}/decline")

    resp = client.post(
        f"/v/{venue['slug']}/rota/shift/{shift_id}/move",
        json={"person_id": person_id, "shift_date": "2026-08-18"},
    )
    assert resp.status_code == 200


def test_leave_queue_lists_current_and_upcoming_approved_leave(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="UpcomingLeave")
    today = uk_today()
    leave_id = _approved_leave(
        app, venue["id"], person_id, today.isoformat(), (today + timedelta(days=4)).isoformat()
    )

    resp = client.get(f"/v/{venue['slug']}/rota/leave")
    assert resp.status_code == 200
    assert b"Current and upcoming approved leave" in resp.data
    assert b"UpcomingLeave" in resp.data
    assert f'action="/v/{venue["slug"]}/rota/leave/{leave_id}/decline"'.encode() in resp.data


def test_leave_queue_omits_leave_that_has_already_finished(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="PastLeave")
    leave_id = _approved_leave(app, venue["id"], person_id, "2020-01-01", "2020-01-05")

    resp = client.get(f"/v/{venue['slug']}/rota/leave")
    assert resp.status_code == 200
    # "PastLeave" itself still shows up in the "Add leave" staff dropdown —
    # only the decline form (unique to the leave-listing section) proves
    # the finished leave was actually omitted from that section.
    assert f'action="/v/{venue["slug"]}/rota/leave/{leave_id}/decline"'.encode() not in resp.data
    assert b"Nobody's on approved leave right now" in resp.data


def _shift_with_hours(app, venue_id, person_id):
    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-04', '09:00', '17:00', 'scheduled')",
            (venue_id, person_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO attendance (shift_id, clock_in_at, clock_out_at) VALUES (?, '2026-08-04T09:00:00', '2026-08-04T17:00:00')",
            (shift_id,),
        )
        conn.commit()
    return shift_id


def test_deleting_a_shift_with_recorded_hours_is_refused(app, client, venue):
    """Same rule as Clear week: Delete used to take the attendance with it,
    so the worked hours vanished from Payroll."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="DeleteSurvivor")
    shift_id = _shift_with_hours(app, venue["id"], person_id)

    export_url = f"/v/{venue['slug']}/payroll/export.csv?start=2026-08-03&end=2026-08-09"
    before = client.get(export_url).data.decode()
    assert "DeleteSurvivor,8.00,12.50,100.00" in before

    resp = client.post(f"/v/{venue['slug']}/rota/shift/{shift_id}/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "clock-in/out hours recorded, so it can&#39;t be deleted" in resp.get_data(as_text=True)

    with app.app_context():
        conn = db_module.get_db()
        assert conn.execute("SELECT 1 FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert conn.execute("SELECT 1 FROM attendance WHERE shift_id = ?", (shift_id,)).fetchone()
    assert client.get(export_url).data.decode() == before


def test_the_shift_panel_hides_delete_once_hours_are_recorded(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    worked, _m, _e = create_active_staff(app, venue["id"], name="Worked")
    shift_id = _shift_with_hours(app, venue["id"], worked)

    page = client.get(f"/v/{venue['slug']}/rota/cell/{worked}/2026-08-04").get_data(as_text=True)
    assert f"/rota/shift/{shift_id}/delete" not in page
    assert "Can't be deleted — clock-in/out hours are recorded" in page


def test_deleting_a_shift_with_a_missed_clock_in_alert_does_not_crash(app, client, venue):
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="NoShow")
    with app.app_context():
        conn = db_module.get_db()
        shift_id = conn.execute(
            "INSERT INTO shift (venue_id, person_id, shift_date, start_time, end_time, status) VALUES (?, ?, '2026-08-04', '09:00', '17:00', 'scheduled')",
            (venue["id"], person_id),
        ).lastrowid
        conn.execute("INSERT INTO shift_notification_log (shift_id, notification_type) VALUES (?, 'missed_clock_in')", (shift_id,))
        conn.commit()

    resp = client.post(f"/v/{venue['slug']}/rota/shift/{shift_id}/delete", follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        conn = db_module.get_db()
        assert conn.execute("SELECT 1 FROM shift WHERE id = ?", (shift_id,)).fetchone() is None


def test_a_shift_from_another_venue_cannot_be_deleted_or_stripped(app, client, venue):
    """The child deletes are keyed by shift id alone, so the venue check has
    to come before them or another venue's attendance could be wiped."""
    with app.app_context():
        conn = db_module.get_db()
        other_venue_id = conn.execute(
            "INSERT INTO venue (pub_id, name, slug) VALUES (?, 'Other Pub', 'otherpub')",
            (venue["pub_id"] + 1000,),
        ).lastrowid
        conn.commit()
    person_id, _m, _e = create_active_staff(app, other_venue_id, name="Elsewhere")
    shift_id = _shift_with_hours(app, other_venue_id, person_id)

    login_as_pub(client, venue["pub_id"])
    resp = client.post(f"/v/{venue['slug']}/rota/shift/{shift_id}/delete")
    assert resp.status_code == 404
    with app.app_context():
        conn = db_module.get_db()
        assert conn.execute("SELECT 1 FROM shift WHERE id = ?", (shift_id,)).fetchone()
        assert conn.execute("SELECT 1 FROM attendance WHERE shift_id = ?", (shift_id,)).fetchone()


def test_a_clocked_shift_cannot_be_marked_as_open(app, client, venue):
    """Marking a worked shift as open blanked its person while the attendance
    row stayed, so the hours vanished from Payroll and the next person to
    claim it inherited the old clock-in (26 November 2026). Same rule as
    move and delete."""
    login_as_pub(client, venue["pub_id"])
    person_id, _m, _e = create_active_staff(app, venue["id"], name="WentHomeIll")
    shift_id = _create_shift(app, venue["id"], person_id, "2026-08-03")
    with app.app_context():
        conn = db_module.get_db()
        conn.execute("INSERT INTO attendance (shift_id, clock_in_at) VALUES (?, '2026-08-03T09:00:00')", (shift_id,))
        conn.commit()

    panel = client.get(f"/v/{venue['slug']}/rota/cell/{person_id}/2026-08-03").get_data(as_text=True)
    assert "Mark as open" not in panel
    resp = client.post(f"/v/{venue['slug']}/rota/shift/{shift_id}/open", follow_redirects=True)
    assert "can't be marked as open" in resp.get_data(as_text=True).replace("&#39;", "'")
    with app.app_context():
        row = db_module.get_db().execute("SELECT person_id, status FROM shift WHERE id = ?", (shift_id,)).fetchone()
    assert row["person_id"] == person_id and row["status"] == "scheduled"
