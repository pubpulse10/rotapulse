"""The sales demo (app/demo.py): its locks, and that its data says what the
brief says. Runs in separate processes, because DEMO_MODE is read at import."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import demo

ROOT = Path(__file__).resolve().parent.parent
SAFE = {
    "DEMO_MODE": "1", "SECRET_KEY": "demo-test-key", "INTERNAL_API_SECRET": "demo-test-secret",
    "FLASK_ENV": "development", "PUBPULSE_HUB_URL": "https://hub.demo.invalid",
    "PRICEPULSE_LOGIN_URL": "/demo/sign-in", "PRICEPULSE_INTERNAL_URL": "https://pricepulse.demo.invalid",
    "PRICEPULSE_ADMIN_LOGOUT_URL": "https://pricepulse.demo.invalid/logout",
    # The tests never ask the real weather service.
    "OPEN_METEO_URL": "https://weather.demo.invalid",
}
KEEP = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE")

# A throwaway demo folder per test, so nothing is left in the checkout.
PRELUDE = """
import json, sys
from pathlib import Path
from app import demo
demo.DEMO_DIR = Path({folder!r}) / "demo"
from app import db
db.DB_PATH = demo.db_path("rotapulse", None)
"""


def run(tmp_path, code, **env):
    environ = {k: v for k, v in os.environ.items() if k.upper() in KEEP}
    environ.update(SAFE, PYTHONUTF8="1")
    environ.update(env)
    return subprocess.run([sys.executable, "-c", PRELUDE.format(folder=str(tmp_path)) + code],
                          cwd=ROOT, env={k: v for k, v in environ.items() if v is not None},
                          capture_output=True, encoding="utf-8", timeout=240)


def value(result):
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


# --- Off in live -----------------------------------------------------------

def test_demo_is_off_unless_asked_for(app):
    from app import db
    assert demo.DEMO_MODE is False
    assert demo.db_path("rotapulse", "live.db") == "live.db"
    assert app.config["SESSION_COOKIE_NAME"] == "session"
    assert "-demo" not in db.DB_PATH.name
    c = app.test_client()
    assert c.get("/demo/sign-in").status_code == 404
    assert "/demo/switch" not in {r.rule for r in app.url_map.iter_rules()}
    assert "pp-demo-badge" not in c.get("/").get_data(as_text=True)


def test_reset_and_load_refuse_when_demo_mode_is_off(tmp_path):
    for path in (tmp_path / "rotapulse.db", demo.DEMO_DIR / "rotapulse-demo.db"):
        with pytest.raises(demo.DemoRefused):
            demo.require_demo_database(path)
    with pytest.raises(demo.DemoRefused):
        demo.reset()


def test_demo_data_is_the_shared_copy():
    assert demo.pub_file_hash() == demo.PUB_FILE_SHA256


# --- Locks with the demo on ------------------------------------------------

def test_only_named_demo_databases_can_be_touched(tmp_path):
    out = run(tmp_path, """
refused = []
for p in (demo.DEMO_DIR / "rotapulse.db", Path("data/rotapulse.db"), Path("elsewhere/rotapulse-demo.db")):
    try: demo.require_demo_database(p)
    except demo.DemoRefused: refused.append(1)
demo.require_demo_database(demo.DEMO_DIR / "rotapulse-demo.db")
print(json.dumps(len(refused)))""")
    assert value(out) == 3


@pytest.mark.parametrize("env", [
    {"LITESTREAM_ACCESS_KEY_ID": "x"}, {"R2_BUCKET": "x"}, {"R2_UPLOADS_SECRET": "x"},
    {"MAIL_SERVER": "smtp.example.com"}, {"STRIPE_SECRET_KEY": "x"}, {"TWILIO_AUTH_TOKEN": "x"},
    {"SESSION_COOKIE_DOMAIN": ".pubpulse.co.uk"},
    # Left unset, each of these falls back to a live address.
    {"PUBPULSE_HUB_URL": None}, {"PRICEPULSE_LOGIN_URL": None}, {"PRICEPULSE_INTERNAL_URL": None},
    {"PRICEPULSE_ADMIN_LOGOUT_URL": None},
])
def test_refuses_to_start_near_anything_live(tmp_path, env):
    out = run(tmp_path, "import wsgi", **env)
    assert out.returncode != 0
    assert "DemoRefused" in out.stderr and "will not start" in out.stderr


# --- What it loads ---------------------------------------------------------

BOOT = """
import wsgi
from datetime import date, timedelta
from app import demo_data
app = wsgi.app
app.config["WTF_CSRF_ENABLED"] = False
conn = db.get_connection()
one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
t = demo.today(); monday = t - timedelta(days=t.weekday())
week = lambda n: monday + timedelta(weeks=n)
rules = {r.endpoint: r.rule.replace("<slug>", "the-pulse-profit") for r in app.url_map.iter_rules()}
RIGHT = {"email": "alex@example.com", "password": "right"}
demo.check_password = lambda config, e, p: 1 if (e, p) == tuple(RIGHT.values()) else None
def signed_in():
    c = app.test_client()
    r = c.post("/demo/sign-in", data=RIGHT)
    assert r.status_code == 302 and r.headers["Location"] == "/", r.status_code
    return c
"""


def test_the_figures_match_the_brief(tmp_path):
    out = value(run(tmp_path, BOOT + """
from app.costs import shift_hours
from app.dashboard import _week_summary
from app.rota_grid import _week_changes
with app.app_context():
    this, last = (_week_summary(db.get_db(), 1, week(n), 32) for n in (0, -1))
    changes = [_week_changes(db.get_db(), 1, week(n)) for n in (0, 1)]
rows = conn.execute("SELECT * FROM shift WHERE status = 'scheduled'").fetchall()
in_week = lambda r, n: week(n) <= date.fromisoformat(r["shift_date"]) < week(n + 1)
print(json.dumps({
  "hours": sum(shift_hours(r["start_time"], r["end_time"]) for r in rows if in_week(r, 0)),
  "per_week": [sum(in_week(r, n) for r in rows) for n in range(-14, 4)],
  "this": [this["predicted_cost"], this["predicted_pct"]], "last": [last["actual_cost"], last["actual_pct"]],
  "changes": changes, "told": one("SELECT COUNT(*) FROM week_notification"),
  "leave": [tuple(r) for r in conn.execute("SELECT start_date, status FROM leave_request")],
  "swap": [tuple(r) for r in conn.execute('''SELECT a.name, b.name, w.status FROM shift_swap_request w
      JOIN person a ON a.id = w.from_person_id JOIN person b ON b.id = w.to_person_id''')],
  "open": [tuple(r) for r in conn.execute('''SELECT s.start_time, s.end_time, r.name FROM shift s
      JOIN venue_role r ON r.id = s.venue_role_id WHERE s.status = 'open' AND s.shift_date > ?''', (t.isoformat(),))],
  "future_clock_ins": one("SELECT COUNT(*) FROM attendance JOIN shift ON shift.id = shift_id WHERE shift_date > ?", t.isoformat()),
  "missing": one('''SELECT COUNT(*) FROM shift LEFT JOIN attendance ON attendance.shift_id = shift.id
      WHERE shift_date < ? AND clock_out_at IS NULL''', (t - timedelta(days=1)).isoformat()),
  "flags": one("SELECT COUNT(*) FROM attendance WHERE variance_flag = 1 OR approval_status IS NOT NULL"),
  "outside": one("SELECT COUNT(*) FROM person WHERE email NOT LIKE '%@example.com' OR mobile NOT LIKE '07700 900%'"),
  "ahead": (week(3) + timedelta(days=3)).isoformat(),
}))"""))
    assert out["hours"] == 210
    per_week = out["per_week"][1]
    assert out["per_week"] == [0] + [per_week] * 16 + [0] and per_week == 29
    assert out["this"] == [3281.75, 31.6]
    assert out["last"] == [3281.75, 32.3]
    assert out["changes"] == [None, None] and out["told"] == 15
    assert out["leave"] == [[out["ahead"], "pending"]]
    assert out["swap"] == [["Jess Adeyemi", "Callum Frost", "pending_admin"]]
    assert out["open"] == [["18:00", "00:00", "Bar Staff"]]
    assert out["future_clock_ins"] == out["missing"] == out["flags"] == out["outside"] == 0


def test_every_page_opens_and_is_labelled_and_the_right_things_are_off(tmp_path):
    out = value(run(tmp_path, BOOT + """
c = signed_in()
pages = ["/", rules["rota_grid.week"] + "?week=" + week(1).isoformat()] + [rules[e] for e in (
    "rota_grid.week", "rota_grid.leave_queue", "rota_grid.swaps", "rota_grid.approvals_queue",
    "rota_grid.leave_history", "payroll.report", "leave_report.report", "dashboard.week", "dashboard.month",
    "dashboard.birthdays", "admin_config.staff_list", "admin_config.settings", "admin_config.roles",
    "admin_config.notification_settings", "billing.subscription", "staff_portal.home", "staff_portal.full_rota",
    "staff_portal.my_swaps", "staff_portal.open_shifts")]
bad = []
for p in pages:
    r = c.get(p, follow_redirects=True)
    html = r.get_data(as_text=True)
    if r.status_code != 200 or "pp-demo-badge" not in html or "(staff)</button>" not in html:
        bad.append([p, r.status_code])
off = {e: c.get(rules[e]).status_code for e in (
    "family_admin.venues", "dev_login", "rota_login.forgot_password", "venues.setup", "internal.link_status",
    "admin_config.hrpulse_link")}
def told(e, **data):
    return "Demo: message not sent." in c.post(rules[e], data=data, follow_redirects=True).get_data(as_text=True)
count = lambda: [one("SELECT COUNT(*) FROM week_notification"), one("SELECT COUNT(*) FROM person")]
before = count()
sends = [told("rota_grid.notify_week", week=week(2).isoformat()),
         told("admin_config.create_staff", name="New Person", email="x@example.com")]
internal = [e for e in rules if e.startswith("internal.") and e not in demo_data.BLOCKED]
print(json.dumps({"bad": bad, "off": off, "internal": internal, "sends": sends, "unchanged": before == count(),
  "pay": c.post(rules["billing.upgrade"]).headers.get("Location"),
  "cookie": app.config["SESSION_COOKIE_NAME"]}))"""))
    assert out["bad"] == []
    assert set(out["off"].values()) == {403}
    assert out["internal"] == ["internal.clock_status"]
    assert out["sends"] == [True, True] and out["unchanged"]
    assert out["pay"] == "/"
    assert out["cookie"] == "pubpulse_demo_session"


def test_signing_in(tmp_path):
    out = value(run(tmp_path, BOOT + """
c = app.test_client()
grid = rules["rota_grid.week"]
first = c.get("/").headers["Location"]
wrong = c.post("/demo/sign-in", data={"email": "alex@example.com", "password": "wrong"})
still = c.get(grid).status_code
def lands(target):
    c = app.test_client()
    return c.post("/demo/sign-in", query_string={"next": target}, data=RIGHT).headers["Location"]
landed = [lands("http://localhost" + grid + "?week=2026-01-05"), lands("https://evil.example/x"), lands("//evil.example")]
def down(config, e, p):
    import requests; raise requests.ConnectionError()
demo.check_password = down
asleep = c.post("/demo/sign-in", data=RIGHT).get_data(as_text=True)
print(json.dumps({"first": first, "wrong": wrong.status_code, "still": still, "lands": landed,
  "asleep": "waking up" in asleep}))"""))
    assert out["first"].startswith("/demo/sign-in")
    assert out["wrong"] == 200 and out["still"] == 302
    assert out["lands"] == ["/v/the-pulse-profit/rota/?week=2026-01-05", "/", "/"]
    assert out["asleep"]


def test_switching_to_staff_and_clocking_in(tmp_path):
    out = value(run(tmp_path, BOOT + """
nobody = app.test_client().post("/demo/switch").headers["Location"]
c = signed_in()
home = c.post("/demo/switch", follow_redirects=True).get_data(as_text=True)
who = demo_data.staff_to_show(t)
shift = one('''SELECT shift.id FROM shift JOIN person ON person.id = shift.person_id
               WHERE shift_date = ? AND name = ?''', t.isoformat(), who["name"])
at = lambda e: rules[e].replace("<int:shift_id>", str(shift))
detail = c.get(at("staff_portal.shift_detail")).get_data(as_text=True)
rota = demo.pub()["rotapulse"]
done = c.post(at("staff_portal.clock_in"), data={"lat": rota["latitude"], "lng": rota["longitude"]},
              follow_redirects=True).get_data(as_text=True)
entry = c.get("/").headers["Location"]
stray = c.get(rules["dashboard.week"], follow_redirects=True).get_data(as_text=True)
print(json.dumps({"nobody": nobody, "home": "Back to Alex (owner)" in home,
  "pay": f"{who['hourly_rate']:.2f}" in home + detail, "geo": "getCurrentPosition = function" in detail,
  "in": "Clocked in" in done,
  "confirmed": one("SELECT clock_in_location_confirmed FROM attendance WHERE shift_id = ?", shift),
  "entry": entry == rules["staff_portal.home"], "stray": "(staff)</button>" in stray and "isn't active" not in stray,
  "back": c.get(rules["dashboard.week"]).status_code}))"""))
    assert out == {"nobody": "/demo/sign-in", "home": True, "pay": False, "geo": True, "in": True,
                   "confirmed": 1, "entry": True, "stray": True, "back": 200}


def test_somebody_has_a_late_shift_to_show_every_day_of_the_week(tmp_path):
    out = value(run(tmp_path, """
from datetime import date, timedelta
from app import demo_data
print(json.dumps([demo_data.staff_to_show(date(2026, 1, 5) + timedelta(days=n))["name"].split()[0]
                  for n in range(7)]))"""))
    assert out == ["Tom", "Jess", "Tom", "Callum", "Jess", "Callum", "Tom"]


def test_reset_puts_everything_back_and_is_repeatable(tmp_path):
    out = value(run(tmp_path, BOOT + """
import hashlib
def picture():
    h = hashlib.sha256()
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
        for row in conn.execute(f"SELECT * FROM {name} ORDER BY rowid"):
            h.update(repr(tuple(row)).encode())
    return h.hexdigest()
before = picture()
conn.execute("DELETE FROM attendance"); conn.commit()
changed = picture()
c = app.test_client()
no = c.post("/internal/demo-reset").status_code
yes = c.post("/internal/demo-reset", headers={"Authorization": "Bearer demo-test-secret"}).status_code
first = picture()
demo.reset()
print(json.dumps([before != changed, no, yes, before == first == picture()]))"""))
    assert out == [True, 401, 200, True]


def test_a_login_from_another_system_does_not_work_here(tmp_path):
    """Live signs with a different SECRET_KEY and calls its cookie "session"."""
    out = value(run(tmp_path, BOOT + """
from flask import Flask
other = Flask("live"); other.secret_key = "a-different-key"
cookie = other.session_interface.get_signing_serializer(other).dumps(
    {"pub_id": 1, "landlord_email": "alex@example.com"})
codes = []
for name in ("session", "pubpulse_demo_session"):
    c = app.test_client(); c.set_cookie(name, cookie)
    codes.append(c.get(rules["rota_grid.week"]).status_code)
print(json.dumps(codes + [signed_in().get(rules["rota_grid.week"]).status_code]))"""))
    assert out == [302, 302, 200]
