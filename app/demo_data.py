"""
What the demo loads into RotaPulse, and what it switches off (app/demo.py).

Only ever used with DEMO_MODE=1. Also holds two doors the live app has no need
of: a sign-in for the owner (live relies on the shared family cookie, which the
demo's free web addresses can't share), and a switch to one of the staff, so a
rep can show clocking in without a second login.
"""

import random
from datetime import datetime, timedelta
from urllib.parse import urlparse

from app import config, db, demo

BLOCKED = {
    # Ours rather than the pub's, and anything to do with accounts.
    "family_admin.*": "ALL", "dev_login": "ALL", "onboarding.*": "ALL",
    "rota_login.forgot_password": "ALL", "rota_login.reset_password": "ALL",
    "venues.setup": "ALL",
    "admin_config.create_staff": "ALL", "admin_config.resend_invite": "ALL",
    "admin_config.hrpulse_link": "ALL", "admin_config.hrpulse_unlink": "ALL",
    # Money.
    "billing.upgrade": "ALL", "billing.change_band": "ALL", "billing.manage": "ALL",
    "billing.success": "ALL", "billing.cancelled": "ALL", "stripe_webhook": "ALL",
    # Messages.
    "rota_grid.notify_week": "ALL", "rota_grid.notify_week_changes": "ALL",
    "rota_grid.notify_open_shift": "ALL",
    # Server to server. TaskPulse will need internal.clock_status when it joins.
    "internal.*": "ALL",
}
SENDS = {"admin_config.create_staff", "admin_config.resend_invite", "rota_grid.notify_week",
         "rota_grid.notify_week_changes", "rota_grid.notify_open_shift"}

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


# --- Loading ---------------------------------------------------------------

def _clock(hour):
    return f"{hour % 24:02d}:00"


def _shifts_on(data, day):
    return data["rotapulse"]["pattern"][DAYS[day.weekday()]]


def staff_to_show(today):
    """The member of staff the rep can switch to: whoever starts latest today,
    so there is usually still a shift to clock in to. Managers don't count."""
    data = demo.pub()
    staff = {p["id"]: p for p in data["staff"] if p["level"] == "staff"}
    latest = max((s for s in _shifts_on(data, today) if s["staff"] in staff),
                 key=lambda s: s["from"])
    return staff[latest["staff"]]


def _clocked(day, shift, exact, now):
    """(clock-in, clock-out) for a shift, either None if it hasn't happened."""
    rng = random.Random(f"{day}-{shift['staff']}")
    early, late = (0, 0) if exact else (rng.randint(-6, 4), rng.randint(-3, 7))
    midnight = datetime.combine(day, datetime.min.time())
    came = midnight + timedelta(hours=shift["from"], minutes=early)
    went = midnight + timedelta(hours=shift["to"], minutes=late)
    return came if came <= now else None, went if went <= now else None


def load(today):
    from app.rota_grid import _record_week_sent, _rostered_week
    from app.uk_time import uk_now
    from app.venues import create_venue

    demo.require_demo_database(db.DB_PATH)
    db.init_schema()
    data = demo.pub()
    pub, owner, rota = data["pub"], data["owner"], data["rotapulse"]
    monday = today - timedelta(days=today.weekday())
    conn = db.get_connection()

    # No postcode passed: that would look it up online, and it doesn't exist.
    venue_id, _ = create_venue(conn, pub["id"], pub["name"],
                               f"{owner['first_name']} {owner['last_name']}", owner["email"])
    conn.execute("UPDATE venue SET postcode = ?, latitude = ?, longitude = ? WHERE id = ?",
                 (pub["postcode"], rota["latitude"], rota["longitude"], venue_id))
    conn.execute("UPDATE venue_settings SET target_staff_cost_percent = ? WHERE venue_id = ?",
                 (rota["target_staff_cost_percent"], venue_id))
    conn.execute(
        """UPDATE rota_subscription SET plan = 'active', subscription_status = 'active',
           current_tier = 2, current_period_end = ? WHERE venue_id = ?""",
        ((today + timedelta(days=21)).isoformat(), venue_id))

    # The team. hub_person_id matches the Hub's own copy of them.
    app_id = db.get_app_id(conn, "rotapulse")
    roles, people = {}, {}
    for p in data["staff"]:
        if p["role"] not in roles:
            roles[p["role"]] = conn.execute("INSERT INTO venue_role (venue_id, name) VALUES (?, ?)",
                                            (venue_id, p["role"])).lastrowid
        person_id = people[p["id"]] = conn.execute(
            "INSERT INTO person (name, email, mobile, hub_person_id) VALUES (?, ?, ?, ?)",
            (p["name"], p["email"], p["mobile"], p["id"])).lastrowid
        membership_id = conn.execute(
            "INSERT INTO venue_membership (person_id, venue_id, job_role_id) VALUES (?, ?, ?)",
            (person_id, venue_id, roles[p["role"]])).lastrowid
        conn.execute(
            """INSERT INTO app_access (venue_membership_id, app_id, permission_level, status, accepted_at, approved_at)
               VALUES (?, ?, ?, 'active', datetime('now'), datetime('now'))""",
            (membership_id, app_id, "rota_admin" if p["level"] == "manager" else "staff"))
        works = {day: any(s["staff"] == p["id"] for s in rota["pattern"][day]) for day in DAYS}
        conn.execute(
            "INSERT INTO rota_staff_detail (venue_membership_id, hourly_pay_rate, availability) VALUES (?, ?, ?)",
            (membership_id, p["hourly_rate"], demo.json.dumps(works)))

    # The rota, and who clocked in. Whoever the rep can switch to is left to
    # clock in today, in front of the customer.
    now = uk_now()
    role_of = {p["id"]: roles[p["role"]] for p in data["staff"]}
    shown = staff_to_show(today)["id"]
    shift_ids = {}
    for week in range(-rota["weeks_back"], rota["weeks_ahead"] + 1):
        for n, name in enumerate(DAYS):
            day = monday + timedelta(weeks=week, days=n)
            for s in rota["pattern"][name]:
                shift_id = shift_ids[week, name, s["staff"]] = conn.execute(
                    """INSERT INTO shift (venue_id, person_id, venue_role_id, shift_date, start_time, end_time)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (venue_id, people[s["staff"]], role_of[s["staff"]], day.isoformat(),
                     _clock(s["from"]), _clock(s["to"]))).lastrowid
                came, went = _clocked(day, s, week == -1, now)
                if came is None or (day == today and s["staff"] == shown):
                    continue
                conn.execute(
                    """INSERT INTO attendance (shift_id, clock_in_at, clock_in_location_confirmed,
                                               clock_out_at, clock_out_location_confirmed)
                       VALUES (?, ?, 1, ?, ?)""",
                    (shift_id, came.isoformat(" "), went and went.isoformat(" "), 1 if went else None))
        # Staff have been told about every week but the last, which is left for
        # the rep to press Notify on.
        if week < rota["weeks_ahead"]:
            start = monday + timedelta(weeks=week)
            told = _rostered_week(conn, venue_id, start)
            for person_id, entry in told.items():
                _record_week_sent(conn, venue_id, start, person_id, entry["shifts_text"])
            conn.execute(
                """INSERT INTO week_notification (venue_id, week_start_date, notified_at, recipient_count)
                   VALUES (?, ?, ?, ?)""",
                # The Thursday of the week before last, so it is always in the past.
                (venue_id, start.isoformat(), f"{start - timedelta(days=11)} 10:30:00", len(told)))

    def on(week, day):
        return (monday + timedelta(weeks=week, days=DAYS.index(day))).isoformat()

    for week, column, amount in ((0, "predicted_amount", rota["predicted_turnover_this_week"]),
                                 (-1, "actual_amount", rota["actual_turnover_last_week"])):
        conn.execute(f"INSERT INTO weekly_turnover (venue_id, week_start_date, {column}) VALUES (?, ?, ?)",
                     (venue_id, on(week, "mon"), amount))

    # Waiting for the owner.
    leave, swap, spare = rota["leave"], rota["swap"], rota["open_shift"]
    conn.execute("INSERT INTO leave_request (person_id, venue_id, start_date, end_date) VALUES (?, ?, ?, ?)",
                 (people[leave["staff"]], venue_id, on(leave["week"], leave["from"]), on(leave["week"], leave["to"])))
    conn.execute(
        """INSERT INTO shift_swap_request (shift_id, from_person_id, to_person_id, status, peer_responded_at)
           VALUES (?, ?, ?, 'pending_admin', datetime('now'))""",
        (shift_ids[swap["week"], swap["day"], swap["from"]], people[swap["from"]], people[swap["to"]]))
    conn.execute(
        """INSERT INTO shift (venue_id, venue_role_id, shift_date, start_time, end_time, status)
           VALUES (?, ?, ?, ?, ?, 'open')""",
        (venue_id, roles[spare["role"]], on(spare["week"], spare["day"]),
         _clock(spare["from"]), _clock(spare["to"])))
    conn.commit()
    conn.close()


# --- In the running app ----------------------------------------------------

# Answers the browser's "where are you?" with the pub, so clocking in works in a
# customer's pub and the tablet never asks for its location.
AT_THE_PUB = """<script>
if (navigator.geolocation) navigator.geolocation.getCurrentPosition = function (found) {
  found({coords: {latitude: %s, longitude: %s, accuracy: 5}});
};
</script>"""


def _viewing_staff():
    import flask
    return flask.session.get("rotapulse_person_id") is not None


def page_note(endpoint):
    import flask
    from flask_wtf.csrf import generate_csrf

    if flask.session.get("pub_id") is None:
        return ""
    owner = demo.pub()["owner"]["first_name"]
    if _viewing_staff():
        label = f"Back to {owner} (owner)"
    else:
        person = staff_to_show(demo.today())
        label = f"See it as {person['name'].split()[0]} (staff)"
    note = (
        '<form method="post" action="/demo/switch" style="position:fixed;right:8px;bottom:8px;'
        'z-index:2147483000;margin:0">'
        f'<input type="hidden" name="csrf_token" value="{generate_csrf()}">'
        '<button type="submit" style="width:auto;margin:0;background:#fff;color:#06223b;'
        'border:1px solid #06223b;border-radius:999px;padding:10px 14px;cursor:pointer;'
        f'font:600 14px/1.2 system-ui,sans-serif">{label}</button></form>')
    if (endpoint or "").startswith("staff_portal."):
        rota = demo.pub()["rotapulse"]
        note += AT_THE_PUB % (rota["latitude"], rota["longitude"])
    return note


def _check_password(email, password):
    """The owner's pub id if the demo PricePulse knows this login, None if it
    doesn't. The Hub signs people in the same way."""
    import requests

    # A sleeping PricePulse takes up to a minute to answer.
    resp = requests.post(f"{config.PRICEPULSE_INTERNAL_URL}/internal/verify-login",
                         json={"email": email, "password": password}, timeout=75,
                         headers={"Authorization": f"Bearer {config.INTERNAL_API_SECRET}"})
    if resp.status_code == 401:
        return None
    resp.raise_for_status()
    return resp.json()["pub_id"]


def install(app):
    import flask
    import requests

    from app import media
    from app.extensions import limiter
    from app.rota_login import _safe_next
    from app.venues import _slugify

    slug = _slugify(demo.pub()["pub"]["name"])
    media.UPLOAD_DIR = demo.DEMO_DIR / "uploads"
    media.AVATAR_DIR = media.UPLOAD_DIR / "avatars"
    media.ATTENDANCE_PHOTO_DIR = media.UPLOAD_DIR / "attendance_photos"

    @app.before_request
    def demo_doors():
        """Staff have no passwords here, so their login page is a dead end:
        logging out of the staff view, or straying off it, leads back to the
        owner."""
        if flask.request.endpoint == "rota_login.login":
            flask.session.pop("rotapulse_person_id", None)
            flask.session.pop("_flashes", None)
            signed_in = flask.session.get("pub_id") is not None
            return flask.redirect("/" if signed_in else flask.url_for("demo_sign_in"))
        if flask.request.endpoint == "venues.entry" and _viewing_staff():
            return flask.redirect(flask.url_for("staff_portal.home", slug=slug))
        return None

    @app.route("/demo/sign-in", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 100 per hour", methods=["POST"])
    def demo_sign_in():
        if flask.request.method == "POST":
            email = flask.request.form.get("email", "").strip().lower()
            try:
                pub_id = _check_password(email, flask.request.form.get("password", ""))
            except (requests.RequestException, ValueError, KeyError):
                flask.flash("Couldn't check that login. PricePulse may still be waking up: "
                            "wait a minute and try again.", "error")
                return flask.render_template("demo_sign_in.html")
            if pub_id is None:
                flask.flash("Invalid email or password.", "error")
                return flask.render_template("demo_sign_in.html")
            flask.session.clear()
            flask.session.permanent = True
            flask.session["pub_id"] = pub_id
            flask.session["landlord_email"] = email
            # `next` arrives as a full address. Keep it only if it is ours.
            going = urlparse(flask.request.args.get("next", ""))
            path = going.path + (f"?{going.query}" if going.query else "")
            ours = going.netloc in ("", flask.request.host) and _safe_next(path)
            return flask.redirect(path if ours else "/")
        return flask.render_template("demo_sign_in.html")

    @app.route("/demo/switch", methods=["POST"])
    def demo_switch():
        if flask.session.get("pub_id") is None:
            return flask.redirect(flask.url_for("demo_sign_in"))
        if _viewing_staff():
            flask.session.pop("rotapulse_person_id")
            return flask.redirect("/")
        person = db.get_db().execute("SELECT id FROM person WHERE hub_person_id = ?",
                                     (staff_to_show(demo.today())["id"],)).fetchone()
        flask.session["rotapulse_person_id"] = person["id"]
        return flask.redirect(flask.url_for("staff_portal.home", slug=slug))
