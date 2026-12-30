import json
import os
from pathlib import Path
from urllib.parse import urlparse

import flask
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError

from app import config, db, demo
from app.date_format import (LATE_START_MINUTES, format_uk_date, format_uk_datetime, format_uk_time,
                             variance_label)
from app.leave import LEAVE_TYPE_LABELS, LEAVE_TYPE_SHORT

BASE_DIR = Path(__file__).resolve().parent.parent


def create_app():
    app = flask.Flask(__name__)
    config.apply(app)
    # The sales demo's locks, label and switched-off pages. Nothing in live.
    # First, so its checks run ahead of every other before_request.
    demo.install(app, config)

    # Behind Waitress + a reverse proxy: trust exactly one proxy hop for the
    # client IP and scheme, so the rate limiter keys on the real remote
    # address (X-Forwarded-For) rather than the proxy's, and url_for(_external)
    # honours X-Forwarded-Proto.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    # ...except waitress strips X-Forwarded-* before ProxyFix can read them,
    # so that alone leaves url_for(_external) on http. After ProxyFix.
    config.pin_https_scheme(app)

    # In-memory limiter storage is correct for a single Waitress process (the
    # current deployment). A multi-instance/multi-process deployment would
    # need a shared backend (e.g. redis) so limits are enforced globally.
    from app.extensions import limiter
    limiter.init_app(app)

    # Cap request bodies so an oversized upload can't exhaust memory/disk
    # (covers the avatar/attendance-photo uploads in app/media.py).
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

    db.init_app(app)
    # Additive-only and idempotent (CREATE TABLE IF NOT EXISTS +
    # _add_column_if_missing), so it is safe on every boot -- and it is the
    # only thing that makes a migration actually REACH the deployment. Until
    # this line existed, a new column landed in the code on push and never in
    # the live database: nothing in wsgi.py, the Dockerfile or the entrypoint
    # ran it, and scripts/init_db.py is a developer's script that nobody was
    # going to remember. /health reports an environment variable, so it
    # confirmed the deploy while the schema silently stayed behind.
    # pubpulse-hub does this in create_app() and pricepulse in wsgi.py;
    # RotaPulse was the outlier.
    db.init_schema()
    csrf = CSRFProtect(app)

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        """Replace Werkzeug's bare "Bad Request" body with something a member
        of bar staff can act on.

        With WTF_CSRF_TIME_LIMIT unset this fired on every long shift (see
        app/config.py); that cause is fixed, but a CSRF check can still fail
        legitimately — the session was cleared, the browser dropped the
        cookie, the page was restored on a different device. Whatever the
        reason, the person is standing there mid-shift unable to clock out,
        and an unstyled white page reading "The CSRF token has expired" tells
        them nothing and offers no way forward. This gives them the one thing
        that actually helps: a link back to the page they came from, freshly
        rendered with a valid token.

        Still a 400 — the request genuinely was rejected, and nothing was
        written. Only the presentation changes."""
        referrer = flask.request.referrer or ""
        # Follow the referrer only when it points back at us. It's a link
        # rather than a redirect, but an attacker-supplied Referer must not
        # get to put its own destination on a RotaPulse-branded error page.
        host = urlparse(referrer).netloc
        back = referrer if referrer and host in ("", flask.request.host) else None
        return flask.render_template("csrf_error.html", back=back), 400

    app.jinja_env.filters["from_json"] = lambda s: json.loads(s) if s else {}
    app.jinja_env.filters["uk_date"] = format_uk_date
    app.jinja_env.filters["uk_datetime"] = format_uk_datetime
    app.jinja_env.filters["uk_time"] = format_uk_time
    app.jinja_env.filters["variance_label"] = variance_label
    app.jinja_env.globals["LATE_START_MINUTES"] = LATE_START_MINUTES
    app.jinja_env.filters["leave_label"] = lambda key: LEAVE_TYPE_LABELS.get(key or "paid", "Leave")
    app.jinja_env.filters["leave_short"] = lambda key: LEAVE_TYPE_SHORT.get(key or "paid", "Off")

    @app.context_processor
    def inject_support_readonly():
        """True for a family-admin support session, which may look at every
        admin screen but cannot save anything (app/rota_auth.py).

        Deliberately g.get(): family_admin's own blueprint never runs
        register_identity, so permission_levels is unset there -- and that
        blueprint holds the ONE write a support session IS allowed (granting a
        complimentary subscription), which must not be disabled.
        """
        return {
            "support_readonly": flask.g.get("permission_levels") == {"support_readonly"},
            "support_logout_url": config.PRICEPULSE_ADMIN_LOGOUT_URL,
        }

    @app.context_processor
    def inject_hub_url():
        # An owner session here isn't a RotaPulse-specific login at all —
        # it's the same shared PubPulse session cookie the sibling apps and
        # the Hub all read. "My Apps" just links back to it.
        return {"pubpulse_hub_url": config.PUBPULSE_HUB_URL}

    @app.context_processor
    def _inject_pending_staff_approvals():
        """Badge on the Staff nav link. Only queried for an admin who has a
        venue in scope, and wrapped like _inject_whoami below — a badge is
        never worth taking a page down for."""
        try:
            if not (flask.g.get("permission_levels", set()) & {"app_admin", "rota_admin"}):
                return {"pending_staff_approvals": 0}
            venue = flask.g.get("venue")
            if not venue:
                return {"pending_staff_approvals": 0}
            from app.admin_config import pending_approval_count
            from app.db import get_db

            return {"pending_staff_approvals": pending_approval_count(get_db(), venue["id"])}
        except Exception:
            return {"pending_staff_approvals": 0}

    @app.context_processor
    def _inject_hrpulse_pill():
        """The HR-Pulse link mode pill beside the identity chip
        (app/hrpulse_link.py). Owner and Managers only; a failure hides the
        pill rather than the page."""
        try:
            levels = flask.g.get("permission_levels") or set()
            venue = flask.g.get("venue")
            if not venue or not (levels & {"app_admin", "rota_admin"}):
                return {"hrpulse_pill": None}
            from app import hrpulse_link
            from app.db import get_db
            return {"hrpulse_pill": hrpulse_link.pill_for(hrpulse_link.link_row(get_db(), venue["id"]), levels)}
        except Exception:
            return {"hrpulse_pill": None}

    @app.context_processor
    def _inject_whoami():
        # Renders on every page, error pages included, so a failure in here
        # must not take a 500 page down with it — the chip just doesn't show.
        from app.whoami import current_identity
        try:
            return {"whoami": current_identity()}
        except Exception:
            return {"whoami": None}

    @app.template_global()
    def app_version():
        """The commit this instance is running, sent with a Help & feedback
        report so "which version were they on?" is answerable from the ticket
        rather than from guessing at the deploy history. Same value /health
        reports."""
        return os.environ.get("RENDER_GIT_COMMIT", "dev")[:12]

    @app.template_global()
    def static_version(filename):
        """Cache-busting query string for a static asset, based on its own
        mtime — same idiom as the sibling apps."""
        path = Path(app.static_folder) / filename
        try:
            return int(path.stat().st_mtime)
        except OSError:
            return 0

    _LEAVE_ENDPOINTS = {
        "rota_grid.leave_queue",
        "rota_grid.approve_leave",
        "rota_grid.decline_leave",
        "rota_grid.create_leave",
    }

    @app.template_global()
    def nav_section():
        """Which top-nav item the current page belongs to, for underlining
        the active one in base.html. Rota and Leave share a blueprint
        (rota_grid), so those are split out by endpoint name; Staff and
        Settings likewise share admin_config."""
        endpoint = flask.request.endpoint or ""
        if endpoint in _LEAVE_ENDPOINTS:
            return "leave"
        if endpoint.startswith("rota_grid."):
            return "rota"
        if endpoint in ("admin_config.settings", "admin_config.hrpulse_link",
                        "admin_config.hrpulse_unlink"):
            return "settings"
        if endpoint.startswith("admin_config."):
            return "staff"
        if endpoint.startswith("payroll."):
            return "payroll"
        if endpoint.startswith("dashboard."):
            return "dashboard"
        if endpoint.startswith("billing."):
            return "subscription"
        if endpoint.startswith("staff_portal."):
            return "my_shifts"
        return None

    from app.admin_config import admin_bp
    from app.billing import billing_bp, no_card_trial, register_webhook
    app.jinja_env.globals["no_card_trial"] = no_card_trial
    from app.dashboard import dashboard_bp
    from app.family_admin import family_admin_bp
    from app.help_feedback import help_feedback_bp
    from app.internal import internal_bp
    from app.media import media_bp
    from app.onboarding import onboard_bp
    from app.payroll import payroll_bp
    from app.leave_report import leave_report_bp
    from app.rota_grid import rota_bp
    from app.rota_login import login_bp
    from app.staff_portal import staff_bp
    from app.venues import venues_bp

    app.register_blueprint(venues_bp)
    app.register_blueprint(onboard_bp)
    app.register_blueprint(login_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(rota_bp)
    app.register_blueprint(staff_bp)
    app.register_blueprint(payroll_bp)
    app.register_blueprint(leave_report_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(billing_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(family_admin_bp)
    # Deliberately NOT csrf-exempt, unlike internal_bp below: this one is a
    # browser POST on our own origin (the Help & feedback widget), so it is an
    # ordinary CSRF target. See app/help_feedback.py.
    app.register_blueprint(help_feedback_bp)

    @app.route("/favicon.ico")
    def favicon():
        """Serve the icon at the domain root too, not just via the <link> in
        <head>. Windows .url desktop shortcuts, bookmarks and crawlers request
        /favicon.ico directly and ignore the page markup — without this they
        404 and fall back to a generic icon."""
        return app.send_static_file("icons/favicon.ico")

    @app.route("/robots.txt")
    def robots_txt():
        """Search engines should index the marketing site at
        www.pubpulse.co.uk only — never this application host. Served from a
        route rather than a static file so it works identically on Render
        regardless of how static assets are mounted."""
        return app.response_class(
            "User-agent: *\nDisallow: /\n", mimetype="text/plain"
        )

    @app.route("/healthz")
    def healthz():
        """Liveness probe for Render's Health Check Path: 200 when this instance
        can reach its database on the persistent disk, 503 when it can't, so
        Render stops routing to it and restarts it. Separate from /health, which
        answers "which commit is live" and stays 200 whatever the disk is doing.

        Unauthenticated for the same reason as /health, and says even less: a
        status word and nothing else — no path, no error text, no config."""
        if db.storage_is_reachable():
            return {"status": "ok"}, 200
        return {"status": "unavailable"}, 503

    @app.route("/health")
    def health():
        """Deploy verification: reports the commit this instance is actually
        running, so a deploy can be confirmed rather than assumed. Render sets
        RENDER_GIT_COMMIT automatically; it's absent locally, hence 'unknown'.

        Unauthenticated on purpose (same reasoning as /robots.txt — it has to
        answer without a session to be useful), so it is deliberately minimal:
        an app name and a commit, and nothing about configuration, environment
        or data. Keep it that way. Identical in all five family apps."""
        return {
            "app": "rotapulse",
            "commit": os.environ.get("RENDER_GIT_COMMIT", "unknown")[:12],
            "status": "ok",
        }

    # Server-to-server only (bearer-secret authed, no session/CSRF token) —
    # exempted the same way the Stripe webhook is below.
    csrf.exempt(internal_bp)
    app.register_blueprint(internal_bp)

    webhook_view = register_webhook(app)
    csrf.exempt(webhook_view)

    if os.environ.get("FLASK_ENV") != "production":
        @app.route("/dev-login")
        def dev_login():
            """Local-dev-only convenience: sets session['pub_id'] directly,
            simulating an already-authenticated shared PubPulse session
            without a real cross-app PricePulse login — there's no other way
            to reach the owner-only pages on a laptop with no real PubPulse
            account. Never registered when FLASK_ENV=production."""
            pub_id = flask.request.args.get("pub_id", type=int)
            if pub_id is None:
                return "Usage: /dev-login?pub_id=0 (matches scripts/init_db.py's seeded dev venue)", 400
            flask.session.permanent = True
            flask.session["pub_id"] = pub_id
            flask.session["landlord_email"] = flask.request.args.get("email", "dev@example.com")
            return flask.redirect(flask.url_for("venues.entry"))

    @app.route("/sw.js")
    def service_worker():
        resp = flask.send_file(
            BASE_DIR / "app" / "static" / "sw.js", mimetype="application/javascript"
        )
        resp.headers["Service-Worker-Allowed"] = "/"
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.after_request
    def set_security_headers(resp):
        # Baseline hardening headers. setdefault() so a view that sets its own
        # header (e.g. the service worker above) is never overridden.
        # Application host, not the marketing site: keep every response out of
        # search results. robots.txt stops the crawl; this header stops the URL
        # being listed even if a crawler finds it linked from somewhere else.
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        # HSTS only when cookies are already HTTPS-only (production). A
        # Content-Security-Policy is deliberately NOT enforced here yet — it
        # needs testing against inline scripts and the PWA service worker.
        if app.config.get("SESSION_COOKIE_SECURE"):
            resp.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        # Report-only CSP: browsers evaluate and report violations but never
        # block, so this can't break inline scripts, the PWA service worker or
        # the Stripe.js embed. Tune against real violation reports, then
        # promote to an enforcing Content-Security-Policy header.
        resp.headers.setdefault(
            "Content-Security-Policy-Report-Only",
            # app.pubpulse.co.uk serves the shared Help & feedback widget
            # (pubpulse-hub docs/help-widget-integration.md). Added to the
            # report-only policy NOW rather than when it is promoted, so
            # promoting it cannot silently stop the widget loading.
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            f"script-src 'self' 'unsafe-inline' https://js.stripe.com {config.PUBPULSE_HUB_URL}; "
            "frame-src https://js.stripe.com; object-src 'none'; base-uri 'self'",
        )
        return resp

    return app
