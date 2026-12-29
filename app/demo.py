"""
Demo mode: the switch, the locks and the reset for The Pulse & Profit.

IDENTICAL in every PubPulse repo; pubpulse-hub holds the original. Change it
there and copy it out. What differs per app is app/demo_data.py (what to load
and which pages are switched off).

Everything here is inert unless DEMO_MODE=1, which is never set in live.
With it set, an app:

  * uses its own database file, data/demo/<app>-demo.db, never the live path;
  * refuses to start if it finds any live address, or any key that could send,
    charge, or read or write the live backups and files (check_environment);
  * throws its data away and loads the fictional pub afresh on every start;
  * labels every page as a demo and switches off the pages in demo_data.BLOCKED.

If DEMO_MODE were ever set on a live service by mistake, the live keys there
make it refuse to start, and the live database file is never opened.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DEMO_MODE = os.environ.get("DEMO_MODE") == "1"

BASE_DIR = Path(__file__).resolve().parent.parent
DEMO_DIR = BASE_DIR / "data" / "demo"
PUB_FILE = Path(__file__).resolve().parent / "demo_pub.json"
# The fictional pub's data must be the same in every repo. tests/test_demo.py
# checks each copy against this.
PUB_FILE_SHA256 = "c0cff38478d21ddc0765d2448fddcd430d9a4c0fe5a80383aec5a2395fa7f1e6"

# The only databases a demo may load or reset.
NAMED_DEMO_DATABASES = frozenset(f"{a}-demo.db" for a in (
    "hub", "pricepulse", "rotapulse", "taskpulse", "diarypulse", "barpulse",
    "perkpulse", "hrpulse"))

# Never allowed in a demo: anything that sends, charges, or reaches the live
# backups or uploaded files.
FORBIDDEN_PREFIXES = ("LITESTREAM_", "R2_", "MAIL_", "BREVO_", "TWILIO_",
                      "STRIPE_", "EXPO_ACCESS", "ADMIN_PASSWORD", "ADMIN_TOTP",
                      "ADMIN_PIN")

_LIVE_HOST = re.compile(r"(?:^|//|\.)(?:[a-z0-9-]+\.)*pubpulse\.co\.uk(?=[:/]|$)", re.IGNORECASE)

BADGE = (
    '<div id="pp-demo-badge" style="position:fixed;left:8px;bottom:8px;z-index:2147483000;'
    'pointer-events:none;background:#06223b;color:#fff;font:600 12px/1.2 system-ui,sans-serif;'
    'padding:6px 10px;border-radius:999px;opacity:.88;'
    '-webkit-print-color-adjust:exact;print-color-adjust:exact">Demo pub: fictional data</div>'
)


class DemoRefused(RuntimeError):
    """The demo will not run like this. Always deliberate, never caught."""


def today():
    """Today at the pub. Every demo date is worked out from this."""
    return datetime.now(ZoneInfo("Europe/London")).date()


def pub():
    return json.loads(PUB_FILE.read_text(encoding="utf-8"))


def pub_file_hash():
    # Line endings differ between a Windows checkout and the server.
    return hashlib.sha256(PUB_FILE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def db_path(app_key, live_path):
    """The database this app should use: its live path, untouched, unless this
    is a demo."""
    return DEMO_DIR / f"{app_key}-demo.db" if DEMO_MODE else live_path


def require_demo_database(path):
    """The lock on loading and resetting. Both conditions, every time."""
    path = Path(path)
    if not DEMO_MODE:
        raise DemoRefused("DEMO_MODE is off: refusing to load or reset demo data.")
    allowed = (DEMO_DIR.resolve(), (DEMO_DIR / "rebuild").resolve())
    if path.name not in NAMED_DEMO_DATABASES or path.resolve().parent not in allowed:
        raise DemoRefused(f"{path} is not a named demo database: refusing to touch it.")


def problems(environ, config_values):
    """Everything that makes this environment unsafe for a demo. Names only:
    a value might be a secret, so none is ever put in a message."""
    found = []
    for name, value in sorted(environ.items()):
        if value and name.startswith(FORBIDDEN_PREFIXES):
            found.append(f"{name} is set (not allowed in a demo)")
        elif _LIVE_HOST.search(value or ""):
            found.append(f"{name} points at a live address")
    for name, value in sorted(config_values.items()):
        values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
        if any(isinstance(v, str) and _LIVE_HOST.search(v) for v in values):
            found.append(f"config.{name} points at a live address (set it for the demo)")
    return found


def check_environment(config=None):
    if not DEMO_MODE:
        return
    values = {k: v for k, v in vars(config).items() if k.isupper()} if config else {}
    found = problems(os.environ, values)
    if found:
        raise DemoRefused("This demo will not start:\n  - " + "\n  - ".join(found))


# --- Loading and resetting -------------------------------------------------

def _pristine(path):
    return Path(path).with_suffix(".pristine")


def _copy_database(source, target):
    """SQLite's own online copy: safe while other requests have the target
    open, and it brings tables whose triggers forbid deletes."""
    src, dst = sqlite3.connect(source), sqlite3.connect(target, timeout=30)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def build(path):
    """Make a freshly loaded demo database at `path`, replacing it."""
    from app import db, demo_data

    require_demo_database(path)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    db.DB_PATH = Path(path)
    demo_data.load(today())


def boot():
    """Called once from wsgi.py. Does nothing in live."""
    if not DEMO_MODE:
        return
    from app import db

    require_demo_database(db.DB_PATH)
    print(f"[demo] Using demo database {db.DB_PATH.name}", flush=True)
    build(db.DB_PATH)
    _copy_database(db.DB_PATH, _pristine(db.DB_PATH))
    _pristine(db.DB_PATH).with_suffix(".date").write_text(today().isoformat())
    print("[demo] The Pulse & Profit is loaded", flush=True)


def reset():
    """Put the demo back to how it started, or reload it if the day has
    changed since, so nothing looks stale."""
    from app import db

    require_demo_database(db.DB_PATH)
    stamp = _pristine(db.DB_PATH).with_suffix(".date")
    if not stamp.exists() or stamp.read_text() != today().isoformat():
        # A separate process, because loading points app.db at another file and
        # this one is still answering requests.
        fresh = DEMO_DIR / "rebuild" / db.DB_PATH.name
        subprocess.run([sys.executable, "-c",
                        "import sys; from app import demo; demo.build(sys.argv[1])", str(fresh)],
                       cwd=BASE_DIR, check=True, timeout=300)
        _copy_database(fresh, _pristine(db.DB_PATH))
        shutil.rmtree(fresh.parent, ignore_errors=True)
        stamp.write_text(today().isoformat())
    _copy_database(_pristine(db.DB_PATH), db.DB_PATH)


# --- In the running app ----------------------------------------------------

def install(app, config):
    """Checks, label, switched-off pages and the reset route. Call before the
    app registers its own before_request hooks. Does nothing in live."""
    if not DEMO_MODE:
        return
    import hmac

    import flask

    from app import demo_data

    check_environment(config)
    app.config["SESSION_COOKIE_NAME"] = "pubpulse_demo_session"

    def demo_reset():
        secret = config.INTERNAL_API_SECRET or ""
        given = flask.request.headers.get("Authorization", "")
        if not secret or not hmac.compare_digest(given, f"Bearer {secret}"):
            return {"error": "unauthorized"}, 401
        reset()
        return {"ok": True}

    @app.before_request
    def demo_switched_off():
        # Answered here, ahead of the app's own sign-in and form checks: the
        # Hub calls it server to server with the shared demo secret.
        if flask.request.path == "/internal/demo-reset" and flask.request.method == "POST":
            return demo_reset()
        endpoint = flask.request.endpoint or ""
        rule = demo_data.BLOCKED.get(endpoint) or demo_data.BLOCKED.get(
            endpoint.split(".")[0] + ".*")
        if rule is None or (rule == "POST" and flask.request.method in ("GET", "HEAD")):
            return None
        if endpoint in demo_data.SENDS:
            message = "Demo: message not sent."
        else:
            message = "That's switched off in the demo."
        if flask.request.path.startswith("/internal/"):
            return {"error": "not in the demo"}, 403
        if flask.request.method == "POST":
            flask.flash(message)
            # Path only, so the Referer header can never send anyone elsewhere.
            from urllib.parse import urlparse
            back = urlparse(flask.request.referrer or "")
            path = back.path if back.netloc == flask.request.host else "/"
            return flask.redirect("/" + path.lstrip("/\\"))
        return flask.Response(
            f"<!doctype html><title>Demo</title><body style='font-family:system-ui;padding:2rem'>"
            f"<h1>{message}</h1><p><a href='/'>Back</a></p></body>", status=403)

    @app.after_request
    def demo_label(resp):
        if resp.mimetype != "text/html" or resp.direct_passthrough:
            return resp
        html = resp.get_data(as_text=True)
        extra = BADGE + demo_data.page_note(flask.request.endpoint)
        cut = html.rfind("</body>")
        if cut != -1:
            resp.set_data(html[:cut] + extra + html[cut:])
        return resp

    demo_data.install(app)


# --- Signing the owner in --------------------------------------------------
# The live apps share one cookie, so only the Hub and PricePulse have a login.
# The demo's free web addresses can't share cookies, so each other app gets a
# login page of its own. Called from that app's demo_data.install().

SIGN_IN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Log in: {{ app_name }} demo</title>
<style>
body{margin:0;background:#f3f5f7;color:#06223b;font:16px/1.5 system-ui,sans-serif}
main{max-width:360px;margin:8vh auto;padding:28px;background:#fff;border-radius:14px;box-shadow:0 2px 14px rgba(6,34,59,.12)}
h1{font-size:22px;margin:0 0 4px}p{margin:0 0 18px;color:#4a5b6a}
label{display:block;font-weight:600;margin:14px 0 4px}
input{box-sizing:border-box;width:100%;padding:12px;font:inherit;border:1px solid #9aa8b5;border-radius:8px}
button{width:100%;margin-top:20px;padding:13px;font:600 16px system-ui,sans-serif;color:#fff;background:#06223b;border:0;border-radius:8px;cursor:pointer}
.problem{background:#fdecea;color:#8a1c12;padding:10px 12px;border-radius:8px}
</style></head><body><main>
<h1>Log in to the {{ app_name }} demo</h1>
<p>Use the same email and password as the PricePulse demo.</p>
{% if problem %}<p class="problem" role="alert">{{ problem }}</p>{% endif %}
<form method="post">
<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
<label for="email">Email</label>
<input type="email" id="email" name="email" value="{{ email }}" autocomplete="username" required>
<label for="password">Password</label>
<input type="password" id="password" name="password" autocomplete="current-password" required>
<button type="submit">Log in</button>
</form></main></body></html>"""


def check_password(config, email, password):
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


def _own_path(target, host):
    """`next` arrives as a full address. Keep it only if it is ours."""
    from urllib.parse import urlparse

    going = urlparse(target)
    path = going.path + (f"?{going.query}" if going.query else "")
    ours = (going.netloc in ("", host) and path.startswith("/")
            and not path.startswith("//") and "\\" not in path)
    return path if ours else "/"


def add_owner_sign_in(app, config, limiter, app_name):
    import flask
    import requests

    @app.route("/demo/sign-in", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 100 per hour", methods=["POST"])
    def demo_sign_in():
        problem, email = None, ""
        if flask.request.method == "POST":
            email = flask.request.form.get("email", "").strip().lower()
            try:
                pub_id = check_password(config, email, flask.request.form.get("password", ""))
                problem = "Invalid email or password."
            except (requests.RequestException, ValueError, KeyError):
                pub_id = None
                problem = ("Couldn't check that login. PricePulse may still be waking up: "
                           "wait a minute and try again.")
            if pub_id is not None:
                flask.session.clear()
                flask.session.permanent = True
                flask.session["pub_id"] = pub_id
                flask.session["landlord_email"] = email
                return flask.redirect(_own_path(flask.request.args.get("next", ""), flask.request.host))
        return flask.render_template_string(SIGN_IN_PAGE, app_name=app_name, problem=problem, email=email)
