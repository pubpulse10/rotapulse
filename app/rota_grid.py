"""
The rota week grid (spec §5), open/claimable shifts (§5.4), shift swaps
(§5.5), leave approval, event tags (§10), and turnover figures (§11) —
the app_admin/rota_admin-facing desktop-first view.

Cell precedence (spec §5.1), checked in this order for each staff x date:
  1. Approved leave covering that date -> palm tree
  2. A scheduled shift for that person on that date -> shift time + avatar
  3. An ad-hoc day-off override, OR the person's regular availability
     pattern says they don't work that weekday -> bed icon
  4. Otherwise -> dashed "+" (unrostered/empty)
Open/claimable shifts (no person_id) are rendered separately, per spec §5.4.
"""

import json
from datetime import date, timedelta

import flask

from app import hrpulse_link
from app.extensions import by_venue, limiter
from app.costs import predicted_cost, shift_hours
from app.date_format import format_uk_date
from app.db import get_db
from app.leave import (BLOCK_NOTE_MAX, LEAVE_TYPE_KEYS, LEAVE_TYPE_LABELS, LEAVE_TYPE_SHORT, LEAVE_TYPES,
                       PORTIONS, blocked_dates_for, blocks_by_date, blocks_in_range,
                       describe_blocked_dates, describe_shifts, freeze_counts, leave_applies,
                       notify_decision, position, shift_clashes_with_leave, shifts_during_leave)
from app.notifications import send_email, send_sms
from app.roles import active_roles
from app.rota_auth import register_identity, require_permission
from app.uk_time import uk_today
from app.venue_scope import register_venue_gate, register_venue_scope
from app.weather import get_week_forecast

rota_bp = flask.Blueprint("rota_grid", __name__, url_prefix="/v/<slug>/rota")
register_venue_scope(rota_bp)
register_venue_gate(rota_bp)
register_identity(rota_bp)

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _week_dates(week_start: date) -> list[date]:
    return [week_start + timedelta(days=i) for i in range(7)]


def _monday_of(on_date: date) -> date:
    return on_date - timedelta(days=on_date.weekday())


def week_visible_to_staff(db, venue_id, week_start: date) -> bool:
    """Whether the staff screens may show this week's shifts. Always true
    unless the venue has turned off "Staff can see shifts before the week
    is notified" in Settings, in which case only a week with a
    week_notification row is visible. Callers still show a shift dated
    today or earlier regardless, so a forgotten Notify never stops
    somebody clocking in or out."""
    settings = db.execute(
        "SELECT staff_see_unnotified_weeks FROM venue_settings WHERE venue_id = ?", (venue_id,)
    ).fetchone()
    if settings is None or settings["staff_see_unnotified_weeks"]:
        return True
    return db.execute(
        "SELECT 1 FROM week_notification WHERE venue_id = ? AND week_start_date = ?",
        (venue_id, week_start.isoformat()),
    ).fetchone() is not None


def released_open_shift_ids(db, venue_id, shift_rows) -> set:
    """Which of these open shifts staff may see and claim (12 November 2026).

    An open shift is released when its week is visible to staff (see
    week_visible_to_staff: always, unless the venue hides unnotified weeks,
    and then only once the week has a week_notification row) OR its own
    "Notify staff" alert has gone out (a shift_open_notification row). So a
    venue that hides its drafts no longer has the open shifts in that draft
    claimed before the rota is finished, while one it has deliberately
    texted round stays claimable in an unnotified week.

    Unlike a person's own shift there is no "today always shows" exception:
    nobody needs an unreleased open shift in order to clock in. The staff
    list, the claim page, the claim itself and the staff Full rota all use
    this one function; the admin grid uses it only to label a shift."""
    week_visible = {}
    released = set()
    for row in shift_rows:
        week_start = _monday_of(date.fromisoformat(row["shift_date"]))
        if week_start not in week_visible:
            week_visible[week_start] = week_visible_to_staff(db, venue_id, week_start)
        if week_visible[week_start] or db.execute(
            "SELECT 1 FROM shift_open_notification WHERE shift_id = ?", (row["id"],)
        ).fetchone() is not None:
            released.add(row["id"])
    return released


def _billable_staff(db, venue_id):
    return db.execute(
        """SELECT venue_membership.id AS membership_id, person.id AS person_id, person.name,
                  person.avatar_url, rota_staff_detail.availability
           FROM venue_membership
           JOIN person ON person.id = venue_membership.person_id
           JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.venue_id = ? AND venue_membership.status = 'active'
           ORDER BY person.name""",
        (venue_id,),
    ).fetchall()


def _approved_leave_on(db, person_id, on_date_str):
    """The approved leave covering this date, or None. Returns the row rather
    than a yes/no so the grid can show WHICH kind of leave it is — holiday and
    sick leave look identical otherwise, which is no use to whoever is
    staffing the week."""
    return db.execute(
        """SELECT * FROM leave_request WHERE person_id = ? AND status = 'approved'
           AND start_date <= ? AND end_date >= ?
           ORDER BY start_date LIMIT 1""",
        (person_id, on_date_str, on_date_str),
    ).fetchone()


def _is_on_approved_leave(db, person_id, on_date_str):
    return _approved_leave_on(db, person_id, on_date_str) is not None


def _monday_options(db, venue_id: int, current_week_start: date, weeks_back: int = 8, weeks_forward: int = 52) -> list[dict]:
    """Every Monday a week could be copied into — a plain <select> of only
    Mondays, rather than a native date picker, since a week always starts
    on the day the pub's rota runs from (Monday for most pubs) and pasting
    onto any other day of the week isn't a valid target. Listing only
    Mondays achieves "grey out the other days" without needing a custom
    calendar widget. The currently-viewed week is left out — copying a
    week into itself is already rejected server-side, so there's no point
    offering it.

    Each option also carries has_shifts, so the page can warn before a
    paste onto a week that isn't empty — computed here, in one query
    covering the whole listed range, rather than one query per option."""
    range_start = (current_week_start - timedelta(weeks=weeks_back)).isoformat()
    range_end = (current_week_start + timedelta(weeks=weeks_forward) + timedelta(days=6)).isoformat()
    shift_dates = {
        row["shift_date"]
        for row in db.execute(
            "SELECT DISTINCT shift_date FROM shift WHERE venue_id = ? AND shift_date BETWEEN ? AND ?",
            (venue_id, range_start, range_end),
        ).fetchall()
    }

    options = []
    for offset in range(-weeks_back, weeks_forward + 1):
        monday = current_week_start + timedelta(weeks=offset)
        if monday == current_week_start:
            continue
        week_dates = {(monday + timedelta(days=i)).isoformat() for i in range(7)}
        options.append({
            "value": monday.isoformat(),
            "label": f"{monday.day} {monday.strftime('%B %Y')}",
            "has_shifts": bool(shift_dates & week_dates),
        })
    return options


@rota_bp.route("/")
@require_permission("app_admin", "rota_admin")
def week():
    db = get_db()
    venue = flask.g.venue
    week_param = flask.request.args.get("week")
    week_start = _monday_of(date.fromisoformat(week_param)) if week_param else _monday_of(uk_today())
    dates = _week_dates(week_start)
    date_strs = [d.isoformat() for d in dates]

    week_notification = db.execute(
        "SELECT * FROM week_notification WHERE venue_id = ? AND week_start_date = ?",
        (venue["id"], week_start.isoformat()),
    ).fetchone()
    week_changes = _week_changes(db, venue["id"], week_start) if week_notification else None

    staff = _billable_staff(db, venue["id"])
    shift_rows = db.execute(
        # clock_in_at is for the Late flag on the chip (week.html): a late
        # start used to be visible only by opening each shift in turn.
        """SELECT shift.*, attendance.approval_status, attendance.clock_in_at FROM shift
           LEFT JOIN attendance ON attendance.shift_id = shift.id
           WHERE shift.venue_id = ? AND shift.shift_date BETWEEN ? AND ? AND shift.status = 'scheduled'""",
        (venue["id"], date_strs[0], date_strs[-1]),
    ).fetchall()
    pending_approval_count = db.execute(
        """SELECT COUNT(*) AS n FROM attendance JOIN shift ON shift.id = attendance.shift_id
           WHERE shift.venue_id = ? AND attendance.approval_status = 'pending'""",
        (venue["id"],),
    ).fetchone()["n"]
    shifts_by_person_date = {}
    for s in shift_rows:
        shifts_by_person_date.setdefault((s["person_id"], s["shift_date"]), []).append(s)

    overrides = db.execute(
        "SELECT * FROM day_off_override WHERE venue_id = ? AND override_date BETWEEN ? AND ?",
        (venue["id"], date_strs[0], date_strs[-1]),
    ).fetchall()
    override_set = {(o["person_id"], o["override_date"]) for o in overrides}

    open_shifts = db.execute(
        """SELECT shift.*, venue_role.name AS role_name FROM shift
           LEFT JOIN venue_role ON venue_role.id = shift.venue_role_id
           WHERE shift.venue_id = ? AND shift.status = 'open'
           AND shift.shift_date BETWEEN ? AND ?
           ORDER BY shift.shift_date, shift.start_time""",
        (venue["id"], date_strs[0], date_strs[-1]),
    ).fetchall()
    roles = active_roles(db, venue["id"])
    open_shifts_by_date = {}
    for s in open_shifts:
        open_shifts_by_date.setdefault(s["shift_date"], []).append(s)

    event_tags = db.execute(
        "SELECT * FROM event_tag WHERE venue_id = ? AND tag_date BETWEEN ? AND ?",
        (venue["id"], date_strs[0], date_strs[-1]),
    ).fetchall()
    tags_by_date = {}
    for t in event_tags:
        tags_by_date.setdefault(t["tag_date"], []).append({"id": t["id"], "label": t["label"]})

    # A day nobody can book off should explain itself where the week is
    # actually looked at, rather than only on the screen that created it.
    blocked_by_date = blocks_by_date(db, venue["id"], date_strs)

    forecast = get_week_forecast(venue["id"], venue["latitude"], venue["longitude"], date_strs)
    daily_cost = {d_str: predicted_cost(venue["id"], d_str, d_str) for d_str in date_strs}
    week_cost = predicted_cost(venue["id"], date_strs[0], date_strs[-1])

    grid = []
    leave_clash_count = 0
    for member in staff:
        availability = json.loads(member["availability"]) if member["availability"] else {}
        row_cells = []
        # Rostered hours for the week, shown under the name (customer request,
        # 2026-11-19). Planned, not clocked: the same shift_hours() the day-cost
        # figures use, so a 20:00-02:00 late shift counts as six hours.
        week_hours = 0.0
        for d, d_str in zip(dates, date_strs):
            # Real report, 2026-08-27: a shift check ranked below the leave
            # check meant a genuine, real shift became invisible on the grid
            # the moment someone claimed an open shift while still marked as
            # on approved leave that day (claim_open_shift has no leave
            # check at all -- same as create_shift, deliberately, so an
            # admin/staff member can always cover regardless) -- the cell
            # kept showing the stale leave state and hid the actual shift
            # entirely. A real shift is the more concrete, actionable fact
            # (someone IS working), so it now always wins the display,
            # leave record notwithstanding -- the leave itself is untouched
            # and still cancellable from the leave queue/cell panel.
            if shifts_by_person_date.get((member["person_id"], d_str)):
                day_shifts = shifts_by_person_date[(member["person_id"], d_str)]
                week_hours += sum(shift_hours(s["start_time"], s["end_time"]) for s in day_shifts)
                cell = {"state": "shift", "shifts": day_shifts, "leave": None, "leave_clash_ids": set()}
                # The shift still wins the cell, but a shift left standing on
                # a day of approved leave is now flagged rather than hiding
                # the leave completely (customer report, 2026-11-19: leave
                # approved after the rota was made simply didn't show).
                leave_row = _approved_leave_on(db, member["person_id"], d_str)
                if leave_row is not None:
                    clash_ids = {s["id"] for s in day_shifts if shift_clashes_with_leave(s, leave_row)}
                    if clash_ids:
                        cell["leave"] = leave_row
                        cell["leave_clash_ids"] = clash_ids
                        leave_clash_count += len(clash_ids)
            elif (leave_row := _approved_leave_on(db, member["person_id"], d_str)) is not None:
                cell = {"state": "leave", "leave": leave_row}
            elif (member["person_id"], d_str) in override_set:
                cell = {"state": "day_off", "override": True}
            elif not availability.get(WEEKDAY_KEYS[d.weekday()], True):
                cell = {"state": "day_off", "override": False}
            else:
                cell = {"state": "empty"}
            row_cells.append(cell)
        grid.append({"member": member, "cells": row_cells, "hours": round(week_hours, 2)})

    return flask.render_template(
        "rota/week.html",
        venue=venue,
        leave_type_labels=LEAVE_TYPE_LABELS,
        leave_type_short=LEAVE_TYPE_SHORT,
        leave_clash_count=leave_clash_count,
        week_start=week_start,
        dates=dates,
        date_strs=date_strs,
        grid=grid,
        open_shifts=open_shifts,
        open_shifts_by_date=open_shifts_by_date,
        released_open_ids=released_open_shift_ids(db, venue["id"], open_shifts),
        roles=roles,
        tags_by_date=tags_by_date,
        blocked_by_date=blocked_by_date,
        forecast=forecast,
        daily_cost=daily_cost,
        monday_options=_monday_options(db, venue["id"], week_start),
        week_cost=week_cost,
        week_notification=week_notification,
        week_changes=week_changes,
        pending_approval_count=pending_approval_count,
        prev_week=(week_start - timedelta(days=7)).isoformat(),
        next_week=(week_start + timedelta(days=7)).isoformat(),
    )


@rota_bp.route("/copy-week", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def copy_week():
    """Copies every shift (scheduled and open) from the currently-viewed
    week onto another week — not necessarily the next one, any week the
    admin picks. Each shift keeps its same day-of-week offset, person,
    role, and time. Skips (rather than overwrites) any target slot that
    would conflict — the target person already has a shift that day, or is
    on approved leave — same conflict rules as dragging a shift on the
    grid, so a copy can never silently double-book or combine shifts."""
    db = get_db()
    venue_id = flask.g.venue["id"]
    form = flask.request.form
    source_week_start = _monday_of(date.fromisoformat(form["source_week"]))
    target_week_start = _monday_of(date.fromisoformat(form["target_week"]))

    if source_week_start == target_week_start:
        flask.flash("Pick a different week to copy into.", "error")
        return flask.redirect(flask.url_for("rota_grid.week", week=source_week_start.isoformat()))

    source_dates = _week_dates(source_week_start)
    source_shifts = db.execute(
        "SELECT * FROM shift WHERE venue_id = ? AND shift_date BETWEEN ? AND ?",
        (venue_id, source_dates[0].isoformat(), source_dates[-1].isoformat()),
    ).fetchall()

    if not source_shifts:
        flask.flash("No shifts in that week to copy.", "error")
        return flask.redirect(flask.url_for("rota_grid.week", week=source_week_start.isoformat()))

    copied = 0
    skipped = 0
    for s in source_shifts:
        offset_days = (date.fromisoformat(s["shift_date"]) - source_week_start).days
        target_date = (target_week_start + timedelta(days=offset_days)).isoformat()

        if s["person_id"] is not None:
            on_leave = db.execute(
                """SELECT 1 FROM leave_request WHERE person_id = ? AND status = 'approved'
                   AND start_date <= ? AND end_date >= ?""",
                (s["person_id"], target_date, target_date),
            ).fetchone()
            already_has_shift = db.execute(
                "SELECT 1 FROM shift WHERE venue_id = ? AND person_id = ? AND shift_date = ? AND status = 'scheduled'",
                (venue_id, s["person_id"], target_date),
            ).fetchone()
            if on_leave is not None or already_has_shift is not None:
                skipped += 1
                continue

        db.execute(
            """INSERT INTO shift (venue_id, person_id, venue_role_id, shift_date, start_time, end_time, status)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (venue_id, s["person_id"], s["venue_role_id"], target_date, s["start_time"], s["end_time"], s["status"]),
        )
        copied += 1

    db.commit()
    message = f"Copied {copied} shift(s) to the week of {target_week_start.isoformat()}."
    if skipped:
        message += f" Skipped {skipped} that would have conflicted with an existing shift or approved leave."
    flask.flash(message)
    return flask.redirect(flask.url_for("rota_grid.week", week=target_week_start.isoformat()))


@rota_bp.route("/clear-week", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def clear_week():
    """Deletes every shift (scheduled and open) in the currently-viewed
    week — a fast reset when a week needs rebuilding from scratch. Scoped
    to shifts only, same as copy_week: leave requests, day-off overrides,
    and event tags are untouched, since those aren't part of "the rota" in
    the same throwaway-and-rebuild sense a shift is.

    Shifts with an attendance row are KEPT, not cleared. Recorded clock-in/
    out hours are payroll evidence, and attendance can't outlive its shift:
    attendance.shift_id is NOT NULL with an FK to shift, and payroll gets
    the person, venue and date through that shift. So clearing the shift
    would mean losing the hours — the flash says how many were kept and
    why. The other FK children (swap requests, open-shift notifications,
    missed-clock-in log) go with their shift, same as delete_shift, or the
    shift DELETE would fail on the foreign key."""
    db = get_db()
    venue_id = flask.g.venue["id"]
    week_start = _monday_of(date.fromisoformat(flask.request.form["week"]))
    week_end = week_start + timedelta(days=6)

    shift_ids = [
        r["id"]
        for r in db.execute(
            """SELECT id FROM shift WHERE venue_id = ? AND shift_date BETWEEN ? AND ?
               AND id NOT IN (SELECT shift_id FROM attendance)""",
            (venue_id, week_start.isoformat(), week_end.isoformat()),
        ).fetchall()
    ]
    kept = db.execute(
        """SELECT COUNT(*) FROM shift WHERE venue_id = ? AND shift_date BETWEEN ? AND ?
           AND id IN (SELECT shift_id FROM attendance)""",
        (venue_id, week_start.isoformat(), week_end.isoformat()),
    ).fetchone()[0]

    for shift_id in shift_ids:
        db.execute("DELETE FROM shift_open_notification WHERE shift_id = ?", (shift_id,))
        db.execute("DELETE FROM shift_swap_request WHERE shift_id = ?", (shift_id,))
        db.execute("DELETE FROM shift_notification_log WHERE shift_id = ?", (shift_id,))
        db.execute("DELETE FROM shift WHERE id = ? AND venue_id = ?", (shift_id, venue_id))
    db.commit()

    message = f"Cleared {len(shift_ids)} shift(s) from the week of {week_start.day} {week_start.strftime('%B %Y')}."
    if kept:
        message += (
            f" Kept {kept} shift(s) that already have clock-in/out hours recorded,"
            " so those hours stay in Payroll."
        )
    flask.flash(message)
    return flask.redirect(flask.url_for("rota_grid.week", week=week_start.isoformat()))


@rota_bp.route("/notify-week", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def notify_week():
    """Pushes each staff member their shift times for the currently-viewed
    week, once only — the whole point of the unnotified/notified status is
    that staff don't get re-spammed every time the admin re-visits the
    week. week_notification's PRIMARY KEY (venue_id, week_start_date)
    enforces that at the data level; this check is what turns "would
    violate that" into a friendly flash instead of a 500."""
    db = get_db()
    venue = flask.g.venue
    week_start = _monday_of(date.fromisoformat(flask.request.form["week"]))
    week_end = week_start + timedelta(days=6)

    already_notified = db.execute(
        "SELECT 1 FROM week_notification WHERE venue_id = ? AND week_start_date = ?",
        (venue["id"], week_start.isoformat()),
    ).fetchone()
    if already_notified is not None:
        flask.flash("This week has already been notified — it can't be sent again.", "error")
        return flask.redirect(flask.url_for("rota_grid.week", week=week_start.isoformat()))

    rostered = _rostered_week(db, venue["id"], week_start)
    if not rostered:
        flask.flash("No scheduled shifts to notify for this week.", "error")
        return flask.redirect(flask.url_for("rota_grid.week", week=week_start.isoformat()))

    week_label = f"{week_start.day} {week_start.strftime('%B %Y')}"
    notified = 0
    for person_id, entry in rostered.items():
        person = entry["person"]
        message = f"Your shifts for the week of {week_label}:\n{entry['shifts_text']}"
        if person["email"]:
            send_email(person["email"], f"Your shifts for the week of {week_label}", message)
        if person["mobile"]:
            send_sms(person["mobile"], message)
        if person["email"] or person["mobile"]:
            notified += 1
        _record_week_sent(db, venue["id"], week_start, person_id, entry["shifts_text"])

    db.execute(
        "INSERT INTO week_notification (venue_id, week_start_date, notified_by_person_id, recipient_count) VALUES (?, ?, ?, ?)",
        (venue["id"], week_start.isoformat(), flask.g.person["id"] if flask.g.person else None, notified),
    )
    db.commit()
    flask.flash(f"Notified {notified} staff member(s) about their shifts for the week of {week_label}.")
    return flask.redirect(flask.url_for("rota_grid.week", week=week_start.isoformat()))


def _rostered_week(db, venue_id, week_start: date) -> dict:
    """{person_id: {"person": row, "shifts_text": "Mon 3 Aug: 09:00-17:00\\n..."}}
    for everyone with a planned shift that week. shifts_text is both what the
    person is sent and what is kept in week_notification_sent to tell later
    whether their week has changed, so the two can't drift apart. Unplanned
    (ad_hoc) shifts are left out: one exists because the person clocked in, so
    it is no news to them and must not make the week read as changed."""
    rows = db.execute(
        """SELECT shift.shift_date, shift.start_time, shift.end_time, person.id AS person_id,
                  person.name, person.email, person.mobile
           FROM shift JOIN person ON person.id = shift.person_id
           WHERE shift.venue_id = ? AND shift.status = 'scheduled' AND shift.origin != 'ad_hoc'
           AND shift.shift_date BETWEEN ? AND ?
           ORDER BY person.name, shift.shift_date, shift.start_time""",
        (venue_id, week_start.isoformat(), (week_start + timedelta(days=6)).isoformat()),
    ).fetchall()
    rostered = {}
    for s in rows:
        shift_date = date.fromisoformat(s["shift_date"])
        line = f"{shift_date.strftime('%a')} {shift_date.day} {shift_date.strftime('%b')}: {s['start_time']}-{s['end_time']}"
        rostered.setdefault(s["person_id"], {"person": s, "lines": []})["lines"].append(line)
    return {pid: {"person": e["person"], "shifts_text": "\n".join(e["lines"])} for pid, e in rostered.items()}


def _record_week_sent(db, venue_id, week_start: date, person_id, shifts_text):
    db.execute(
        """INSERT INTO week_notification_sent (venue_id, week_start_date, person_id, shifts_text)
           VALUES (?, ?, ?, ?)
           ON CONFLICT (venue_id, week_start_date, person_id)
           DO UPDATE SET shifts_text = excluded.shifts_text, sent_at = datetime('now')""",
        (venue_id, week_start.isoformat(), person_id, shifts_text),
    )


def _week_changes(db, venue_id, week_start: date) -> dict | None:
    """Who needs telling again about an already-notified week, or None when
    nobody does. {"people": [{"person_id", "person", "shifts_text"}], "untracked": bool}
    -- shifts_text is "" for someone who was sent shifts and now has none.

    None for a week that is over: correcting last week's rota is bookkeeping,
    and texting staff about shifts they have already worked would be absurd.

    "untracked" is a week notified before week_notification_sent existed.
    There is no record of what anyone was sent, so it can't be said who has
    changed; while the week is still running it can be sent to everyone
    rostered once more, which also starts tracking it."""
    if week_start + timedelta(days=6) < uk_today():
        return None
    rostered = _rostered_week(db, venue_id, week_start)
    sent = {
        row["person_id"]: row["shifts_text"]
        for row in db.execute(
            "SELECT person_id, shifts_text FROM week_notification_sent WHERE venue_id = ? AND week_start_date = ?",
            (venue_id, week_start.isoformat()),
        ).fetchall()
    }
    people = [
        {"person_id": pid, "person": entry["person"], "shifts_text": entry["shifts_text"]}
        for pid, entry in rostered.items() if sent.get(pid) != entry["shifts_text"]
    ]
    for pid in sent.keys() - rostered.keys():
        # Somebody who has since left the venue is not told their shifts have
        # gone; person stays None and their record is simply cleared.
        person = db.execute(
            """SELECT person.id AS person_id, person.name, person.email, person.mobile
               FROM person JOIN venue_membership ON venue_membership.person_id = person.id
               WHERE person.id = ? AND venue_membership.venue_id = ? AND venue_membership.status = 'active'""",
            (pid, venue_id),
        ).fetchone()
        people.append({"person_id": pid, "person": person, "shifts_text": ""})
    if not people:
        return None
    return {"people": people, "untracked": not sent}


@rota_bp.route("/notify-week-changes", methods=["POST"])
@limiter.limit("12 per hour; 40 per day", key_func=by_venue)
@require_permission("app_admin", "rota_admin")
def notify_week_changes():
    """Customer report, 2026-10-13: once a week had been notified, a later
    change to it reached nobody, and there was no way to send it again.
    Messages only the people whose shifts differ from what they were last
    sent, so the once-only rule's purpose (nobody is re-spammed) still holds."""
    db = get_db()
    venue = flask.g.venue
    week_start = _monday_of(date.fromisoformat(flask.request.form["week"]))
    back = flask.redirect(flask.url_for("rota_grid.week", week=week_start.isoformat()))

    already_notified = db.execute(
        "SELECT 1 FROM week_notification WHERE venue_id = ? AND week_start_date = ?",
        (venue["id"], week_start.isoformat()),
    ).fetchone()
    if already_notified is None:
        flask.flash("This week hasn't been sent to staff yet.", "error")
        return back
    changes = _week_changes(db, venue["id"], week_start)
    if changes is None:
        flask.flash("Nothing has changed since this week was sent, so nobody was messaged.", "error")
        return back

    week_label = f"{week_start.day} {week_start.strftime('%B %Y')}"
    if changes["untracked"]:
        subject = f"Your shifts for the week of {week_label}"
        intro = f"{subject}:"
    else:
        subject = f"Your shifts for the week of {week_label} have changed"
        intro = f"{subject}. They are now:"
    notified = 0
    for entry in changes["people"]:
        person, shifts_text = entry["person"], entry["shifts_text"]
        if shifts_text:
            message = f"{intro}\n{shifts_text}"
            _record_week_sent(db, venue["id"], week_start, entry["person_id"], shifts_text)
        else:
            message = f"{subject}. You are no longer on the rota that week."
            db.execute(
                "DELETE FROM week_notification_sent WHERE venue_id = ? AND week_start_date = ? AND person_id = ?",
                (venue["id"], week_start.isoformat(), entry["person_id"]),
            )
        if person is None:
            continue
        if person["email"]:
            send_email(person["email"], subject, message)
        if person["mobile"]:
            send_sms(person["mobile"], message)
        if person["email"] or person["mobile"]:
            notified += 1

    db.execute(
        "UPDATE week_notification SET notified_at = datetime('now') WHERE venue_id = ? AND week_start_date = ?",
        (venue["id"], week_start.isoformat()),
    )
    db.commit()
    if changes["untracked"]:
        flask.flash(f"Sent {notified} staff member(s) their shifts for the week of {week_label} again.")
    else:
        flask.flash(f"Notified {notified} staff member(s) whose shifts changed for the week of {week_label}.")
    return back


@rota_bp.route("/cell/<int:person_id>/<on_date>")
@require_permission("app_admin", "rota_admin")
def cell(person_id, on_date):
    db = get_db()
    venue = flask.g.venue
    person = db.execute("SELECT * FROM person WHERE id = ?", (person_id,)).fetchone()
    # LEFT JOIN attendance so the panel can show the actual clock-in/out
    # time next to the scheduled one — previously only ever shown to the
    # staff member themselves (app/staff_portal.py), never to an admin.
    shifts = db.execute(
        """SELECT shift.*, attendance.clock_in_at, attendance.clock_out_at,
                  attendance.variance_flag, attendance.clock_in_location_confirmed,
                  attendance.clock_out_location_confirmed, attendance.approval_status,
                  attendance.photo_url
           FROM shift
           LEFT JOIN attendance ON attendance.shift_id = shift.id
           WHERE shift.venue_id = ? AND shift.person_id = ? AND shift.shift_date = ?""",
        (venue["id"], person_id, on_date),
    ).fetchall()
    override = db.execute(
        "SELECT * FROM day_off_override WHERE venue_id = ? AND person_id = ? AND override_date = ?",
        (venue["id"], person_id, on_date),
    ).fetchone()
    # Real report, 2026-08-19: no way to take someone off approved leave.
    # decline_leave already works fine on an approved request (no status
    # restriction in its own WHERE clause) — the actual gap was that
    # leave_queue only ever lists PENDING requests, so once approved, a
    # leave_request became invisible everywhere except the grid's own palm-
    # tree icon for the date, with no way to reach the request that made
    # it show up. Surfaced here, right where an admin actually lands after
    # clicking that icon.
    approved_leave = db.execute(
        """SELECT * FROM leave_request WHERE person_id = ? AND venue_id = ? AND status = 'approved'
           AND start_date <= ? AND end_date >= ?""",
        (person_id, venue["id"], on_date, on_date),
    ).fetchone()
    roles = active_roles(db, venue["id"])
    roles_on_shifts = active_roles(db, venue["id"], include_ids=[s["venue_role_id"] for s in shifts])
    return flask.render_template(
        "rota/cell.html", person=person, on_date=on_date, shifts=shifts, override=override,
        approved_leave=approved_leave, leave_type_labels=LEAVE_TYPE_LABELS, roles=roles,
        roles_on_shifts=roles_on_shifts,
    )


@rota_bp.route("/shift/create", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_shift():
    """Also doubles as "add a brand-new open shift" (spec §5.4) when no
    person_id is given — e.g. from the Open shifts panel, where there's no
    grid cell to tap since an open shift isn't tied to anyone yet. Avoids
    the old two-step workaround of creating a scheduled shift for someone
    and then immediately opening it back up."""
    db = get_db()
    form = flask.request.form
    person_id = form.get("person_id", type=int)
    # A posted person_id must be an active member of THIS venue — otherwise a
    # scheduled shift could be created against someone at another venue.
    if person_id is not None:
        is_staff_here = db.execute(
            "SELECT 1 FROM venue_membership WHERE person_id = ? AND venue_id = ? AND status = 'active'",
            (person_id, flask.g.venue["id"]),
        ).fetchone()
        if is_staff_here is None:
            flask.abort(404)
    status = "scheduled" if person_id else "open"
    db.execute(
        """INSERT INTO shift (venue_id, person_id, venue_role_id, shift_date, start_time, end_time, status)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            flask.g.venue["id"], person_id, form.get("venue_role_id", type=int) or None,
            form["shift_date"], form["start_time"], form["end_time"], status,
        ),
    )
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=form.get("shift_date")))


@rota_bp.route("/shift/<int:shift_id>/update", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def update_shift(shift_id):
    db = get_db()
    form = flask.request.form
    db.execute(
        "UPDATE shift SET start_time = ?, end_time = ?, venue_role_id = ? WHERE id = ? AND venue_id = ?",
        (form["start_time"], form["end_time"], form.get("venue_role_id", type=int) or None, shift_id, flask.g.venue["id"]),
    )
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=form.get("shift_date")))


@rota_bp.route("/shift/<int:shift_id>/attendance", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def edit_attendance(shift_id):
    """Real report, 2026-08-19: no way for an admin to fix a clock time
    when someone forgot to clock in or out — the only clock-in/out entry
    point was the staff member's own device, at the moment it happened.
    Time-only inputs (HH:MM) are combined with the shift's own date to
    build the full datetime attendance.clock_in_at/clock_out_at expect;
    an end time earlier than the start time is treated as crossing
    midnight (shift_date + 1), matching how a real clock-out naturally
    lands on the next calendar day for an overnight shift. Deliberately
    leaves location/photo/approval columns alone — untouched on an
    existing row, defaulted (all NULL/'') on a fresh one, since an
    admin-entered time doesn't need any of that."""
    db = get_db()
    shift_row = db.execute(
        "SELECT * FROM shift WHERE id = ? AND venue_id = ?", (shift_id, flask.g.venue["id"])
    ).fetchone()
    if shift_row is None:
        flask.abort(404)

    form = flask.request.form
    clock_in_time = (form.get("clock_in_time") or "").strip()
    clock_out_time = (form.get("clock_out_time") or "").strip()
    back_to_cell = flask.url_for("rota_grid.cell", person_id=shift_row["person_id"], on_date=shift_row["shift_date"])
    if clock_out_time and not clock_in_time:
        # 2026-09-15: a clock-out saved with the clock-in box emptied wiped the
        # existing clock-in (the upsert below writes both columns), and a
        # clock-out with no clock-in has no length to pay. The payroll report
        # now lists such a record rather than failing on it, but there is no
        # reason to let one be created: refuse, and change nothing.
        flask.flash(
            "Add the time they clocked in as well. A clock-out on its own can't be "
            "counted towards their hours, so nothing was changed.",
            "error",
        )
        return flask.redirect(back_to_cell)
    clock_in_at = f"{shift_row['shift_date']} {clock_in_time}:00" if clock_in_time else None
    clock_out_date = shift_row["shift_date"]
    if clock_in_time and clock_out_time and clock_out_time < clock_in_time:
        clock_out_date = (date.fromisoformat(shift_row["shift_date"]) + timedelta(days=1)).isoformat()
    clock_out_at = f"{clock_out_date} {clock_out_time}:00" if clock_out_time else None

    db.execute(
        """INSERT INTO attendance (shift_id, clock_in_at, clock_out_at)
           VALUES (?, ?, ?)
           ON CONFLICT(shift_id) DO UPDATE SET clock_in_at = excluded.clock_in_at,
           clock_out_at = excluded.clock_out_at""",
        (shift_id, clock_in_at, clock_out_at),
    )
    db.commit()
    flask.flash("Clock times updated.")
    return flask.redirect(back_to_cell)


@rota_bp.route("/shift/<int:shift_id>/move", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def move_shift(shift_id):
    """Drag-and-drop target (app/static/rota_dragdrop.js): reassigns a
    shift to a different person and/or date in one step — the same thing
    dropping it onto a different grid cell means. JSON in/out (not a form
    redirect like the other shift routes) since it's called from JS, not a
    page navigation.

    2026-08-19: also handles the Open row as a genuine drag target/source,
    not just person cells — dropping a scheduled shift there un-assigns it
    (status='open', same as the "Mark as open" button); dragging an open
    shift onto a person claims it for them (status='scheduled'), same as
    claim_open_shift but admin-initiated. The target cell's data-person-id
    is simply absent for the Open row (see week.html), so an absent
    person_id in the JSON body is what means "make it open" here — not a
    separate endpoint, since every other rule (attendance guard, leave
    conflict, one-shift-per-day) applies identically regardless of which
    direction the shift is moving."""
    db = get_db()
    venue_id = flask.g.venue["id"]
    data = flask.request.get_json(silent=True) or {}
    raw_person_id = data.get("person_id")
    new_date = data.get("shift_date")
    if not new_date:
        return flask.jsonify({"error": "Invalid target."}), 400

    new_person_id = None
    if raw_person_id not in (None, "", "null"):
        try:
            new_person_id = int(raw_person_id)
        except (TypeError, ValueError):
            return flask.jsonify({"error": "Invalid target."}), 400

    shift_row = db.execute(
        "SELECT * FROM shift WHERE id = ? AND venue_id = ? AND status IN ('scheduled', 'open')", (shift_id, venue_id)
    ).fetchone()
    if shift_row is None:
        return flask.jsonify({"error": "That shift no longer exists."}), 404

    # Real bug this guards against: attendance is keyed by shift_id, not by
    # date, so moving a shift that's already been clocked in/out for used to
    # silently carry that clock-in/out data along to the new person/date —
    # confirmed live, a shift moved to a new day kept showing "clocked in"
    # from several days earlier, which also made the missed-clock-in/staff
    # reminder checks wrongly think the (new) shift was already covered.
    # Attendance is a real historical + payroll-relevant record, so it's
    # blocked outright rather than silently discarded — moving is only ever
    # meant for a not-yet-worked shift. (An 'open' shift can never actually
    # have attendance — clock_in() requires a matching person_id, and an
    # open shift's is NULL — so this only ever bites the scheduled->open
    # direction in practice, but the check applies uniformly either way.)
    has_attendance = db.execute("SELECT 1 FROM attendance WHERE shift_id = ?", (shift_id,)).fetchone()
    if has_attendance is not None:
        return flask.jsonify({
            "error": "That shift already has clock-in/out recorded and can't be moved — "
                     "delete it and create a new shift instead if it needs to change.",
        }), 409

    if new_person_id is None:
        # Dropped onto the Open row — becomes (or stays) unassigned. Keeps
        # its venue_role_id untouched, which is what notify_open_shift's
        # role-targeted alert relies on.
        db.execute(
            "UPDATE shift SET person_id = NULL, status = 'open', shift_date = ? WHERE id = ? AND venue_id = ?",
            (new_date, shift_id, venue_id),
        )
        db.commit()
        return flask.jsonify({"ok": True})

    is_billable_staff = db.execute(
        """SELECT 1 FROM venue_membership
           JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.person_id = ? AND venue_membership.venue_id = ? AND venue_membership.status = 'active'""",
        (new_person_id, venue_id),
    ).fetchone()
    if is_billable_staff is None:
        return flask.jsonify({"error": "That's not an active staff member here."}), 400

    on_leave = db.execute(
        """SELECT 1 FROM leave_request WHERE person_id = ? AND status = 'approved'
           AND start_date <= ? AND end_date >= ?""",
        (new_person_id, new_date, new_date),
    ).fetchone()
    if on_leave is not None:
        return flask.jsonify({"error": "That person is on approved leave that day."}), 409

    already_has_shift = db.execute(
        """SELECT 1 FROM shift WHERE venue_id = ? AND person_id = ? AND shift_date = ?
           AND status = 'scheduled' AND id != ?""",
        (venue_id, new_person_id, new_date, shift_id),
    ).fetchone()
    if already_has_shift is not None:
        return flask.jsonify({"error": "That person already has a shift that day."}), 409

    db.execute(
        "UPDATE shift SET person_id = ?, shift_date = ?, status = 'scheduled' WHERE id = ? AND venue_id = ?",
        (new_person_id, new_date, shift_id, venue_id),
    )
    db.commit()
    return flask.jsonify({"ok": True})


@rota_bp.route("/shift/<int:shift_id>/delete", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def delete_shift(shift_id):
    """Deletes a shift and the rows that reference it by foreign key (open-
    shift notifications, swap requests, the missed-clock-in log), which
    make no sense pointing at a shift that no longer exists.

    A shift with an attendance row is REFUSED, same rule as clear_week:
    recorded clock-in/out hours are payroll evidence, attendance can't
    outlive its shift, and payroll reads hours through the shift, so
    deleting it would silently drop worked hours from Payroll.

    The venue check comes first. The child deletes are keyed by shift_id
    alone, so before this check an admin of one venue could post another
    venue's shift id and wipe its attendance even though the shift itself
    survived."""
    db = get_db()
    row = db.execute("SELECT shift_date FROM shift WHERE id = ? AND venue_id = ?", (shift_id, flask.g.venue["id"])).fetchone()
    if row is None:
        flask.abort(404)
    if db.execute("SELECT 1 FROM attendance WHERE shift_id = ?", (shift_id,)).fetchone():
        flask.flash(
            "This shift has clock-in/out hours recorded, so it can't be deleted — "
            "deleting it would take those hours out of Payroll.",
            "error",
        )
        return flask.redirect(flask.url_for("rota_grid.week", week=row["shift_date"]))
    db.execute("DELETE FROM shift_open_notification WHERE shift_id = ?", (shift_id,))
    db.execute("DELETE FROM shift_swap_request WHERE shift_id = ?", (shift_id,))
    db.execute("DELETE FROM shift_notification_log WHERE shift_id = ?", (shift_id,))
    db.execute("DELETE FROM shift WHERE id = ? AND venue_id = ?", (shift_id, flask.g.venue["id"]))
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=row["shift_date"]))


@rota_bp.route("/day-off-override/create", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_override():
    db = get_db()
    form = flask.request.form
    db.execute(
        """INSERT INTO day_off_override (venue_id, person_id, override_date, note) VALUES (?, ?, ?, ?)
           ON CONFLICT(venue_id, person_id, override_date) DO NOTHING""",
        (flask.g.venue["id"], form.get("person_id", type=int), form["override_date"], form.get("note", "").strip() or None),
    )
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=form.get("override_date")))


@rota_bp.route("/day-off-override/<int:override_id>/delete", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def delete_override(override_id):
    db = get_db()
    row = db.execute(
        "SELECT override_date FROM day_off_override WHERE id = ? AND venue_id = ?", (override_id, flask.g.venue["id"])
    ).fetchone()
    db.execute("DELETE FROM day_off_override WHERE id = ? AND venue_id = ?", (override_id, flask.g.venue["id"]))
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=row["override_date"] if row else None))


# ---------- Open shifts (spec §5.4) ----------


@rota_bp.route("/open-shift/<int:shift_id>")
@require_permission("app_admin", "rota_admin")
def open_shift_panel(shift_id):
    """The tap target for an open-shift chip on the grid's "Open" row —
    the same one-consistent-panel pattern every other cell already uses
    (see cell() above), just for a shift that isn't tied to any person's
    row."""
    db = get_db()
    shift_row = db.execute(
        """SELECT shift.*, venue_role.name AS role_name FROM shift
           LEFT JOIN venue_role ON venue_role.id = shift.venue_role_id
           WHERE shift.id = ? AND shift.venue_id = ? AND shift.status = 'open'""",
        (shift_id, flask.g.venue["id"]),
    ).fetchone()
    if shift_row is None:
        flask.abort(404)
    released = shift_row["id"] in released_open_shift_ids(db, flask.g.venue["id"], [shift_row])
    return flask.render_template("rota/open_shift_panel.html", shift=shift_row, released=released)


@rota_bp.route("/open-shift/day/<on_date>")
@require_permission("app_admin", "rota_admin")
def open_shift_day(on_date):
    """The tap target for the Open row's cell on a given date — whether it
    already has open shifts or not — mirroring cell()'s role for a person's
    row: list what's there for this date, inline actions per shift, and an
    "add another" form pre-filled with the date. 2026-08-19, alongside
    making the Open row draggable like a real row, so a date with no open
    shifts yet is reachable directly from the grid instead of only via the
    separate form at the bottom of the page."""
    db = get_db()
    venue = flask.g.venue
    shifts = db.execute(
        """SELECT shift.*, venue_role.name AS role_name FROM shift
           LEFT JOIN venue_role ON venue_role.id = shift.venue_role_id
           WHERE shift.venue_id = ? AND shift.shift_date = ? AND shift.status = 'open'
           ORDER BY shift.start_time""",
        (venue["id"], on_date),
    ).fetchall()
    roles = active_roles(db, venue["id"])
    return flask.render_template(
        "rota/open_shift_day.html", on_date=on_date, shifts=shifts, roles=roles,
        released_open_ids=released_open_shift_ids(db, venue["id"], shifts),
    )


@rota_bp.route("/shift/<int:shift_id>/open", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def open_shift(shift_id):
    db = get_db()
    row = db.execute("SELECT shift_date FROM shift WHERE id = ? AND venue_id = ?", (shift_id, flask.g.venue["id"])).fetchone()
    # Same rule as move_shift and delete_shift: recorded hours stay with the
    # person who worked them. Opening a clocked shift used to blank its
    # person, which dropped those hours out of Payroll without a word and
    # handed the old clock-in to whoever claimed it (review, 26 November 2026).
    if row is not None and db.execute("SELECT 1 FROM attendance WHERE shift_id = ?", (shift_id,)).fetchone():
        flask.flash("That shift already has clock-in/out recorded, so it can't be marked as open — "
                    "add a new shift for the cover instead.", "error")
        return flask.redirect(flask.url_for("rota_grid.week", week=row["shift_date"]))
    db.execute(
        "UPDATE shift SET status = 'open', person_id = NULL WHERE id = ? AND venue_id = ?",
        (shift_id, flask.g.venue["id"]),
    )
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=row["shift_date"] if row else None))


@rota_bp.route("/shift/<int:shift_id>/notify", methods=["POST"])
@limiter.limit("12 per hour; 40 per day", key_func=by_venue)
@require_permission("app_admin", "rota_admin")
def notify_open_shift(shift_id):
    db = get_db()
    venue = flask.g.venue
    shift_row = db.execute(
        "SELECT * FROM shift WHERE id = ? AND venue_id = ? AND status = 'open'", (shift_id, venue["id"])
    ).fetchone()
    if shift_row is None:
        flask.abort(404)

    query = """SELECT DISTINCT person.mobile FROM venue_membership
               JOIN person ON person.id = venue_membership.person_id
               JOIN app_access ON app_access.venue_membership_id = venue_membership.id
               WHERE venue_membership.venue_id = ? AND venue_membership.status = 'active'
               AND app_access.status = 'active' AND person.mobile IS NOT NULL
               AND app_access.app_id = (SELECT id FROM app WHERE key = 'rotapulse')"""
    params = [venue["id"]]
    if shift_row["venue_role_id"]:
        query += " AND venue_membership.job_role_id = ?"
        params.append(shift_row["venue_role_id"])
    recipients = db.execute(query, params).fetchall()

    claim_url = flask.url_for("staff_portal.claim_open_shift_prompt", slug=flask.g.slug, shift_id=shift_id, _external=True)
    message = (
        f"Open shift at {venue['name']}: {format_uk_date(shift_row['shift_date'])} {shift_row['start_time']}-"
        f"{shift_row['end_time']}. First to claim gets it: {claim_url}"
    )
    for r in recipients:
        send_sms(r["mobile"], message)

    db.execute(
        "INSERT INTO shift_open_notification (shift_id, sent_by_person_id, recipient_count) VALUES (?, ?, ?)",
        (shift_id, flask.g.person["id"] if flask.g.person else None, len(recipients)),
    )
    db.commit()
    flask.flash(f"Notified {len(recipients)} staff about the open shift.")
    return flask.redirect(flask.url_for("rota_grid.week", week=shift_row["shift_date"]))


# ---------- Shift swaps (spec §5.5) ----------


@rota_bp.route("/swap/<int:swap_id>/approve", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def approve_swap(swap_id):
    db = get_db()
    venue_id = flask.g.venue["id"]
    # Scope the swap to the caller's venue by joining it to its shift — the
    # swap request row itself carries no venue_id, so without this join an
    # admin at one venue could approve another venue's swap by id (IDOR).
    swap_row = db.execute(
        """SELECT shift_swap_request.* FROM shift_swap_request
           JOIN shift ON shift.id = shift_swap_request.shift_id
           WHERE shift_swap_request.id = ? AND shift.venue_id = ?""",
        (swap_id, venue_id),
    ).fetchone()
    if swap_row is None or swap_row["status"] != "pending_admin":
        flask.abort(404)
    # The UPDATE also re-asserts venue_id so it can never touch another
    # venue's shift even if a swap row were somehow mis-pointed.
    db.execute(
        "UPDATE shift SET person_id = ? WHERE id = ? AND venue_id = ?",
        (swap_row["to_person_id"], swap_row["shift_id"], venue_id),
    )
    db.execute(
        "UPDATE shift_swap_request SET status = 'approved', admin_decided_at = datetime('now'), admin_decided_by_person_id = ? WHERE id = ?",
        (flask.g.person["id"] if flask.g.person else None, swap_id),
    )
    db.commit()
    flask.flash("Swap approved.")
    return flask.redirect(flask.url_for("rota_grid.week"))


@rota_bp.route("/swap/<int:swap_id>/decline", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def decline_swap(swap_id):
    db = get_db()
    venue_id = flask.g.venue["id"]
    # Scope to the caller's venue via the swap's shift (the swap row has no
    # venue_id) — 404 on a miss so another venue's swap can't be declined.
    cur = db.execute(
        """UPDATE shift_swap_request SET status = 'declined', admin_decided_at = datetime('now'),
           admin_decided_by_person_id = ?
           WHERE id = ? AND shift_id IN (SELECT id FROM shift WHERE venue_id = ?)""",
        (flask.g.person["id"] if flask.g.person else None, swap_id, venue_id),
    )
    if cur.rowcount == 0:
        flask.abort(404)
    db.commit()
    flask.flash("Swap declined.")
    return flask.redirect(flask.url_for("rota_grid.week"))


@rota_bp.route("/swaps")
@require_permission("app_admin", "rota_admin")
def swaps():
    db = get_db()
    rows = db.execute(
        """SELECT shift_swap_request.*, shift.shift_date, shift.start_time, shift.end_time,
                  from_person.name AS from_name, to_person.name AS to_name
           FROM shift_swap_request
           JOIN shift ON shift.id = shift_swap_request.shift_id
           JOIN person AS from_person ON from_person.id = shift_swap_request.from_person_id
           JOIN person AS to_person ON to_person.id = shift_swap_request.to_person_id
           WHERE shift.venue_id = ? AND shift_swap_request.status = 'pending_admin'
           ORDER BY shift_swap_request.requested_at""",
        (flask.g.venue["id"],),
    ).fetchall()
    return flask.render_template("rota/swaps.html", swaps=rows)


# ---------- Ad-hoc/early-start attendance approval (spec extension, 2026-08-18) ----------
# Two clock-in paths land here needing sign-off: a fully ad-hoc shift
# (app/staff_portal.py::start_ad_hoc_shift, shift.origin='ad_hoc') and an
# early start against a REAL rostered shift, more than
# staff_portal.EARLY_CLOCK_IN_GRACE_MINUTES before its planned start. Both
# just set attendance.approval_status='pending' — this doesn't care which
# case it is, it only acts on that column. Approval doesn't have to happen
# in real time (explicitly not urgent, per the request that shaped this) —
# it's the record of a decision that matters, not the timing of it.


@rota_bp.route("/approvals")
@require_permission("app_admin", "rota_admin")
def approvals_queue():
    db = get_db()
    rows = db.execute(
        """SELECT shift.*, attendance.clock_in_at, attendance.clock_out_at, attendance.photo_url, person.name
           FROM attendance
           JOIN shift ON shift.id = attendance.shift_id
           JOIN person ON person.id = shift.person_id
           WHERE shift.venue_id = ? AND attendance.approval_status = 'pending'
           ORDER BY attendance.clock_in_at""",
        (flask.g.venue["id"],),
    ).fetchall()
    return flask.render_template("rota/approvals.html", rows=rows)


@rota_bp.route("/shift/<int:shift_id>/attendance/approve", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def approve_attendance(shift_id):
    db = get_db()
    # Scope to this venue via the shift join, same IDOR guard as approve_swap.
    row = db.execute(
        """SELECT attendance.id FROM attendance JOIN shift ON shift.id = attendance.shift_id
           WHERE attendance.shift_id = ? AND shift.venue_id = ? AND attendance.approval_status = 'pending'""",
        (shift_id, flask.g.venue["id"]),
    ).fetchone()
    if row is None:
        flask.abort(404)
    db.execute(
        """UPDATE attendance SET approval_status = 'approved', approval_decided_at = datetime('now'),
           approval_decided_by_person_id = ? WHERE shift_id = ?""",
        (flask.g.person["id"] if flask.g.person else None, shift_id),
    )
    db.commit()
    flask.flash("Approved.")
    return flask.redirect(flask.request.referrer or flask.url_for("rota_grid.approvals_queue"))


@rota_bp.route("/shift/<int:shift_id>/attendance/reject", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def reject_attendance(shift_id):
    db = get_db()
    row = db.execute(
        """SELECT attendance.id FROM attendance JOIN shift ON shift.id = attendance.shift_id
           WHERE attendance.shift_id = ? AND shift.venue_id = ? AND attendance.approval_status = 'pending'""",
        (shift_id, flask.g.venue["id"]),
    ).fetchone()
    if row is None:
        flask.abort(404)
    # The attendance record itself is kept, not deleted — an audit trail of
    # what was actually claimed, even once rejected (see payroll.py, which
    # excludes rejected rows from the pay totals but doesn't erase them).
    db.execute(
        """UPDATE attendance SET approval_status = 'rejected', approval_decided_at = datetime('now'),
           approval_decided_by_person_id = ? WHERE shift_id = ?""",
        (flask.g.person["id"] if flask.g.person else None, shift_id),
    )
    db.commit()
    flask.flash("Rejected — excluded from payroll. The record is kept for reference.")
    return flask.redirect(flask.request.referrer or flask.url_for("rota_grid.approvals_queue"))


# ---------- Leave approval ----------


@rota_bp.route("/leave")
@require_permission("app_admin", "rota_admin")
def leave_queue():
    db = get_db()
    rows = db.execute(
        """SELECT leave_request.*, person.name FROM leave_request
           JOIN person ON person.id = leave_request.person_id
           WHERE leave_request.venue_id = ? AND leave_request.status = 'pending'
           ORDER BY leave_request.requested_at""",
        (flask.g.venue["id"],),
    ).fetchall()
    # Real report, 2026-08-19: no way to take someone off approved leave —
    # once approved, a request dropped out of the queue above and became
    # invisible everywhere except the grid's own palm-tree icon for the
    # date (see the matching note on decline_leave). current_or_upcoming
    # only, so leave that's already finished doesn't pile up here forever.
    current_or_upcoming_leave = db.execute(
        """SELECT leave_request.*, person.name FROM leave_request
           JOIN person ON person.id = leave_request.person_id
           WHERE leave_request.venue_id = ? AND leave_request.status = 'approved' AND leave_request.end_date >= ?
           ORDER BY leave_request.start_date""",
        (flask.g.venue["id"], uk_today().isoformat()),
    ).fetchall()
    staff = _billable_staff(db, flask.g.venue["id"])
    today = uk_today()
    # Shifts still on the rota inside each request, so the clash is in front
    # of the manager BEFORE they approve, and stays listed against approved
    # leave until the rota is changed.
    rostered = {}
    for r in list(rows) + list(current_or_upcoming_leave):
        clashing = shifts_during_leave(db, r, today.isoformat())
        if clashing:
            rostered[r["id"]] = clashing
    return flask.render_template(
        "rota/leave_queue.html", requests=rows, current_or_upcoming_leave=current_or_upcoming_leave,
        rostered=rostered, describe_shifts=describe_shifts,
        staff=staff, leave_types=[(key, label) for key, label, _r, _a in LEAVE_TYPES],
        leave_type_labels=LEAVE_TYPE_LABELS,
        blocks=blocks_in_range(db, flask.g.venue["id"], today.isoformat(), "9999-12-31"),
        roles=active_roles(db, flask.g.venue["id"]),
        block_note_max=BLOCK_NOTE_MAX,
    )


@rota_bp.route("/leave/create", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_leave():
    """Lets an admin record leave directly on a staff member's behalf —
    e.g. after a phone call — rather than only being able to approve leave
    staff submitted themselves. Since the admin is the same person who'd
    otherwise approve a self-submitted request, this goes straight to
    'approved' rather than sitting in the pending queue first."""
    db = get_db()
    venue_id = flask.g.venue["id"]
    form = flask.request.form
    person_id = form.get("person_id", type=int)
    start_date = form.get("start_date")
    end_date = form.get("end_date")
    leave_type = (form.get("leave_type") or "paid").strip()
    start_portion = form.get("start_portion") if form.get("start_portion") in PORTIONS else "full"
    end_portion = form.get("end_portion") if form.get("end_portion") in PORTIONS else "full"
    note = (form.get("note") or "").strip() or None

    is_staff_here = db.execute(
        """SELECT 1 FROM venue_membership WHERE person_id = ? AND venue_id = ? AND status = 'active'""",
        (person_id, venue_id),
    ).fetchone()
    if not person_id or not is_staff_here or not start_date or not end_date or start_date > end_date:
        flask.flash("Choose a staff member and a valid date range.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))
    if leave_type not in LEAVE_TYPE_KEYS:
        flask.flash("Choose a type of leave.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))

    cur = db.execute(
        """INSERT INTO leave_request
           (person_id, venue_id, start_date, end_date, leave_type, start_portion, end_portion, note,
            status, decided_at, decided_by_person_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', datetime('now'), ?)""",
        (person_id, venue_id, start_date, end_date, leave_type, start_portion, end_portion, note,
         flask.g.person["id"] if flask.g.person else None),
    )
    # Approved the moment it is created, so its days and hours are settled now
    # (app/leave.py::freeze_counts) rather than recomputed on every read.
    freeze_counts(db, cur.lastrowid)
    db.commit()
    hrpulse_link.notify_changed(db, venue_id)
    # Deliberately a warning and not a refusal: a blocked date stops STAFF
    # requesting leave, it does not handcuff the landlord, who is the person
    # who set the block and is entitled to make an exception to it.
    clashes = blocked_dates_for(db, venue_id, person_id, start_date, end_date, leave_type)
    if clashes:
        flask.flash(f"Leave added, but note these dates are blocked: {describe_blocked_dates(clashes)}.",
                    "error")
    else:
        flask.flash("Leave added.")
    _flash_shifts_during_leave(db, cur.lastrowid)
    return flask.redirect(flask.url_for("rota_grid.leave_queue"))


def _flash_shifts_during_leave(db, leave_id) -> None:
    """Say so when leave that has just been approved or added still has
    shifts inside it. The shifts are left alone: deleting, reassigning or
    opening them up is the manager's decision, but they must not be able to
    approve a holiday and never learn the person was on the rota."""
    row = db.execute(
        """SELECT leave_request.*, person.name FROM leave_request
           JOIN person ON person.id = leave_request.person_id
           WHERE leave_request.id = ? AND leave_request.venue_id = ?""",
        (leave_id, flask.g.venue["id"]),
    ).fetchone()
    if row is None:
        return
    shifts = shifts_during_leave(db, row, uk_today().isoformat())
    if shifts:
        flask.flash(
            f"{row['name']} is still on the rota during this leave: {describe_shifts(shifts)}. "
            "Change the rota so the shift is covered.", "error")


@rota_bp.route("/leave/<int:leave_id>/approve", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def approve_leave(leave_id):
    """Only a still-pending request is approved. The queue only lists pending
    ones, so anything else is a double-click or a stale page, and acting on
    it would text the person "approved" a second time (or re-approve leave
    that had since been declined or removed)."""
    db = get_db()
    cur = db.execute(
        """UPDATE leave_request SET status = 'approved', decided_at = datetime('now'), decided_by_person_id = ?
           WHERE id = ? AND venue_id = ? AND status = 'pending'""",
        (flask.g.person["id"] if flask.g.person else None, leave_id, flask.g.venue["id"]),
    )
    if cur.rowcount == 0:
        db.commit()
        flask.flash("That request has already been dealt with, so nothing was changed.")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))
    # What the booking is worth is settled here, at approval, and not touched
    # again (app/leave.py::freeze_counts).
    freeze_counts(db, leave_id)
    db.commit()
    hrpulse_link.notify_changed(db, flask.g.venue["id"])
    row = db.execute(
        "SELECT * FROM leave_request WHERE id = ? AND venue_id = ?", (leave_id, flask.g.venue["id"])
    ).fetchone()
    if row is not None:
        notify_decision(db, flask.g.venue, row, "approved")
    _flash_shifts_during_leave(db, leave_id)
    return flask.redirect(flask.url_for("rota_grid.leave_queue"))


@rota_bp.route("/leave/<int:leave_id>/decline", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def decline_leave(leave_id):
    """Also doubles as "take someone off approved leave" (spec extension,
    2026-08-19) — nothing here restricts this to a still-pending request,
    so flipping an already-approved one back to 'declined' works exactly
    the same way and immediately frees them up to be rostered again (the
    grid's palm-tree check only ever looks for status='approved'). Redirects
    back to wherever the request came from — the cell panel when cancelling
    approved leave in place, the leave queue when actually declining a
    pending one — rather than always jumping to the queue."""
    db = get_db()
    existing = db.execute(
        "SELECT status FROM leave_request WHERE id = ? AND venue_id = ?", (leave_id, flask.g.venue["id"])
    ).fetchone()
    back = flask.request.referrer or flask.url_for("rota_grid.leave_queue")
    # A double-click on Remove, or a second tab still showing the old page,
    # posts again for a record that is already declined (or gone). Treating
    # that as a fresh decline would text the person "has not been approved"
    # about leave they were never refused, so only pending and approved
    # records are acted on; anything else is a quiet no-op.
    if existing is None or existing["status"] not in ("pending", "approved"):
        flask.flash("That leave has already been removed or declined, so nothing was changed.")
        return flask.redirect(back)
    db.execute(
        "UPDATE leave_request SET status = 'declined', decided_at = datetime('now'), decided_by_person_id = ? WHERE id = ? AND venue_id = ?",
        (flask.g.person["id"] if flask.g.person else None, leave_id, flask.g.venue["id"]),
    )
    db.commit()
    hrpulse_link.notify_changed(db, flask.g.venue["id"])
    was_approved = existing["status"] == "approved"
    row = db.execute(
        "SELECT * FROM leave_request WHERE id = ? AND venue_id = ?", (leave_id, flask.g.venue["id"])
    ).fetchone()
    if row is not None:
        # Cancelling leave someone had already been granted is a different
        # message from turning a request down, and the more important of the
        # two: they are back on the rota and may not expect to be.
        notify_decision(db, flask.g.venue, row, "cancelled" if was_approved else "declined")
    if was_approved:
        flask.flash("Leave cancelled.")
    else:
        flask.flash("Leave request declined.")
    return flask.redirect(back)


# ---------- Past leave: entering a history, and seeing what is there ----------

# How many blank rows the form offers at once. Eight covers a year of a pub
# worker's holiday in one submission; more would just be a longer page.
BACKFILL_ROWS = 8


def _leave_staff(db, venue_id):
    """Everyone with a staff record here, including people who have LEFT.

    Not _billable_staff: somebody who left in June still took leave in
    February, and a screen for entering a history that silently omitted them
    would be no use for the year it is meant to cover.
    """
    return db.execute(
        """SELECT venue_membership.id AS membership_id, person.id AS person_id, person.name,
                  venue_membership.status
           FROM venue_membership
           JOIN person ON person.id = venue_membership.person_id
           JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.venue_id = ?
           ORDER BY person.name""",
        (venue_id,),
    ).fetchall()


@rota_bp.route("/leave/history")
@require_permission("app_admin", "rota_admin")
def leave_history():
    """One person's whole leave history, and a way to type in the part of it
    that happened before RotaPulse was being used.

    Two things the leave queue cannot do, both of which matter the moment a
    pub starts mid-year:

      * It only lists CURRENT AND UPCOMING approved leave, so a past booking
        is invisible there -- including one just entered by mistake, which
        therefore could not be taken back.
      * It takes one booking per submission. A year of somebody's holiday is
        half a dozen separate periods, per person.
    """
    db = get_db()
    venue_id = flask.g.venue["id"]
    staff = _leave_staff(db, venue_id)
    person_id = flask.request.args.get("person_id", type=int)

    chosen = next((m for m in staff if m["person_id"] == person_id), None)
    history, holiday = [], None
    if chosen is not None:
        history = db.execute(
            """SELECT * FROM leave_request
               WHERE person_id = ? AND venue_id = ? AND status = 'approved'
               ORDER BY start_date DESC""",
            (chosen["person_id"], venue_id),
        ).fetchall()
        detail = db.execute(
            "SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?",
            (chosen["membership_id"],),
        ).fetchone()
        settings_row = db.execute(
            "SELECT * FROM venue_settings WHERE venue_id = ?", (venue_id,)
        ).fetchone()
        holiday = position(db, chosen["person_id"], chosen["membership_id"], detail, settings_row)

    return flask.render_template(
        "rota/leave_history.html", staff=staff, chosen=chosen, history=history,
        holiday=holiday, rows=range(BACKFILL_ROWS),
        leave_types=[(key, label) for key, label, _r, _a in LEAVE_TYPES],
        leave_type_labels=LEAVE_TYPE_LABELS, today=uk_today().isoformat(),
    )


@rota_bp.route("/leave/history", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_leave_history():
    """Several periods for one person in one go.

    Silent on purpose: nothing is emailed or texted. This is a record of
    holiday somebody took months ago, and notifying them about it would be
    absurd -- the same reason create_leave doesn't notify either.

    Reports what each period COUNTED AS rather than just how many were added,
    because that figure is frozen here and never recalculated
    (app/leave.py::freeze_counts). Seeing "5 days" against a week is the only
    chance to notice that somebody's working pattern is wrong BEFORE the
    number sets.
    """
    db = get_db()
    venue_id = flask.g.venue["id"]
    form = flask.request.form
    person_id = form.get("person_id", type=int)

    member = next((m for m in _leave_staff(db, venue_id) if m["person_id"] == person_id), None)
    if member is None:
        flask.flash("Choose a staff member.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_history"))

    added, skipped, bad = [], [], []
    for index in range(BACKFILL_ROWS):
        start_date = (form.get(f"start_date_{index}") or "").strip()
        end_date = (form.get(f"end_date_{index}") or "").strip()
        if not start_date and not end_date:
            continue
        if not start_date or not end_date or end_date < start_date:
            bad.append(f"row {index + 1}")
            continue

        leave_type = (form.get(f"leave_type_{index}") or "paid").strip()
        if leave_type not in LEAVE_TYPE_KEYS:
            bad.append(f"row {index + 1}")
            continue
        start_portion = form.get(f"start_portion_{index}") if form.get(f"start_portion_{index}") in PORTIONS else "full"
        end_portion = form.get(f"end_portion_{index}") if form.get(f"end_portion_{index}") in PORTIONS else "full"

        # Entering the same week twice is the obvious mistake when working
        # down a list, and a duplicate would silently double somebody's
        # holiday. Skipped and named rather than added.
        clash = db.execute(
            """SELECT 1 FROM leave_request
               WHERE person_id = ? AND venue_id = ? AND status IN ('pending', 'approved')
               AND end_date >= ? AND start_date <= ?""",
            (person_id, venue_id, start_date, end_date),
        ).fetchone()
        if clash:
            skipped.append(f"{format_uk_date(start_date)} to {format_uk_date(end_date)}")
            continue

        cur = db.execute(
            """INSERT INTO leave_request
               (person_id, venue_id, start_date, end_date, leave_type, start_portion, end_portion,
                note, status, decided_at, decided_by_person_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', datetime('now'), ?)""",
            (person_id, venue_id, start_date, end_date, leave_type, start_portion, end_portion,
             (form.get(f"note_{index}") or "").strip() or None,
             flask.g.person["id"] if flask.g.person else None),
        )
        freeze_counts(db, cur.lastrowid)
        counted = db.execute("SELECT days_counted FROM leave_request WHERE id = ?",
                             (cur.lastrowid,)).fetchone()["days_counted"]
        added.append("{} to {} ({})".format(
            format_uk_date(start_date), format_uk_date(end_date),
            "working days not set" if counted is None else f"{counted:g} day{'' if counted == 1 else 's'}",
        ))
    db.commit()
    if added:
        hrpulse_link.notify_changed(db, venue_id)

    if added:
        flask.flash(f"Recorded for {member['name']}: " + "; ".join(added) + ".")
    if skipped:
        flask.flash("Already had leave over these dates, so they were left alone: "
                    + "; ".join(skipped) + ".", "error")
    if bad:
        flask.flash(f"Ignored {', '.join(bad)} — needs a start and an end, with the end on or after "
                    "the start.", "error")
    if not added and not skipped and not bad:
        flask.flash("Nothing to record — fill in at least one row.", "error")
    return flask.redirect(flask.url_for("rota_grid.leave_history", person_id=person_id))


# ---------- Blocked dates (step 3 of docs/leave-design.md) ----------


@rota_bp.route("/leave/blocked/create", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_leave_block():
    """Dates the landlord needs full cover on. Deliberately no annual repeat:
    the owner did not want one, and a recurring event is re-entered."""
    db = get_db()
    venue_id = flask.g.venue["id"]
    form = flask.request.form
    start_date = (form.get("start_date") or "").strip()
    end_date = (form.get("end_date") or "").strip()
    note = (form.get("note") or "").strip()[:BLOCK_NOTE_MAX] or None

    if not start_date or not end_date or end_date < start_date:
        flask.flash("Choose a start date and an end date, with the end on or after the start.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))

    # Only roles that belong to THIS venue: role ids arrive from a form, and
    # a tampered-with one must not attach another pub's role to our block.
    # Archived roles are deliberately still valid here — the form doesn't
    # offer them, but silently dropping one would leave the block with no
    # roles, and a block with no roles applies to EVERYONE (app/leave.py).
    valid_roles = {
        row["id"] for row in
        db.execute("SELECT id FROM venue_role WHERE venue_id = ?", (venue_id,)).fetchall()
    }
    chosen = [rid for rid in form.getlist("role_ids", type=int) if rid in valid_roles]

    cur = db.execute(
        """INSERT INTO leave_block (venue_id, start_date, end_date, note, created_by_person_id)
           VALUES (?, ?, ?, ?, ?)""",
        (venue_id, start_date, end_date, note, flask.g.person["id"] if flask.g.person else None),
    )
    for role_id in chosen:
        db.execute("INSERT INTO leave_block_role (leave_block_id, venue_role_id) VALUES (?, ?)",
                   (cur.lastrowid, role_id))
    db.commit()
    if chosen:
        # Somebody with no role set does not hold any of the ticked roles, so
        # they are NOT caught -- said plainly here rather than discovered later.
        flask.flash("Dates blocked for the job roles you ticked. Staff with no job role set can still "
                    "request these dates.")
    else:
        flask.flash("Dates blocked for everyone at this venue.")
    return flask.redirect(flask.url_for("rota_grid.leave_queue"))


@rota_bp.route("/leave/blocked/<int:block_id>/delete", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def delete_leave_block(block_id):
    db = get_db()
    owned = db.execute("SELECT 1 FROM leave_block WHERE id = ? AND venue_id = ?",
                       (block_id, flask.g.venue["id"])).fetchone()
    if owned:
        db.execute("DELETE FROM leave_block_role WHERE leave_block_id = ?", (block_id,))
        db.execute("DELETE FROM leave_block WHERE id = ?", (block_id,))
        db.commit()
        flask.flash("Dates unblocked.")
    return flask.redirect(flask.url_for("rota_grid.leave_queue"))


# ---------- Leave for everyone at once (step 3 of docs/leave-design.md) ----------


@rota_bp.route("/leave/bulk", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_bulk_leave():
    """Put every member of staff on leave between two dates.

    This exists because of how a real pub runs: The Cock shuts the first week
    in January and puts everyone on holiday, which otherwise means adding the
    same dates person by person.

    Skips anybody who already has leave of any status touching those dates --
    re-running it must not double-book somebody, and quietly overwriting an
    existing booking would be worse than skipping it. Says who was skipped.
    """
    db = get_db()
    venue_id = flask.g.venue["id"]
    form = flask.request.form
    start_date = (form.get("start_date") or "").strip()
    end_date = (form.get("end_date") or "").strip()
    leave_type = (form.get("leave_type") or "paid").strip()
    start_portion = form.get("start_portion") if form.get("start_portion") in PORTIONS else "full"
    end_portion = form.get("end_portion") if form.get("end_portion") in PORTIONS else "full"
    note = (form.get("note") or "").strip() or None

    if not start_date or not end_date or end_date < start_date:
        flask.flash("Choose a start date and an end date, with the end on or after the start.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))
    if leave_type not in LEAVE_TYPE_KEYS:
        flask.flash("Choose a type of leave.", "error")
        return flask.redirect(flask.url_for("rota_grid.leave_queue"))

    added, skipped, still_rostered = 0, [], 0
    today_iso = uk_today().isoformat()
    for member in _billable_staff(db, venue_id):
        # Casual staff with leave switched off are not part of "everyone":
        # a shutdown must not hand paid leave to somebody who has none.
        detail = db.execute("SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?",
                            (member["membership_id"],)).fetchone()
        if not leave_applies(detail):
            continue
        clash = db.execute(
            """SELECT 1 FROM leave_request
               WHERE person_id = ? AND venue_id = ? AND status IN ('pending', 'approved')
               AND end_date >= ? AND start_date <= ?""",
            (member["person_id"], venue_id, start_date, end_date),
        ).fetchone()
        if clash:
            skipped.append(member["name"])
            continue
        cur = db.execute(
            """INSERT INTO leave_request
               (person_id, venue_id, start_date, end_date, leave_type, start_portion, end_portion,
                note, status, decided_at, decided_by_person_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', datetime('now'), ?)""",
            (member["person_id"], venue_id, start_date, end_date, leave_type, start_portion,
             end_portion, note, flask.g.person["id"] if flask.g.person else None),
        )
        freeze_counts(db, cur.lastrowid)
        added += 1
        new_row = db.execute("SELECT * FROM leave_request WHERE id = ?", (cur.lastrowid,)).fetchone()
        still_rostered += len(shifts_during_leave(db, new_row, today_iso))
    db.commit()
    if added:
        hrpulse_link.notify_changed(db, venue_id)

    if not added and not skipped:
        flask.flash("No staff to add leave for.", "error")
    else:
        message = f"Leave added for {added} staff member{'' if added == 1 else 's'}."
        if skipped:
            message += (f" Skipped {len(skipped)} who already had leave booked over those dates: "
                        f"{', '.join(skipped)}.")
        flask.flash(message)
        if still_rostered:
            flask.flash(
                f"{still_rostered} shift{' is' if still_rostered == 1 else 's are'} still on the rota "
                "in those dates. They are listed below against each person's leave.", "error")
    return flask.redirect(flask.url_for("rota_grid.leave_queue"))


# ---------- Event tags (spec §10) ----------


@rota_bp.route("/event-tag/create", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def create_event_tag():
    db = get_db()
    form = flask.request.form
    label = form.get("label", "").strip()
    if label:
        db.execute(
            """INSERT INTO event_tag (venue_id, tag_date, label) VALUES (?, ?, ?)
               ON CONFLICT(venue_id, tag_date, label) DO NOTHING""",
            (flask.g.venue["id"], form["tag_date"], label),
        )
        db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=form.get("tag_date")))


@rota_bp.route("/event-tag/<int:tag_id>/delete", methods=["POST"])
@require_permission("app_admin", "rota_admin")
def delete_event_tag(tag_id):
    db = get_db()
    row = db.execute("SELECT tag_date FROM event_tag WHERE id = ? AND venue_id = ?", (tag_id, flask.g.venue["id"])).fetchone()
    db.execute("DELETE FROM event_tag WHERE id = ? AND venue_id = ?", (tag_id, flask.g.venue["id"]))
    db.commit()
    return flask.redirect(flask.url_for("rota_grid.week", week=row["tag_date"] if row else None))
