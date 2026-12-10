"""
Server-to-server endpoint for TaskPulse's cross-app integration (spec §10's
strongest differentiator): "a person clocked in via RotaPulse is
automatically recognised by TaskPulse's staff-selection step."

TaskPulse already knows *which* person via the shared session cookie
(session['rotapulse_person_id'], readable there because it shares the same
SECRET_KEY/SESSION_COOKIE_DOMAIN — no token exchange needed for that part).
What it can't know on its own is whether that person is *currently clocked
in right now* — that's what this endpoint answers, authenticated the same
bearer-secret way as the sibling apps' existing /internal/* calls.
"""

import hmac
import json
from datetime import date, datetime, timezone

from flask import Blueprint, jsonify, request

from app import config, notifications
from app.billing import (cancel_subscriptions_for_pub, count_billable_staff, current_venue_plan,
                         effective_max_staff, enforce_band, has_staff_detail, set_comp, staff_cap_message,
                         staff_cap_reached)
from app.db import get_db, get_app_id, delete_venue_by_pub_id
from app.extensions import limiter
from app.leave import (allowance_for, carried_over_days, count_days, holiday_year_bounds, leave_applies,
                       usual_daily_hours)
from app.notification_settings import check_missed_clock_ins, check_missed_clock_outs, remind_staff_to_clock_in
from app.uk_time import uk_now
from app.venues import create_venue

internal_bp = Blueprint("internal", __name__, url_prefix="/internal")


def _authorized():
    # Fail closed when the secret is unset, and compare in constant time so a
    # caller can't recover the secret byte-by-byte via response timing.
    secret = config.INTERNAL_API_SECRET
    if not secret:
        return False
    provided = request.headers.get("Authorization", "")
    return hmac.compare_digest(provided, f"Bearer {secret}")


@internal_bp.route("/clock-status", methods=["POST"])
@limiter.limit("60 per minute")
def clock_status():
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    person_id = data.get("person_id")
    if pub_id is None or person_id is None:
        return jsonify({"error": "pub_id and person_id are required"}), 400

    db = get_db()
    venue = db.execute("SELECT id FROM venue WHERE pub_id = ?", (pub_id,)).fetchone()
    if venue is None:
        return jsonify({"clocked_in": False})

    row = db.execute(
        """SELECT person.name, person.avatar_url FROM attendance
           JOIN shift ON shift.id = attendance.shift_id
           JOIN person ON person.id = shift.person_id
           WHERE shift.venue_id = ? AND shift.person_id = ? AND attendance.clock_out_at IS NULL""",
        (venue["id"], person_id),
    ).fetchone()
    if row is None:
        return jsonify({"clocked_in": False})

    return jsonify({"clocked_in": True, "person_id": person_id, "name": row["name"], "avatar_url": row["avatar_url"]})


@internal_bp.route("/run-shift-notifications", methods=["POST"])
@limiter.limit("60 per minute")
def run_shift_notifications():
    """Called by the Render Cron Job (scripts/check_shift_notifications.py has
    no persistent disk of its own to read the DB from, so it hits this
    endpoint over HTTP instead — the web service's connection is the one
    with the real, disk-backed database)."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401

    db = get_db()
    now = uk_now()
    missed_in = check_missed_clock_ins(db, now)
    missed_out = check_missed_clock_outs(db, now)
    staff_reminders = remind_staff_to_clock_in(db, now)
    return jsonify({
        "missed_clock_in": missed_in, "missed_clock_out": missed_out,
        "staff_clock_in_reminders": staff_reminders,
    })


def _link_or_create_person(db, hub_person_id, name, email, venue_id):
    """Resolves the Hub-pushed person to a local row — by hub_person_id if
    already linked, else by email against a person RotaPulse's OWN invite
    flow (app/admin_config.py::create_staff) already created locally with
    no hub_person_id at all. Without the email fallback, inviting the same
    real human through both paths would create two disconnected person
    records instead of recognising them as one — confirmed possible
    2026-08-14 since both invite paths are live simultaneously with no
    reconciliation. Only matches a still-unlinked person (hub_person_id IS
    NULL), so this can never steal/overwrite a different person's existing
    Hub link."""
    person = db.execute("SELECT id, pub_id FROM person WHERE hub_person_id = ?", (hub_person_id,)).fetchone()
    if person is not None and person["pub_id"] is not None:
        # The Hub id is sitting on the venue OWNER's row — stamped there by the
        # email match before it learned to skip owners (25 September 2026).
        # Ignoring the push, as that fix did, protected the owner but left the
        # Hub person welded to them: signed in as the owner, and every role
        # change or Re-sync from the Hub skipped while reporting success
        # (The Cock, 4 October 2026). Take the stamp off and carry on, so this
        # person gets a staff row of their own at the level the Hub holds. The
        # owner's row and access are otherwise untouched.
        db.execute("UPDATE person SET hub_person_id = NULL WHERE id = ?", (person["id"],))
        person = None
    if person is not None:
        return person["id"]

    if email:
        # `pub_id IS NULL` keeps this away from the VENUE OWNER's own person
        # row, which carries their pub_id and their account email. Without it,
        # a Hub person invited under the same address as the landlord adopted
        # the owner's record — and the grant write below then replaced the
        # owner's app_admin with a single staff-tier row (25 September 2026).
        #
        # And only someone already at THIS venue. person is one table for
        # every venue, and matching on the address alone let a push for pub A
        # adopt pub B's staff member: pub A's admins then saw their mobile and
        # date of birth, and that Hub login resolved at pub B too (found
        # 2026-10-07). It also kept rows orphaned by a deleted venue adoptable.
        person = db.execute(
            """SELECT id FROM person
               WHERE hub_person_id IS NULL AND pub_id IS NULL AND email = ?
                 AND id IN (SELECT person_id FROM venue_membership WHERE venue_id = ?)""",
            (email, venue_id),
        ).fetchone()
        if person is not None:
            db.execute("UPDATE person SET hub_person_id = ? WHERE id = ?", (hub_person_id, person["id"]))
            return person["id"]

    cur = db.execute(
        "INSERT INTO person (name, email, hub_person_id) VALUES (?, ?, ?)", (name, email, hub_person_id)
    )
    return cur.lastrowid


@internal_bp.route("/access", methods=["POST"])
@limiter.limit("60 per minute")
def access():
    """Phase 2: the Hub pushes a staff person's RotaPulse grant here whenever
    it changes. Materialises a person (keyed by person.hub_person_id) + an
    active venue_membership + one app_access at the mapped level. Hub
    'manager' -> rota_admin, 'staff' -> staff. status 'inactive' -> app_access
    'revoked' (locked out, history kept). This runs alongside RotaPulse's own
    invite/login system (app/rota_login.py, app/admin_config.py) — despite
    once being described as "dormant" here, it's still fully live and is
    genuinely how staff get invited today; the two were never reconciled.
    See _link_or_create_person for how that's kept from producing duplicate
    person records for the same human."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    hub_person_id = data.get("person_id")
    if pub_id is None or hub_person_id is None:
        return jsonify({"error": "pub_id and person_id are required"}), 400

    db = get_db()
    venue = db.execute("SELECT id FROM venue WHERE pub_id = ?", (pub_id,)).fetchone()
    if venue is None:
        return jsonify({"ok": True})   # no venue yet -> nothing to attach to
    venue_id = venue["id"]
    name = data.get("name") or ""
    # Lowercased to match app/admin_config.py::create_staff's own convention
    # (email = form.get("email", "").strip().lower() or None) — otherwise a
    # case difference between the two invite paths would defeat the
    # email-reconciliation match in _link_or_create_person below.
    email = (data.get("email") or "").strip().lower()
    perm = "rota_admin" if data.get("level") == "manager" else "staff"
    aa_status = "active" if data.get("status") == "active" else "revoked"

    # pub_id stays NULL on this person row (that's owner-only).
    person_id = _link_or_create_person(db, hub_person_id, name, email, venue_id)

    # The venue owner is not staff, and their access is not a grant: it comes
    # from owning the PubPulse account, and venues.setup() writes app_admin +
    # rota_admin once. Nothing pushed from the Hub may rewrite it.
    # _link_or_create_person never returns an owner's row any more (it detaches
    # a Hub id it finds on one and makes the person a row of their own), so
    # this is the backstop: renaming the landlord and demoting them to whatever
    # the Hub calls somebody else must stay impossible whatever happens above.
    owner_row = db.execute("SELECT pub_id FROM person WHERE id = ?", (person_id,)).fetchone()
    if owner_row is not None and owner_row["pub_id"] is not None:
        return jsonify({"ok": True, "skipped": "venue owner"})

    membership = db.execute(
        "SELECT id FROM venue_membership WHERE person_id = ? AND venue_id = ?",
        (person_id, venue_id)).fetchone()

    # Above 50 billable staff is price on application. Only someone with a pay
    # record counts, so a brand-new Hub person (no membership yet, so no
    # rota_staff_detail) never trips this; re-activating a former member who
    # has one does. Refused with nothing written — rolling back also drops any
    # hub_person_id link _link_or_create_person staged — and a non-2xx makes
    # the Hub say the app didn't confirm, with Re-sync to retry later.
    if (aa_status == "active" and membership is not None
            and has_staff_detail(db, membership["id"])
            and staff_cap_reached(venue_id, membership["id"])):
        db.rollback()
        return jsonify({"error": "staff_cap", "message": staff_cap_message()}), 409

    db.execute("UPDATE person SET name = ?, email = ? WHERE id = ?", (name, email, person_id))
    if membership is None:
        cur = db.execute(
            "INSERT INTO venue_membership (person_id, venue_id, status) VALUES (?, ?, 'active')",
            (person_id, venue_id))
        membership_id = cur.lastrowid
    else:
        membership_id = membership["id"]
        db.execute("UPDATE venue_membership SET status = 'active' WHERE id = ?", (membership_id,))

    app_id = get_app_id(db, "rotapulse")
    # One current RotaPulse grant per membership: clear any prior level, set new.
    # Never app_admin — that tier is the owner's, provisioned from the SSO
    # account, and this endpoint has no business creating or destroying it.
    db.execute(
        "DELETE FROM app_access WHERE venue_membership_id = ? AND app_id = ? "
        "AND permission_level != 'app_admin'",
        (membership_id, app_id))
    db.execute(
        "INSERT INTO app_access (venue_membership_id, app_id, permission_level, status, accepted_at) "
        "VALUES (?, ?, ?, ?, datetime('now'))",
        (membership_id, app_id, perm, aa_status))
    db.commit()
    # Adding an active grant via the Hub can push the venue into a higher
    # billing band, but the Hub path never went through the local
    # invite/approve flow that calls enforce_band — so re-evaluate here too,
    # otherwise staff added via the Hub would underpay. Safe no-op when the
    # venue has no live Stripe subscription (still on trial / Stripe not
    # configured), and moves the band in whichever direction now fits,
    # prorated (mirrors the local flow).
    enforce_band(venue_id)
    return jsonify({"ok": True})


@internal_bp.route("/venues/delete", methods=["POST"])
@limiter.limit("60 per minute")
def venues_delete():
    """PricePulse calls this when a family account is deleted, so RotaPulse's
    own venue data for that pub_id is cleaned up automatically instead of
    needing scripts/delete_test_venues.py run by hand via Render Shell."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    if pub_id is None:
        return jsonify({"error": "pub_id is required"}), 400

    db = get_db()
    # Cancel any live Stripe subscription BEFORE the rows go. The delete takes
    # rota_subscription with it, so afterwards there is no stored subscription
    # id left to cancel from and the customer just goes on being charged.
    # Best-effort: a Stripe failure must never block the delete.
    cancelled = cancel_subscriptions_for_pub(db, pub_id)
    deleted = delete_venue_by_pub_id(db, pub_id)
    return jsonify({"ok": True, "deleted": deleted, "cancelled": cancelled})


@internal_bp.route("/venues/comp", methods=["POST"])
@limiter.limit("60 per minute")
def venues_comp():
    """PricePulse's "Give free access to all apps" button. Granting creates
    the pub's venue (and its owner, from the PricePulse account) first if it
    has none, so the owner never has to visit the setup page; then every
    venue the pub has is comped. Revoking never creates anything."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    if pub_id is None:
        return jsonify({"error": "pub_id is required"}), 400
    grant = data.get("grant") is True

    db = get_db()
    venue_ids = [r["id"] for r in db.execute(
        "SELECT id FROM venue WHERE pub_id = ? ORDER BY id", (pub_id,)
    ).fetchall()]
    created = False
    if grant and not venue_ids:
        owner_email = (data.get("owner_email") or "").strip() or None
        venue_name = (data.get("venue_name") or "").strip() or "My venue"
        owner_name = (data.get("owner_name") or "").strip() or owner_email or "Owner"
        venue_ids = [create_venue(db, pub_id, venue_name, owner_name, owner_email)[0]]
        created = True
    for venue_id in venue_ids:
        set_comp(db, venue_id, grant)
    return jsonify({"ok": True, "venues": venue_ids, "created": created})


@internal_bp.route("/staff-suite", methods=["POST"])
@limiter.limit("60 per minute")
def staff_suite():
    """The Hub saying whether this pub has the Staff Suite (RotaPulse AND
    HR-Pulse): put the 25% coupon on every venue subscription it has, or take
    it off. See app/staff_suite.py."""
    from app import staff_suite as suite

    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    if pub_id is None or not isinstance(data.get("on"), bool):
        return jsonify({"error": "pub_id and on are required"}), 400
    if not config.STRIPE_BUNDLE_COUPON_ID:
        return jsonify({"error": "STRIPE_BUNDLE_COUPON_ID is not set"}), 503
    rows = get_db().execute(
        "SELECT s.stripe_subscription_id FROM rota_subscription s JOIN venue v ON v.id = s.venue_id "
        "WHERE v.pub_id = ? AND s.stripe_subscription_id IS NOT NULL", (pub_id,)).fetchall()
    results = [suite.set_discount(r["stripe_subscription_id"], config.STRIPE_BUNDLE_COUPON_ID, data["on"])
               for r in rows]
    if any(r is None for r in results):
        return jsonify({"ok": False, "changed": sum(1 for r in results if r)}), 502
    return jsonify({"ok": True, "changed": sum(1 for r in results if r)})


@internal_bp.route("/mail-status", methods=["GET"])
@limiter.limit("30 per minute")
def mail_status():
    """For the Hub's health board: can RotaPulse still log in to the Brevo
    mail relay? Logs in and quits, sending nothing (pricepulse D60)."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify(notifications.check_login())


@internal_bp.route("/notify-status", methods=["GET"])
@limiter.limit("30 per minute")
def notify_status():
    """For the Hub's health board: can RotaPulse text, and are its texts and
    emails actually getting out? send_sms/send_email swallow their failures
    so a page never 500s over one, which is also what makes a dead Twilio
    token invisible (pricepulse D60). ?probe=0 skips the Twilio account
    lookup and returns only the recorded history."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({
        "twilio": notifications.check_twilio() if request.args.get("probe") != "0" else None,
        "recent": notifications.recent_attempts(),
    })


# --------------------------------------------------------------------------- #
# HR-Pulse link, Phase 1 (hrpulse docs/rotapulse-link-brief.md section 11 —
# the contract is fixed and shared with HR-Pulse: don't change paths, field
# names or meanings here without changing HR-Pulse in step). HR-Pulse drives;
# these four only answer it. The outbound poke and Unlink live in
# app/hrpulse_link.py.
# --------------------------------------------------------------------------- #

LINK_STATUSES = ("both", "rota_only")
LEAVE_IN_TYPES = ("paid", "unpaid")
PERSON_UPDATE_FIELDS = ("name", "email", "mobile", "date_of_birth")
DETAIL_UPDATE_FIELDS = ("start_date", "home_address")
COPIED_LEAVE_NOTE = "Copied from HR-Pulse when linking"


class _BadPlan(Exception):
    """A plan that can't be applied as sent: 400, nothing written."""

    def __init__(self, message, **extra):
        super().__init__(message)
        self.body = {"error": message, **extra}


def _iso_date(value, field, required=True):
    if value in (None, ""):
        if required:
            raise _BadPlan(f"{field} is required")
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise _BadPlan(f"{field} must be YYYY-MM-DD")


def _mmdd(value):
    try:
        month, day = (int(part) for part in str(value).split("-"))
        date(2024, month, day)   # a leap year, so 02-29 is allowed
    except (ValueError, TypeError):
        raise _BadPlan("holiday_year_start must be MM-DD")
    return f"{month:02d}-{day:02d}"


def _number(value, field):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _BadPlan(f"{field} must be a number")
    if number < 0:
        raise _BadPlan(f"{field} can't be negative")
    return number


def _int_or_none(value, field):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _BadPlan(f"{field} must be an integer")
    return value


def _list_of_dicts(data, key):
    value = data.get(key) or []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise _BadPlan(f"{key} must be a list of objects")
    return value


def _clean_email(value):
    return (value or "").strip().lower() or None


def _clean_text(value):
    return (str(value).strip() or None) if value is not None else None


def _link_venue(db, pub_id, venue_id):
    return db.execute("SELECT * FROM venue WHERE id = ? AND pub_id = ?", (venue_id, pub_id)).fetchone()


def _ensure_settings_row(db, venue_id):
    db.execute("INSERT OR IGNORE INTO venue_settings (venue_id) VALUES (?)", (venue_id,))


@internal_bp.route("/link/status", methods=["GET"])
@limiter.limit("60 per minute")
def link_status():
    """Which venues this pub has here, and whether each one has access under
    RotaPulse billing (paid, card trial or comped) — the same check that
    locks a venue's screens (billing.current_venue_plan)."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    pub_id = request.args.get("pub_id", type=int)
    if pub_id is None:
        return jsonify({"error": "pub_id is required"}), 400
    rows = get_db().execute("SELECT id, name FROM venue WHERE pub_id = ? ORDER BY id", (pub_id,)).fetchall()
    return jsonify({"venues": [
        {"venue_id": row["id"], "name": row["name"], "active": current_venue_plan(row["id"]) == "active"}
        for row in rows
    ]})


@internal_bp.route("/link/snapshot", methods=["GET"])
@limiter.limit("60 per minute")
def link_snapshot():
    """Everything HR-Pulse needs to match people and bring holiday together.
    Allowance and carry-over come from the same functions the Leave screens
    use (app/leave.py), for the holiday year today falls in. Erased people are
    left out, with their leave."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    pub_id = request.args.get("pub_id", type=int)
    venue_id = request.args.get("venue_id", type=int)
    if pub_id is None or venue_id is None:
        return jsonify({"error": "pub_id and venue_id are required"}), 400
    db = get_db()
    venue = _link_venue(db, pub_id, venue_id)
    if venue is None:
        return jsonify({"error": "not_found"}), 404

    settings = db.execute("SELECT * FROM venue_settings WHERE venue_id = ?", (venue_id,)).fetchone()
    year_start, year_end = holiday_year_bounds(settings["holiday_year_start_date"] if settings else None)

    rows = db.execute(
        """SELECT venue_membership.id AS membership_id, venue_membership.status,
                  venue_membership.hr_link_status, venue_membership.hrpulse_person_id,
                  person.id AS person_id, person.name, person.email, person.mobile,
                  person.date_of_birth, person.pub_id AS owner_pub_id,
                  rota_staff_detail.venue_membership_id AS detail_id
           FROM venue_membership
           JOIN person ON person.id = venue_membership.person_id
           LEFT JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.venue_id = ? AND person.erased_at IS NULL
           ORDER BY person.name""",
        (venue_id,),
    ).fetchall()
    members, availability_by_membership = [], {}
    for row in rows:
        detail = None
        if row["detail_id"] is not None:
            detail = db.execute("SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?",
                                (row["membership_id"],)).fetchone()
        availability_by_membership[row["membership_id"]] = detail["availability"] if detail else None
        off = not leave_applies(detail)
        allowance = None if off else allowance_for(detail, settings, year_start, year_end)["days"]
        members.append({
            "membership_id": row["membership_id"],
            "person_id": row["person_id"],
            "name": row["name"],
            "email": row["email"],
            "mobile": row["mobile"],
            "date_of_birth": row["date_of_birth"],
            "start_date": detail["start_date"] if detail else None,
            "home_address": detail["home_address"] if detail else None,
            "hourly_pay_rate": float(detail["hourly_pay_rate"]) if detail and detail["hourly_pay_rate"] is not None else None,
            "status": "left" if row["status"] == "left" else "active",
            "is_owner": row["owner_pub_id"] is not None,
            "hr_link_status": row["hr_link_status"],
            "hrpulse_person_id": row["hrpulse_person_id"],
            "leave_off": off,
            "allowance_days": None if allowance is None else float(allowance),
            "allowance_is_override": bool(detail is not None and detail["allowance_days"] is not None),
            "carried_over_days": carried_over_days(db, row["membership_id"], year_start),
        })

    leave_rows = db.execute(
        """SELECT leave_request.*, venue_membership.id AS membership_id
           FROM leave_request
           JOIN venue_membership ON venue_membership.person_id = leave_request.person_id
               AND venue_membership.venue_id = leave_request.venue_id
           JOIN person ON person.id = leave_request.person_id
           WHERE leave_request.venue_id = ? AND leave_request.status = 'approved'
             AND person.erased_at IS NULL
           ORDER BY leave_request.start_date, leave_request.id""",
        (venue_id,),
    ).fetchall()
    leave = []
    for row in leave_rows:
        days = row["days_counted"]
        if days is None:
            # Approved before counts were frozen, or nobody's working days are
            # set: counted live, as leave.leave_days_in_window does, where an
            # uncountable booking is nought.
            days = count_days(availability_by_membership.get(row["membership_id"]),
                              row["start_date"], row["end_date"],
                              row["start_portion"] or "full", row["end_portion"] or "full") or 0.0
        leave.append({
            "leave_id": row["id"],
            "membership_id": row["membership_id"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "leave_type": row["leave_type"] or "paid",
            "days": float(days),
        })

    return jsonify({
        "venue_id": venue_id,
        "name": venue["name"],
        "active": current_venue_plan(venue_id) == "active",
        "holiday_year_start": f"{year_start.month:02d}-{year_start.day:02d}",
        "year_start": year_start.isoformat(),
        "leave_figures_provisional": bool(settings["leave_figures_provisional"]) if settings else False,
        "members": members,
        "leave": leave,
    })


def _log_change(db, plan_id, membership_id, field, old, new):
    old_s = None if old is None else str(old)
    new_s = None if new is None else str(new)
    if old_s == new_s:
        return False
    db.execute(
        """INSERT INTO hrpulse_link_change (plan_id, membership_id, field, old_value, new_value)
           VALUES (?, ?, ?, ?, ?)""",
        (plan_id, membership_id, field, old_s, new_s),
    )
    return True


def _validate_plan(db, data, venue_id):
    """Everything that can be refused is refused here, before a single write."""
    holiday_year_start = _mmdd(data.get("holiday_year_start"))
    company_id = _int_or_none(data.get("company_id"), "company_id")
    memberships = {
        row["id"]: row for row in db.execute(
            """SELECT venue_membership.*, person.pub_id AS owner_pub_id FROM venue_membership
               JOIN person ON person.id = venue_membership.person_id
               WHERE venue_membership.venue_id = ?""", (venue_id,)).fetchall()
    }

    members = []
    for item in _list_of_dicts(data, "members"):
        membership_id = item.get("membership_id")
        if membership_id not in memberships:
            raise _BadPlan("membership_not_in_venue", membership_id=membership_id)
        status = item.get("hr_link_status")
        if status not in LINK_STATUSES:
            raise _BadPlan("hr_link_status must be 'both' or 'rota_only'", membership_id=membership_id)
        updates = item.get("updates") or {}
        if not isinstance(updates, dict):
            raise _BadPlan("updates must be an object", membership_id=membership_id)
        clean = {}
        for key, value in updates.items():
            if key == "name":
                if not _clean_text(value):
                    raise _BadPlan("name can't be blank", membership_id=membership_id)
                clean[key] = _clean_text(value)
            elif key == "email":
                clean[key] = _clean_email(value)
            elif key in ("date_of_birth", "start_date"):
                clean[key] = _iso_date(value, key, required=False)
            elif key in ("mobile", "home_address"):
                clean[key] = _clean_text(value)
            else:
                raise _BadPlan(f"unknown update field {key}", membership_id=membership_id)
        entry = {
            "membership": memberships[membership_id],
            "hr_link_status": status,
            "hrpulse_person_id": _int_or_none(item.get("hrpulse_person_id"), "hrpulse_person_id"),
            "updates": clean,
        }
        if "allowance_days" in item:
            entry["allowance_days"] = (None if item["allowance_days"] is None
                                       else _number(item["allowance_days"], "allowance_days"))
        members.append(entry)

    creates = []
    for item in _list_of_dicts(data, "create"):
        hr_id = _int_or_none(item.get("hrpulse_person_id"), "hrpulse_person_id")
        if hr_id is None:
            raise _BadPlan("create needs hrpulse_person_id")
        name = _clean_text(item.get("name"))
        if not name:
            raise _BadPlan("create needs a name", hrpulse_person_id=hr_id)
        creates.append({
            "hrpulse_person_id": hr_id, "name": name,
            "email": _clean_email(item.get("email")),
            "mobile": _clean_text(item.get("mobile")),
            "date_of_birth": _iso_date(item.get("date_of_birth"), "date_of_birth", required=False),
            "start_date": _iso_date(item.get("start_date"), "start_date", required=False),
            "home_address": _clean_text(item.get("home_address")),
        })

    leave_in = []
    for item in _list_of_dicts(data, "leave_in"):
        ref = item.get("ref")
        if not isinstance(ref, str) or not ref:
            raise _BadPlan("leave_in needs a ref")
        membership_id = item.get("membership_id")
        hr_id = _int_or_none(item.get("hrpulse_person_id"), "hrpulse_person_id")
        if membership_id is not None and membership_id not in memberships:
            raise _BadPlan("membership_not_in_venue", membership_id=membership_id, ref=ref)
        if membership_id is None and hr_id is None:
            raise _BadPlan("leave_in needs membership_id or hrpulse_person_id", ref=ref)
        start = _iso_date(item.get("start_date"), "start_date")
        end = _iso_date(item.get("end_date"), "end_date")
        if end < start:
            raise _BadPlan("end_date is before start_date", ref=ref)
        if item.get("leave_type") not in LEAVE_IN_TYPES:
            raise _BadPlan("leave_type must be 'paid' or 'unpaid'", ref=ref)
        leave_in.append({
            "ref": ref, "membership_id": membership_id, "hrpulse_person_id": hr_id,
            "start_date": start, "end_date": end, "leave_type": item["leave_type"],
            "days": _number(item.get("days"), "days"),
        })

    return {
        "holiday_year_start": holiday_year_start, "company_id": company_id,
        "hr_link_url": _clean_text(data.get("hr_link_url")),
        "members": members, "creates": creates, "leave_in": leave_in,
    }


def _detail_writable(db, membership):
    """(has_row, would_become_billable_if_created). Start date, address and an
    allowance override live on rota_staff_detail, and creating that row makes
    an active member billable (billing.count_billable_staff)."""
    has_row = has_staff_detail(db, membership["id"])
    if has_row:
        return True, False
    active_access = db.execute(
        """SELECT 1 FROM app_access WHERE venue_membership_id = ? AND status = 'active'
           AND app_id = (SELECT id FROM app WHERE key = 'rotapulse')""",
        (membership["id"],)).fetchone()
    return False, bool(membership["status"] == "active" and active_access)


@internal_bp.route("/link/apply", methods=["POST"])
@limiter.limit("30 per minute")
def link_apply():
    """The HR-Pulse wizard's Confirm: RotaPulse's half of the plan, in ONE
    transaction, idempotent on plan_id (a repeat returns the stored response
    and writes nothing). Every value it overwrites goes to hrpulse_link_change.

    People it creates are left 'invited' with NO invite sent and no token
    issued: they show on the Staff page as "Not invited yet" with a Send
    invite button (resend_invite, which issues a fresh token), because
    HR-Pulse usually adds people weeks before they start."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    pub_id, venue_id, plan_id = data.get("pub_id"), data.get("venue_id"), data.get("plan_id")
    if pub_id is None or venue_id is None or not isinstance(plan_id, str) or not plan_id:
        return jsonify({"error": "pub_id, venue_id and plan_id are required"}), 400

    db = get_db()
    done = db.execute("SELECT response FROM hrpulse_link_apply WHERE plan_id = ?", (plan_id,)).fetchone()
    if done is not None:
        return jsonify(json.loads(done["response"]))

    venue = _link_venue(db, pub_id, venue_id)
    if venue is None:
        return jsonify({"error": "not_found"}), 404

    try:
        plan = _validate_plan(db, data, venue_id)
    except _BadPlan as bad:
        return jsonify(bad.body), 400

    # Who would become billable: everyone created (mirrors create_staff, which
    # refuses an invite at the cap though the invite isn't billable yet), plus
    # any active member whose staff record this plan has to create.
    detail_plan = {}
    newly_billable = len(plan["creates"])
    for entry in plan["members"]:
        membership = entry["membership"]
        needs_detail = ("allowance_days" in entry
                        or any(k in entry["updates"] for k in DETAIL_UPDATE_FIELDS))
        has_row, would_bill = _detail_writable(db, membership)
        # The owner's own record is never created here: it would make the
        # owner billable staff, which no plan screen says it will.
        create_row = needs_detail and not has_row and membership["owner_pub_id"] is None
        detail_plan[membership["id"]] = (has_row, create_row)
        if create_row and would_bill:
            newly_billable += 1
    if newly_billable and count_billable_staff(venue_id) + newly_billable > effective_max_staff():
        return jsonify({"error": "staff_cap", "message": staff_cap_message()}), 409

    try:
        response = _apply_plan(db, venue_id, plan_id, plan, detail_plan)
    except _BadPlan as bad:
        db.rollback()
        return jsonify(bad.body), 400
    except Exception:
        db.rollback()
        raise
    db.execute("INSERT INTO hrpulse_link_apply (plan_id, venue_id, response) VALUES (?, ?, ?)",
               (plan_id, venue_id, json.dumps(response)))
    db.commit()
    enforce_band(venue_id)
    return jsonify(response)


def _apply_plan(db, venue_id, plan_id, plan, detail_plan):
    app_id = get_app_id(db, "rotapulse")

    for entry in plan["members"]:
        membership = entry["membership"]
        mid = membership["id"]
        person = db.execute("SELECT * FROM person WHERE id = ?", (membership["person_id"],)).fetchone()
        for field in PERSON_UPDATE_FIELDS:
            if field in entry["updates"]:
                new = entry["updates"][field]
                if _log_change(db, plan_id, mid, field, person[field], new):
                    db.execute(f"UPDATE person SET {field} = ? WHERE id = ?", (new, person["id"]))

        detail_fields = {k: entry["updates"][k] for k in DETAIL_UPDATE_FIELDS if k in entry["updates"]}
        if "allowance_days" in entry:
            detail_fields["allowance_days"] = entry["allowance_days"]
        has_row, create_row = detail_plan[mid]
        if detail_fields and (has_row or create_row):
            if not has_row:
                db.execute("INSERT INTO rota_staff_detail (venue_membership_id) VALUES (?)", (mid,))
            detail = db.execute("SELECT * FROM rota_staff_detail WHERE venue_membership_id = ?",
                                (mid,)).fetchone()
            for field, new in detail_fields.items():
                if _log_change(db, plan_id, mid, field, detail[field], new):
                    db.execute(f"UPDATE rota_staff_detail SET {field} = ? WHERE venue_membership_id = ?",
                               (new, mid))
        elif detail_fields:
            # The owner with no staff record: kept on file, not applied.
            for field, new in detail_fields.items():
                _log_change(db, plan_id, mid, f"{field} (not applied: owner has no staff record)", None, new)

        new_hr_id = entry["hrpulse_person_id"] if entry["hrpulse_person_id"] is not None \
            else membership["hrpulse_person_id"]
        _log_change(db, plan_id, mid, "hr_link_status", membership["hr_link_status"], entry["hr_link_status"])
        _log_change(db, plan_id, mid, "hrpulse_person_id", membership["hrpulse_person_id"], new_hr_id)
        db.execute("UPDATE venue_membership SET hr_link_status = ?, hrpulse_person_id = ? WHERE id = ?",
                   (entry["hr_link_status"], new_hr_id, mid))

    created = []
    for item in plan["creates"]:
        existing = db.execute(
            "SELECT id, person_id FROM venue_membership WHERE venue_id = ? AND hrpulse_person_id = ?",
            (venue_id, item["hrpulse_person_id"])).fetchone()
        if existing is not None:
            # Already here from an earlier plan: never a second record.
            created.append({"hrpulse_person_id": item["hrpulse_person_id"],
                            "membership_id": existing["id"], "person_id": existing["person_id"]})
            continue
        person_id = db.execute(
            "INSERT INTO person (name, email, mobile, date_of_birth) VALUES (?, ?, ?, ?)",
            (item["name"], item["email"], item["mobile"], item["date_of_birth"])).lastrowid
        mid = db.execute(
            """INSERT INTO venue_membership (person_id, venue_id, status, hr_link_status, hrpulse_person_id)
               VALUES (?, ?, 'active', 'both', ?)""",
            (person_id, venue_id, item["hrpulse_person_id"])).lastrowid
        db.execute(
            """INSERT INTO rota_staff_detail (venue_membership_id, hourly_pay_rate, home_address, start_date)
               VALUES (?, 0, ?, ?)""",
            (mid, item["home_address"], item["start_date"]))
        # 'invited' with no token, no expiry and no invited_at: nothing was
        # sent, no link exists that could be used, and the Staff page's Send
        # invite (admin_config.resend_invite) issues the first real one.
        db.execute(
            """INSERT INTO app_access (venue_membership_id, app_id, permission_level, status, invite_method)
               VALUES (?, ?, 'staff', 'invited', ?)""",
            (mid, app_id, "sms" if item["mobile"] and not item["email"] else "email"))
        _log_change(db, plan_id, mid, "created", None, item["name"])
        created.append({"hrpulse_person_id": item["hrpulse_person_id"],
                        "membership_id": mid, "person_id": person_id})

    leave_out = []
    for item in plan["leave_in"]:
        if item["membership_id"] is not None:
            membership = db.execute("SELECT * FROM venue_membership WHERE id = ? AND venue_id = ?",
                                    (item["membership_id"], venue_id)).fetchone()
        else:
            membership = db.execute(
                "SELECT * FROM venue_membership WHERE venue_id = ? AND hrpulse_person_id = ?",
                (venue_id, item["hrpulse_person_id"])).fetchone()
        if membership is None:
            raise _BadPlan("leave_in person not found at this venue", ref=item["ref"])
        detail = db.execute("SELECT usual_daily_hours FROM rota_staff_detail WHERE venue_membership_id = ?",
                            (membership["id"],)).fetchone()
        per_day = usual_daily_hours(db, membership["person_id"], venue_id,
                                    detail["usual_daily_hours"] if detail else None)
        hours = None if per_day is None else round(item["days"] * per_day, 2)
        leave_id = db.execute(
            """INSERT INTO leave_request
               (person_id, venue_id, start_date, end_date, leave_type, note, status, decided_at,
                days_counted, hours_counted)
               VALUES (?, ?, ?, ?, ?, ?, 'approved', datetime('now'), ?, ?)""",
            (membership["person_id"], venue_id, item["start_date"], item["end_date"], item["leave_type"],
             COPIED_LEAVE_NOTE, item["days"], hours)).lastrowid
        _log_change(db, plan_id, membership["id"], "leave_in", None,
                    f"{item['start_date']} to {item['end_date']} {item['leave_type']} "
                    f"{item['days']:g} days (leave {leave_id})")
        leave_out.append({"ref": item["ref"], "leave_id": leave_id})

    _ensure_settings_row(db, venue_id)
    settings = db.execute("SELECT * FROM venue_settings WHERE venue_id = ?", (venue_id,)).fetchone()
    _log_change(db, plan_id, None, "holiday_year_start", settings["holiday_year_start_date"],
                plan["holiday_year_start"])
    db.execute(
        """UPDATE venue_settings SET holiday_year_start_date = ?, hrpulse_linked = 1, hrpulse_available = 1,
               hrpulse_linking = 0, hrpulse_company_id = COALESCE(?, hrpulse_company_id),
               hrpulse_link_url = COALESCE(?, hrpulse_link_url), hrpulse_link_error = NULL,
               hrpulse_synced_at = ?
           WHERE venue_id = ?""",
        (plan["holiday_year_start"], plan["company_id"], plan["hr_link_url"],
         datetime.now(timezone.utc).isoformat(timespec="seconds"), venue_id))

    return {"ok": True, "created": created, "leave_in": leave_out}


@internal_bp.route("/link/state", methods=["POST"])
@limiter.limit("60 per minute")
def link_state():
    """HR-Pulse telling us what to show. An upsert, safe to repeat. With no
    venue_id it applies to every venue the pub has (HR-Pulse saying "this pub
    has HR-Pulse" before any venue is chosen). Unlinking keeps the cross-ids,
    so a null hrpulse_person_id or company_id never clears a stored one."""
    if not _authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    pub_id = data.get("pub_id")
    if pub_id is None:
        return jsonify({"error": "pub_id is required"}), 400
    db = get_db()
    venue_id = data.get("venue_id")
    if venue_id is not None:
        venue = _link_venue(db, pub_id, venue_id)
        if venue is None:
            return jsonify({"error": "not_found"}), 404
        venue_ids = [venue["id"]]
    else:
        venue_ids = [r["id"] for r in db.execute("SELECT id FROM venue WHERE pub_id = ? ORDER BY id", (pub_id,))]

    people = data.get("people") or []
    try:
        company_id = _int_or_none(data.get("company_id"), "company_id")
        if not isinstance(people, list) or not all(isinstance(p, dict) for p in people):
            raise _BadPlan("people must be a list of objects")
        for person in people:
            in_venue = venue_ids and db.execute(
                f"SELECT 1 FROM venue_membership WHERE id = ? AND venue_id IN ({','.join('?' * len(venue_ids))})",
                (person.get("membership_id"), *venue_ids)).fetchone()
            if not in_venue:
                raise _BadPlan("membership_not_in_venue", membership_id=person.get("membership_id"))
            if person.get("hr_link_status") not in (*LINK_STATUSES, None):
                raise _BadPlan("hr_link_status must be 'both', 'rota_only' or null",
                               membership_id=person.get("membership_id"))
            _int_or_none(person.get("hrpulse_person_id"), "hrpulse_person_id")
    except _BadPlan as bad:
        return jsonify(bad.body), 400

    for vid in venue_ids:
        _ensure_settings_row(db, vid)
        db.execute(
            """UPDATE venue_settings SET hrpulse_linked = ?, hrpulse_available = ?, hrpulse_linking = ?,
                   hrpulse_company_id = COALESCE(?, hrpulse_company_id), hrpulse_link_error = ?,
                   hrpulse_synced_at = COALESCE(?, hrpulse_synced_at),
                   hrpulse_link_url = COALESCE(?, hrpulse_link_url)
               WHERE venue_id = ?""",
            (1 if data.get("linked") else 0, 1 if data.get("available") else 0,
             1 if data.get("linking") else 0, company_id, _clean_text(data.get("error")),
             _clean_text(data.get("synced_at")), _clean_text(data.get("hr_link_url")), vid))
    for person in people:
        db.execute(
            """UPDATE venue_membership SET hr_link_status = ?,
                   hrpulse_person_id = COALESCE(?, hrpulse_person_id) WHERE id = ?""",
            (person.get("hr_link_status"), person.get("hrpulse_person_id"), person["membership_id"]))
    db.commit()
    return jsonify({"ok": True, "venues": venue_ids})
