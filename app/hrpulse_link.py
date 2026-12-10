"""
The HR-Pulse link, RotaPulse's side (Phase 1, 10 December 2026).

HR-Pulse drives everything (hrpulse docs/rotapulse-link-brief.md section 11):
it reads /internal/link/status and /snapshot, applies the wizard through
/internal/link/apply and tells us what to show through /internal/link/state
(all in app/internal.py). RotaPulse is passive apart from two outbound calls,
both here:

- notify_changed(): the "something changed" poke after leave, or a linked
  member's allowance or carry-over, changes at a LINKED venue. Sent from a
  daemon thread with a 5 second timeout and never allowed to fail the page;
  a lost poke is healed by HR-Pulse's hourly reconcile.
- unlink_remote(): the Unlink button on the link page.

And the mode pill in the top bar (pill_for), worded the same in both apps.
"""

import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from app import config
from app.date_format import format_uk_datetime

log = logging.getLogger(__name__)

OTHER_APP = "HR-Pulse"
TIMEOUT_SECONDS = 5


def link_row(db, venue_id):
    """The venue's stored link state (venue_settings), or None if the venue
    has no settings row yet (which reads as standalone)."""
    return db.execute(
        """SELECT hrpulse_linked, hrpulse_available, hrpulse_linking, hrpulse_company_id,
                  hrpulse_link_error, hrpulse_synced_at, hrpulse_link_url
           FROM venue_settings WHERE venue_id = ?""",
        (venue_id,),
    ).fetchone()


def is_linked(db, venue_id) -> bool:
    row = link_row(db, venue_id)
    return bool(row and row["hrpulse_linked"])


def mode(row):
    """'linked' | 'paused' | 'attention' | 'linking' | 'not_linked' | 'standalone',
    in the precedence order the contract's pill states are listed in."""
    linked = bool(row and row["hrpulse_linked"])
    available = bool(row and row["hrpulse_available"])
    if linked:
        if not available:
            return "paused"
        if row["hrpulse_link_error"]:
            return "attention"
        return "linked"
    if row and row["hrpulse_linking"]:
        return "linking"
    if available:
        return "not_linked"
    return "standalone"


# (label, tone). Same wording in both apps; "X" is the other app.
MODE_LABELS = {
    "linked": (f"Linked with {OTHER_APP}", "green"),
    "paused": (f"Link paused — {OTHER_APP} subscription ended", "amber"),
    "attention": ("Link needs attention", "amber"),
    "linking": ("Linking in progress — nothing is shared yet", "amber"),
    "not_linked": (f"Not linked to {OTHER_APP}", "grey"),
    "standalone": ("Standalone", "grey"),
}


def pill_for(row, levels):
    """The top-bar pill for these permission levels, or None to show nothing.
    Standalone advertises HR-Pulse, so it is for the owner (app_admin) only,
    who is the one who can buy it. Every other state shows to the owner and
    Managers (rota_admin). Staff, and a support session, never see one."""
    levels = levels or set()
    is_owner = "app_admin" in levels
    if not (is_owner or "rota_admin" in levels):
        return None
    current = mode(row)
    if current == "standalone" and not is_owner:
        return None
    label, tone = MODE_LABELS[current]
    return {"mode": current, "label": label, "tone": tone}


def synced_at_display(value):
    """Last sync as "10 December 2026, 14:30" UK time. A timestamp carrying an
    offset (HR-Pulse's, or our own UTC one from apply) is converted to UK time;
    one without is shown as it stands."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(ZoneInfo("Europe/London")).replace(tzinfo=None)
    return format_uk_datetime(parsed)


# --------------------------------------------------------------------------- #
# Outbound calls to HR-Pulse
# --------------------------------------------------------------------------- #

def _post(path, payload):
    """One bearer-authed POST to HR-Pulse. Raises on anything that isn't a
    response (unset config included), so callers decide how loud to be."""
    if not config.HRPULSE_INTERNAL_URL or not config.INTERNAL_API_SECRET:
        raise RuntimeError("HRPULSE_INTERNAL_URL or INTERNAL_API_SECRET is not set")
    return requests.post(
        f"{config.HRPULSE_INTERNAL_URL}{path}",
        json=payload,
        headers={"Authorization": f"Bearer {config.INTERNAL_API_SECRET}"},
        timeout=TIMEOUT_SECONDS,
    )


def _send_changed(pub_id):
    """The poke itself. Runs on its own thread: logs and swallows everything."""
    try:
        resp = _post("/internal/link/rotapulse-changed", {"pub_id": pub_id})
        if resp.status_code >= 300:
            log.warning("HR-Pulse rotapulse-changed poke for pub %s answered HTTP %s",
                        pub_id, resp.status_code)
    except Exception:  # noqa: BLE001 - a poke must never matter to the page
        log.warning("HR-Pulse rotapulse-changed poke for pub %s failed", pub_id, exc_info=True)


def _dispatch(pub_id):
    """Fire-and-forget. Its own function so tests can record pokes instead."""
    threading.Thread(target=_send_changed, args=(pub_id,), daemon=True).start()


def notify_changed(db, venue_id) -> bool:
    """Tell HR-Pulse this venue's leave (or a linked member's allowance or
    carry-over) changed, so it pulls a fresh snapshot. Call AFTER the commit.
    Does nothing unless the venue is linked. Never raises."""
    try:
        row = db.execute(
            """SELECT venue.pub_id, venue_settings.hrpulse_linked FROM venue
               LEFT JOIN venue_settings ON venue_settings.venue_id = venue.id
               WHERE venue.id = ?""",
            (venue_id,),
        ).fetchone()
        if row is None or not row["hrpulse_linked"] or row["pub_id"] is None:
            return False
        _dispatch(int(row["pub_id"]))
        return True
    except Exception:  # noqa: BLE001
        log.warning("Couldn't queue the HR-Pulse poke for venue %s", venue_id, exc_info=True)
        return False


def unlink_remote(pub_id):
    """Ask HR-Pulse to unlink this pub (it unlinks and pushes /state back).
    Returns (ok, error_message)."""
    try:
        resp = _post("/internal/link/unlink", {"pub_id": pub_id})
    except Exception:  # noqa: BLE001
        log.warning("HR-Pulse unlink for pub %s failed", pub_id, exc_info=True)
        return False, f"Couldn't reach {OTHER_APP}, so nothing was unlinked. Please try again in a few minutes."
    if resp.status_code >= 300:
        log.warning("HR-Pulse unlink for pub %s answered HTTP %s", pub_id, resp.status_code)
        return False, (f"{OTHER_APP} didn't confirm the unlink (error {resp.status_code}), so nothing "
                       "was changed. Please try again, or unlink from HR-Pulse's own link page.")
    return True, None
