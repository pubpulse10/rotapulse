"""
Venue subscription: trial + live Stripe Checkout + webhook. Directly mirrors
taskpulse/app/billing.py's proven pattern (itself mirroring pubpulse's), but
with genuine staff-count tiered pricing (spec §9.1) instead of a flat
binary active/inactive plan.

Tiering approach: ONE Stripe Price with billing_scheme="tiered",
tiers_mode="volume" — volume mode charges the entire quantity at whichever
single tier's flat_amount it falls into, which is exactly "1-5 staff = £10
flat" rather than a per-seat multiplication. Quantity = count of active,
billable ROTA_STAFF_DETAIL rows (admin-only accounts never count — spec
§2.1/§9.1). The top band is 26-50; above it is "price on application", so
staff_cap_reached() stops a 51st billable staff member being made active
(Nov 2026 — this replaced the old "cap at the top band, never block" rule).

NOTE: live billing is NOT the tiered Price described above any more — it is
one flat monthly Price per band (config.STRIPE_PRICE_ROTA_BANDS, quantity 1)
and the band swap is done here. The tiered Price is retired.

Tier changes call stripe.Subscription.modify(..., proration_behavior=
"always_invoice") — this is what makes proration "immediate" per spec
§9.1, rather than rolling it into the next regular invoice.

Known regression class to avoid (already bit both sibling apps once): Stripe
SDK event objects from this SDK version don't support dict-style .get() —
only attribute access / [] indexing. Every field read off event.data.object
below uses getattr(obj, "field", None), never .get(). Tests must mock with
SimpleNamespace, never a plain dict, or this can pass silently again.
"""

import logging
from datetime import datetime, timezone

import requests
import stripe
from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for

from app import cardless, config
from app.db import get_db, get_rota_subscription
from app.notifications import send_email
from app.rota_auth import register_identity, require_permission
from app.venue_scope import register_venue_scope

logger = logging.getLogger(__name__)

stripe.api_key = config.STRIPE_SECRET_KEY

billing_bp = Blueprint("billing", __name__, url_prefix="/v/<slug>/billing")
register_venue_scope(billing_bp)
register_identity(billing_bp)


def count_billable_staff(venue_id: int) -> int:
    """Active app_access on the rotapulse app, with an accompanying
    rota_staff_detail row — admin-only accounts (no pay record) never
    count, matching spec §2.1/§9.1 exactly."""
    db = get_db()
    row = db.execute(
        """SELECT COUNT(DISTINCT venue_membership.id) AS n
           FROM venue_membership
           JOIN app_access ON app_access.venue_membership_id = venue_membership.id
           JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.venue_id = ? AND venue_membership.status = 'active'
           AND app_access.status = 'active'
           AND app_access.app_id = (SELECT id FROM app WHERE key = 'rotapulse')""",
        (venue_id,),
    ).fetchone()
    return row["n"] if row else 0


def _is_billable(db, membership_id: int) -> bool:
    """Whether this membership is already counted by count_billable_staff."""
    return db.execute(
        """SELECT 1 FROM venue_membership
           JOIN app_access ON app_access.venue_membership_id = venue_membership.id
           JOIN rota_staff_detail ON rota_staff_detail.venue_membership_id = venue_membership.id
           WHERE venue_membership.id = ? AND venue_membership.status = 'active'
           AND app_access.status = 'active'
           AND app_access.app_id = (SELECT id FROM app WHERE key = 'rotapulse')""",
        (membership_id,),
    ).fetchone() is not None


def has_staff_detail(db, membership_id: int) -> bool:
    """A rota_staff_detail row is what makes an active member billable — an
    admin-only account has none. Callers use this to tell whether an action
    is about to make someone billable at all."""
    return db.execute(
        "SELECT 1 FROM rota_staff_detail WHERE venue_membership_id = ?", (membership_id,)
    ).fetchone() is not None


def effective_max_staff() -> int:
    """The most billable staff the app will take on. Normally the top band's
    max (50); above it is price on application.

    While a band's Stripe Price isn't configured yet, the cap drops to the
    highest band that HAS one, so a venue can never grow into a band we can't
    bill. It is told to contact us instead of being silently left on a
    cheaper band, or meeting an error at checkout. Written for the 26-50 band,
    deployed before its £68 Price existed (Nov 2026). With no band prices at
    all (dev, tests without Stripe) there's nothing to protect, so the full
    cap applies."""
    priced = [
        max_staff
        for (max_staff, _pence), price in zip(config.STAFF_TIERS, config.STRIPE_PRICE_ROTA_BANDS)
        if price
    ]
    return max(priced) if priced else config.MAX_BILLABLE_STAFF


def staff_cap_message() -> str:
    """'Your team is over N. Contact us for pricing at info@pubpulse.co.uk.',
    N being the cap actually in force (see effective_max_staff)."""
    return (
        f"Your team is over {effective_max_staff()}. "
        f"Contact us for pricing at {config.POA_CONTACT_EMAIL}."
    )


def band_contact_message(band: int) -> str:
    """Shown instead of an error when a band has no Stripe Price yet."""
    max_staff = config.STAFF_TIERS[band - 1][0]
    return (
        f"The band for up to {max_staff} staff isn't available to buy online yet. "
        f"Contact us for pricing at {config.POA_CONTACT_EMAIL}."
    )


def staff_cap_reached(venue_id: int, membership_id: int | None = None) -> bool:
    """True when making one more person billable would take the venue past
    effective_max_staff() (normally 50) — above that is price on application.

    Pass the membership being activated so someone ALREADY counted (a
    re-save, a repeated Hub push) is never refused: they don't add to the
    total. The caller decides whether its action makes the person billable;
    this only answers "is there room for one more?". Checked before every
    route that turns a member active: invite, approval, reinstate, the staff
    record (which creates the pay record) and the Hub access push."""
    db = get_db()
    if membership_id is not None and _is_billable(db, membership_id):
        return False
    return count_billable_staff(venue_id) >= effective_max_staff()


def tier_for_count(count: int) -> int:
    """1-5, per the five bands in config.STAFF_TIERS. A count above the top
    band's max still returns the top tier: staff_cap_reached stops that
    happening through the app, but a venue already over it (or a race) must
    still be priced, not crash."""
    for index, (max_staff, _price_pence) in enumerate(config.STAFF_TIERS, start=1):
        if count <= max_staff:
            return index
    return len(config.STAFF_TIERS)


def _period_end_iso(stripe_subscription_obj) -> str | None:
    """Converts a Stripe subscription object's current_period_end (a Unix
    timestamp) into the same ISO-date-string convention every other date
    column in this family already uses. Mirrors the sibling apps' own
    helper exactly."""
    ts = getattr(stripe_subscription_obj, "current_period_end", None)
    if ts is None:
        # Newer Stripe API versions moved current_period_end OFF the
        # subscription and onto each subscription ITEM. Verified against the
        # live account 2026-08-17 (SDK 15.3.1): the top-level field is simply
        # absent, so this returned None for EVERY subscription — which is why
        # current_period_end was never stored, renewal_at always reached the
        # Hub empty, and the Hub launcher fell back to the stale legacy
        # trial_ends_at and showed a date a fortnight out.
        items = getattr(stripe_subscription_obj, "items", None)
        data = getattr(items, "data", None) if items is not None else None
        if data:
            ts = getattr(data[0], "current_period_end", None)
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


def _push_entitlement(db, venue_id):
    """Notifies the PubPulse Hub of this venue's plan state, keyed by the
    venue's pub_id — mirrors the sibling apps' own push exactly. Best-effort
    and silent on failure."""
    if not config.INTERNAL_API_SECRET:
        return
    venue = db.execute("SELECT pub_id FROM venue WHERE id = ?", (venue_id,)).fetchone()
    sub = get_rota_subscription(db, venue_id)
    if venue is None or venue["pub_id"] is None or sub is None:
        return
    try:
        requests.post(
            f"{config.PUBPULSE_HUB_URL}/internal/entitlements",
            json={
                "pub_id": int(venue["pub_id"]), "app_key": "rotapulse",
                "plan": sub["plan"], "trial_ends_at": sub["trial_ends_at"],
                "subscription_status": sub["subscription_status"],
                "renewal_at": sub["current_period_end"],
                "stripe_customer_id": sub["stripe_customer_id"],
                "stripe_subscription_id": sub["stripe_subscription_id"],
            },
            headers={"Authorization": f"Bearer {config.INTERNAL_API_SECRET}"},
            timeout=5,
        )
    except requests.RequestException:
        pass


def _fetch_referral(pub_id):
    """PricePulse's stored affiliate referral for this pub, as its JSON dict
    ({pub_id, referral_id, affiliate_id, affiliate_token}), or None when it
    can't be had. PricePulse is the family's identity store: the referral is
    captured there once, at registration, and every sibling app reads it back
    rather than capturing its own.

    Its own function so the test suite can stub this one HTTP call —
    tests/conftest.py does for every test, because activation now makes it
    whenever INTERNAL_API_SECRET is set and no test may reach the real
    PricePulse. Never raises: a timeout, a 404 for an unknown pub or a bad
    secret's 401 is logged and reads as "nothing to tag"."""
    url = f"{config.PRICEPULSE_INTERNAL_URL}/internal/pubs/{pub_id}/referral"
    try:
        resp = requests.get(
            url, headers={"Authorization": f"Bearer {config.INTERNAL_API_SECRET}"}, timeout=5,
        )
        if resp.status_code != 200:
            logger.warning(
                "PricePulse referral lookup for pub %s returned HTTP %s", pub_id, resp.status_code,
            )
            return None
        data = resp.json()
    except Exception:  # timeout, connection refused, a body that isn't JSON — anything
        logger.warning("PricePulse referral lookup for pub %s failed", pub_id, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def apply_referral_metadata(pub_id, customer_id):
    """Tags this venue's Stripe Customer with its pub's affiliate referral, so
    Rewardful credits the referring affiliate for what the Customer pays.
    Mirrors PricePulse's function of the same name (its D55/D56). Rewardful
    attributes by Customer metadata.referral alone; the Checkout Session's
    client_reference_id is NOT used for it, because that carries the venue id
    and the webhook and the return-page reconcile both depend on it.

    `pub_id` is the family account id (venue.pub_id) — what PricePulse stores
    the referral against — never the venue id.

    The value written is the affiliate's LINK TOKEN, with the referral id only
    as the fallback for a signup whose token wasn't captured. One referral id
    attaches to ONE Customer only (a second Customer carrying it is silently
    ignored — tested live 10 Sep 2026), and a pub has a separate Customer in
    every family app it subscribes to, so the id may already be spent on a
    sibling's. A token makes Rewardful open a fresh referral for this Customer.

    Makes no Stripe call at all for a pub that wasn't referred — the common
    case. Otherwise it reads the Customer first and writes only when the key
    is absent, which makes it idempotent (the webhook and the return page can
    both run it) and means an attribution already there is never overwritten.
    A present value is deliberately not compared with ours: Rewardful swaps the
    token for its own new referral id within seconds, so it always differs.

    Never raises: a failure is logged and activation carries on. A venue must
    not lose its subscription because the affiliate tag didn't stick;
    Rewardful can attribute it by hand afterwards."""
    if not customer_id or not pub_id or not config.INTERNAL_API_SECRET:
        return
    ref = _fetch_referral(pub_id)
    # A plain JSON dict from PricePulse, so .get() is right here — unlike the
    # Stripe objects below.
    value = ref and (ref.get("affiliate_token") or ref.get("referral_id"))
    if not value:
        return
    try:
        customer = stripe.Customer.retrieve(customer_id)
        if getattr(customer, "deleted", False):
            return
        # Attribute access, not .get(): stripe-python's StripeObject is not a
        # dict (the .get() bug that once silently broke every webhook in the
        # family — see the module docstring).
        existing = getattr(getattr(customer, "metadata", None), "referral", None)
        if existing:
            return
        stripe.Customer.modify(
            customer_id,
            metadata={"referral": value, "pubpulse_pub_id": str(pub_id)},
        )
    except stripe.error.StripeError:
        logger.warning(
            "Couldn't tag Stripe Customer %s with pub %s's referral",
            customer_id, pub_id, exc_info=True,
        )


def current_venue_plan(venue_id: int) -> str:
    db = get_db()
    row = get_rota_subscription(db, venue_id)
    if row is None:
        return "inactive"
    # 'active' is set only by a completed Stripe Checkout — card-backed, and
    # covering Stripe-managed card-trials (status 'trialing'). A bare
    # trial_ends_at is a LEGACY cardless-trial leftover from before
    # card-to-start-a-trial (commit 63b6ac2); it no longer grants access, since
    # venue creation sets no cardless trial and all trials now need a card.
    # A complimentary venue (granted by family admin — see family_admin.comp)
    # has no Stripe subscription at all, so nothing should ever revoke it.
    # Checked ahead of plan so a stray webhook can't take the access away.
    if row["subscription_status"] == "comp":
        return "active"
    return "active" if row["plan"] == "active" else "inactive"


def has_live_subscription(row) -> bool:
    """True only while there is a subscription to change. The stored id alone
    doesn't say so -- it survives a cancellation on purpose (see
    is_returning_customer)."""
    return bool(row and row["plan"] == "active" and row["stripe_subscription_id"])


def no_card_trial(pub_id=None) -> bool:
    """Whether a first trial here needs no card (app/cardless.py). Templates
    call it with no argument, for the pub signed in; it is only worth asking
    about a pub that hasn't been through Checkout before."""
    return cardless.allowed(pub_id or session.get("pub_id"),
                            config.PUBPULSE_HUB_URL, config.INTERNAL_API_SECRET)


def is_returning_customer(row) -> bool:
    """True for a venue that has been through Checkout before, and so gets no
    second free trial. Tests both ids: _forget_deleted_customer() nulls the
    customer id and the subscription id survives it, so either one is evidence
    of a prior checkout. upgrade() decides the trial on this, and the
    subscription and locked pages word themselves on it, so the two can't
    disagree."""
    return bool(row and (row["stripe_customer_id"] or row["stripe_subscription_id"]))


# Friendly labels for the raw Stripe/DB status values. NEVER render the raw
# value to a landlord: this page used to print "Plan status: active" straight
# from the database. Kept identical across all four apps so the wording can't
# drift.
SUBSCRIPTION_STATUS_LABELS = {
    "trialing": "Free trial",
    "active": "Active",
    "past_due": "Payment overdue",
    "unpaid": "Unpaid",
    "canceled": "Cancelled",
    "incomplete": "Awaiting payment confirmation",
    "incomplete_expired": "Not completed",
    "comp": "Complimentary — no charge",
}


def subscription_summary(status, subscription_id, period_end):
    """The single shape every app's Subscription page renders, so the four
    pages can't drift apart again. Returns status_label / next_date /
    next_amount_pence / is_free.

    next_amount_pence comes from a LIVE Stripe preview rather than the band
    price, because it's the only way a discount shows honestly — a 100%-off
    internal venue would otherwise read identically to a paying one. It also
    picks up a mid-month band change, which the band price alone can't.
    Best-effort by design: a Stripe outage degrades the page to
    status-and-date instead of breaking it, so this must never raise."""
    summary = {
        "status_label": SUBSCRIPTION_STATUS_LABELS.get(status) if status else None,
        "next_date": period_end,
        "next_amount_pence": None,
        "is_free": False,
        "needs_card": False,
    }
    if status == 'comp':
        # A comped venue has no Stripe object to preview; it is free by
        # definition, and must not read like a paying one.
        summary['is_free'] = True
        return summary
    if not subscription_id or not config.STRIPE_SECRET_KEY:
        return summary
    # First: with no card there is no next bill, and Stripe refuses to preview one.
    summary["needs_card"] = cardless.needs_card(stripe, status, subscription_id)
    if summary["needs_card"]:
        return summary
    try:
        preview = stripe.Invoice.create_preview(subscription=subscription_id)
        amount = getattr(preview, "amount_due", None)
    except Exception:
        return summary  # Stripe unreachable / subscription gone — show what we have
    if amount is not None:
        summary["next_amount_pence"] = amount
        summary["is_free"] = amount == 0
    return summary


def cancel_stripe_subscription(subscription_id) -> bool:
    """Best-effort immediate cancel of a Stripe subscription, used when the
    family account is deleted so a removed venue is never left billing.
    Mirrors PricePulse's function of the same name: swallows Stripe errors
    (already cancelled / not found / Stripe down) so the delete always
    proceeds, and no-ops when Stripe isn't configured. Returns True only when
    Stripe confirmed the cancel."""
    if not subscription_id or not config.STRIPE_SECRET_KEY:
        return False
    try:
        stripe.Subscription.cancel(subscription_id)
    except stripe.error.StripeError:
        return False
    return True


def cancel_subscriptions_for_pub(db, pub_id) -> list:
    """Cancel the live Stripe subscription of every venue belonging to this
    pub_id, and return the ids Stripe confirmed. Called from
    /internal/venues/delete BEFORE the rows go: PricePulse's account delete
    only ever cancelled its OWN subscription, so a landlord who also
    subscribed here kept being charged, with the rota_subscription row that
    held the subscription id already deleted — nothing left locally to show
    the charge or cancel it from."""
    rows = db.execute(
        """SELECT s.stripe_subscription_id AS sub_id
             FROM rota_subscription s JOIN venue v ON v.id = s.venue_id
            WHERE v.pub_id = ? AND s.stripe_subscription_id IS NOT NULL""",
        (pub_id,),
    ).fetchall()
    return [r["sub_id"] for r in rows if cancel_stripe_subscription(r["sub_id"])]


def _band_price(band: int) -> str | None:
    """The flat monthly Stripe price id for a band (1-5), or None if unset."""
    if 1 <= band <= len(config.STRIPE_PRICE_ROTA_BANDS):
        return config.STRIPE_PRICE_ROTA_BANDS[band - 1]
    return None


def enforce_band(venue_id: int) -> None:
    """Called whenever the billable staff count changes. Moves the Stripe
    subscription to whichever band now fits — UP when the venue grows, DOWN
    when it shrinks — and emails the owner either way.

    Prorated immediately (proration_behavior='always_invoice', per spec §9.1):
    growing past a band invoices the difference for the rest of the period
    rather than waiting for the next bill; shrinking issues the matching
    credit. This is what pubpulse.co.uk states, so the two must not diverge.

    No-ops when the band is unchanged, and when there's no live Stripe
    subscription yet (still on trial, or Stripe isn't configured). Stripe
    doesn't generate prorations during a trial, so a card-trialing venue
    moves band without any charge."""
    db = get_db()
    sub = get_rota_subscription(db, venue_id)
    if not sub or not sub["stripe_subscription_id"] or not sub["stripe_subscription_item_id"]:
        return
    required = tier_for_count(count_billable_staff(venue_id))
    current = sub["current_tier"] or 1
    if required == current:
        return  # still within band — nothing to do
    new_price = _band_price(required)
    if not new_price:
        # The band has no Stripe Price configured. staff_cap_reached stops the
        # app growing a venue into such a band, so this only happens to a venue
        # that was already there; leave it where it is rather than fail the
        # staff change, and say so in the logs.
        logger.warning(
            "Venue %s needs band %s but STRIPE_PRICE_ROTA_BAND%s is unset; left on band %s",
            venue_id, required, required, current,
        )
        return
    stripe.Subscription.modify(
        sub["stripe_subscription_id"],
        items=[{"id": sub["stripe_subscription_item_id"], "price": new_price, "quantity": 1}],
        proration_behavior="always_invoice",  # bill/credit the difference now
    )
    db.execute("UPDATE rota_subscription SET current_tier = ? WHERE venue_id = ?", (required, venue_id))
    db.commit()
    _notify_band_change(db, venue_id, required, grew=required > current)


def _notify_band_change(db, venue_id: int, new_band: int, grew: bool = True) -> None:
    """Best-effort email to the venue owner (and the subscriber-notify inbox)
    that their band moved — a failed email must never break staff management.
    Bands move in both directions now, and the wording has to be honest about
    which happened and about the proration, since the charge (or credit) lands
    immediately rather than at the next bill."""
    venue = db.execute("SELECT name, pub_id FROM venue WHERE id = ?", (venue_id,)).fetchone()
    if venue is None:
        return
    venue_name = venue["name"] or "your venue"
    max_staff, pence = config.STAFF_TIERS[new_band - 1]
    if grew:
        subject = "Your RotaPulse plan has moved up a band"
        movement = "has grown"
        money = (
            "We've charged the difference for the rest of your current month, pro rata — "
            "from your next bill you'll pay the new price in full."
        )
    else:
        subject = "Your RotaPulse plan has moved down a band"
        movement = "has fallen"
        money = (
            "We've credited you the difference for the rest of your current month, pro rata — "
            "from your next bill you'll pay the new, lower price."
        )
    body = (
        f"Your staff count on {venue_name} {movement}, so RotaPulse has moved you to the band "
        f"for up to {max_staff} staff (£{pence / 100:.2f}/month). {money} You can review it any "
        f"time on your RotaPulse subscription page."
    )
    owner = db.execute(
        "SELECT email FROM person WHERE pub_id = ? AND email IS NOT NULL ORDER BY id LIMIT 1",
        (venue["pub_id"],),
    ).fetchone()
    for to in filter(None, [owner["email"] if owner else None, config.SUBSCRIBER_NOTIFY_EMAIL]):
        try:
            send_email(to, subject, body)
        except Exception:
            pass


def _forget_deleted_customer(db, venue_id: int, exc) -> bool:
    """Recover from a Stripe Customer that was deleted in the Dashboard.

    The stored stripe_customer_id then points at nothing, and BOTH paths that
    use it fail forever: the billing portal 500s, and Checkout 500s too
    because upgrade() passes the dead id — so the venue can neither manage nor
    re-subscribe. Stripe reports this as an InvalidRequestError naming the
    customer, which is definitive rather than transient (unlike an outage or a
    bad key), so it's safe to clear the id and let the next Checkout mint a
    fresh Customer. Returns True if that's what happened.

    Deliberately does NOT touch `plan` — losing the Stripe customer record
    isn't evidence the venue shouldn't have access, and the webhook remains
    the single writer of plan state."""
    if not isinstance(exc, stripe.error.InvalidRequestError):
        return False
    if "no such customer" not in str(exc).lower():
        return False
    db.execute(
        "UPDATE rota_subscription SET stripe_customer_id = NULL WHERE venue_id = ?",
        (venue_id,),
    )
    db.commit()
    return True


@billing_bp.route("/upgrade", methods=["POST"])
@require_permission("app_admin")
def upgrade():
    """Starts Checkout for the band the landlord picked. You can't pick a band
    smaller than your current staff needs — that's what the band-exceeded guard
    would immediately correct anyway."""
    venue = g.venue
    band = request.form.get("band", type=int)
    required = tier_for_count(count_billable_staff(venue["id"]))
    if not band or band < required or band > len(config.STAFF_TIERS):
        abort(400)
    price_id = _band_price(band)
    if not price_id:
        flash(band_contact_message(band), "error")
        return redirect(url_for("billing.subscription"))

    db = get_db()
    existing = get_rota_subscription(db, venue["id"])

    # Guard against starting a SECOND concurrent subscription — a double
    # monthly charge. The subscription page only offers this route to a venue
    # without a live subscription (an active one is sent to change_band
    # instead), but that is a template decision: this is a plain POST target,
    # so a double-click, a back-button re-submit or a stale second tab still
    # reaches it after Checkout has already completed.
    #
    # Deliberately requires a stored stripe_subscription_id as well as an
    # active plan. The harm being prevented is duplicating an EXISTING
    # subscription, so where there is nothing to duplicate there is nothing to
    # block — which is also what keeps _forget_deleted_customer's recovery path
    # open for a venue whose Stripe Customer was deleted in the Dashboard.
    if existing and existing["plan"] == "active" and existing["stripe_subscription_id"]:
        flash("You're already subscribed to RotaPulse — use Change band to move tier.")
        return redirect(url_for("billing.subscription"))

    # Remember the chosen band now; the webhook confirms activation and doesn't
    # touch current_tier. Runs AFTER the guard above, so a blocked re-submit
    # can't quietly rewrite an active subscriber's recorded band while nothing
    # changes at Stripe.
    db.execute("UPDATE rota_subscription SET current_tier = ? WHERE venue_id = ?", (band, venue["id"]))
    db.commit()

    # A venue that has been through Checkout before must NOT be handed another
    # free trial, or cancel-and-re-subscribe yields an endless string of 30-day
    # trials. Mirrors PricePulse's returning_customer guard (see
    # is_returning_customer for why it tests both ids).
    returning_customer = is_returning_customer(existing)
    subscription_data = {"metadata": {"pubpulse_app": "rotapulse"}}
    if not returning_customer:
        # Card-to-start-a-trial: capture a card now and start a Stripe-managed
        # free trial (no charge until it ends). payment_method_collection=
        # "always" forces card entry despite the trial; the subscription lands
        # in status 'trialing', which the webhook already treats as active.
        subscription_data["trial_period_days"] = config.ROTAPULSE_TRIAL_DAYS

    session_kwargs = {
        "mode": "subscription",
        "line_items": [{"price": price_id, "quantity": 1}],
        "success_url": url_for("billing.success", _external=True) + "?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": url_for("billing.cancelled", _external=True),
        "client_reference_id": str(venue["id"]),
        # Tag the session + subscription with which app it's for. The whole
        # family shares ONE Stripe account, so every webhook endpoint receives
        # every checkout.session.completed event — each app's webhook uses this
        # tag to ignore events that aren't its own (see stripe_webhook).
        "metadata": {"pubpulse_app": "rotapulse"},
        # Built above: carries trial_period_days only for a first-time customer.
        "subscription_data": subscription_data,
        "payment_method_collection": "always",
        # VAT. Stripe Tax is on with a UK registration, and prices are
        # tax-exclusive (Tax settings -> "Include tax in prices" = No), so VAT is
        # added on top at checkout — matching the "+ VAT" prices on pubpulse.co.uk.
        # automatic_tax needs a customer location to pick a jurisdiction, which is
        # why the billing address is required. tax_id_collection lets a
        # VAT-registered pub enter its own number so its invoice is reclaimable.
        "automatic_tax": {"enabled": True},
        "billing_address_collection": "required",
        "tax_id_collection": {"enabled": True},
    }
    if not returning_customer and no_card_trial(venue["pub_id"]):
        cardless.without_card(session_kwargs)
    if existing and existing["stripe_customer_id"]:
        # A returning customer gets no trial, so Checkout charges at once —
        # tag the Customer BEFORE that invoice exists, or Rewardful records no
        # commission on it. A no-op for a pub that wasn't referred, and it
        # never raises, so it can't stand between the landlord and Checkout.
        apply_referral_metadata(venue["pub_id"], existing["stripe_customer_id"])
        session_kwargs["customer"] = existing["stripe_customer_id"]
        # With an existing Customer, Checkout ignores the address collected
        # on the page unless customer_update.address is 'auto' — without
        # this it would fall back to the Customer's stored address (or none)
        # and could calculate no VAT at all.
        session_kwargs["customer_update"] = {"address": "auto", "name": "auto"}
    else:
        landlord_email = session.get("landlord_email")
        if landlord_email:
            session_kwargs["customer_email"] = landlord_email

    try:
        checkout_session = stripe.checkout.Session.create(**session_kwargs)
    except stripe.error.StripeError as exc:
        if _forget_deleted_customer(db, venue["id"], exc):
            flash("We've refreshed your billing record — please try subscribing again.", "error")
        else:
            flash("Sorry — we couldn't start checkout just now. Please try again shortly.", "error")
        return redirect(url_for("billing.subscription"))
    return redirect(checkout_session.url, code=303)


@billing_bp.route("/change-band", methods=["POST"])
@require_permission("app_admin")
def change_band():
    """Manually move an ACTIVE subscription to a different band, prorated
    immediately (same behaviour as the automatic move in enforce_band). You
    can't drop below the band your current staff count needs — enforce_band
    would only move you straight back up on the next staff change anyway."""
    venue = g.venue
    band = request.form.get("band", type=int)
    db = get_db()
    sub = get_rota_subscription(db, venue["id"])
    if not sub or not sub["stripe_subscription_id"] or not sub["stripe_subscription_item_id"]:
        flash("There's no active subscription to change yet.", "error")
        return redirect(url_for("billing.subscription"))
    required = tier_for_count(count_billable_staff(venue["id"]))
    if not band or band < required or band > len(config.STAFF_TIERS):
        flash(f"You have too many staff for that band — the minimum is band {required}.", "error")
        return redirect(url_for("billing.subscription"))
    new_price = _band_price(band)
    if not new_price:
        flash(band_contact_message(band), "error")
        return redirect(url_for("billing.subscription"))
    try:
        stripe.Subscription.modify(
            sub["stripe_subscription_id"],
            items=[{"id": sub["stripe_subscription_item_id"], "price": new_price, "quantity": 1}],
            proration_behavior="always_invoice",
        )
    except stripe.error.StripeError:
        logger.exception("change_band: Stripe refused the change for venue %s", venue["id"])
        flash("We couldn't change your band just now. Please try again, or contact us if it keeps happening.", "error")
        return redirect(url_for("billing.subscription"))
    db.execute("UPDATE rota_subscription SET current_tier = ? WHERE venue_id = ?", (band, venue["id"]))
    db.commit()
    flash("Band updated — we've settled the difference for the rest of this month pro rata.")
    return redirect(url_for("billing.subscription"))


def _activate_from_checkout(db, venue_id, customer_id, subscription_id):
    """Records a completed Checkout Session as a live subscription: flips the
    venue to plan='active', stores the Stripe ids, the real status and the
    renewal date, pushes the new state to the Hub, and tags the Stripe
    Customer with the pub's affiliate referral (apply_referral_metadata).

    Shared by the Stripe webhook and the /billing/success return page so the
    two can't drift. Idempotent by construction — the same UPDATE with the
    same values whichever path runs first, so the second is a no-op in effect.
    The confirmation emails deliberately stay in the webhook: that fires once
    per subscription even if the customer closes the tab, whereas this runs on
    every visit to the return page.

    Deliberately does NOT swallow a Stripe error. The webhook must fail loudly
    so Stripe retries, and writing plan='active' without the subscription ITEM
    id would leave change_band with nothing to modify — an active subscriber
    who can never move band. The return page catches it instead and leaves the
    webhook to it. The referral tag is the one exception: it runs last, after
    the commit, and swallows its own failures — an affiliate tag that didn't
    stick is no reason for Stripe to retry an activation that worked.
    """
    subscription_item_id = None
    period_end = None
    # Real status ('trialing' for a fresh card-trial, 'active' when paying) —
    # plan='active' is what the gate reads, but keep the stored status honest
    # for display and the Hub badge.
    sub_status = "active"
    if subscription_id:
        stripe_sub = stripe.Subscription.retrieve(subscription_id)
        items = getattr(stripe_sub, "items", None)
        data = getattr(items, "data", None) if items else None
        if data:
            subscription_item_id = getattr(data[0], "id", None)
        # Same retrieve call that fetched subscription_item_id — no extra API
        # call needed to also grab the renewal date + status off the same object.
        period_end = _period_end_iso(stripe_sub)
        sub_status = getattr(stripe_sub, "status", None) or "active"
        # A Checkout Session stays "complete" for ever, so its return URL can
        # be replayed, and its webhook retried, long after the subscription it
        # started was cancelled. Only a subscription that is running NOW
        # activates anything: this used to write the paid plan regardless,
        # which let a cancelled subscriber switch themselves back on for free
        # by revisiting the link (found 2026-10-07).
        if sub_status not in ("active", "trialing"):
            return

    db.execute(
        """UPDATE rota_subscription
           SET plan = 'active', stripe_customer_id = ?, stripe_subscription_id = ?,
               stripe_subscription_item_id = ?, subscription_status = ?,
               current_period_end = ?
           WHERE venue_id = ?""",
        (customer_id, subscription_id, subscription_item_id, sub_status, period_end, venue_id),
    )
    db.commit()
    _push_entitlement(db, venue_id)
    # Checkout created this Customer, so this is the first moment it can be
    # tagged for Rewardful. A new customer is on a card-trial, so the only
    # invoice so far is £0 and nothing commissionable has been missed (a
    # returning customer reusing its Customer was already tagged in upgrade(),
    # so this finds the tag and writes nothing).
    # Keyed by the venue's pub_id — the family account PricePulse stores the
    # referral against — not by the venue id; a venue without one is skipped.
    venue = db.execute("SELECT pub_id FROM venue WHERE id = ?", (venue_id,)).fetchone()
    apply_referral_metadata(venue["pub_id"] if venue else None, customer_id)


def _reconcile_checkout_session(venue_id, session_id):
    """Activates the subscription straight from the Checkout Session Stripe
    names on the return URL, for when the customer's browser gets back before
    Stripe's webhook does.

    Every check here is load-bearing:
      * `session_id` arrives in the customer's own URL bar, so it is untrusted.
        The session is re-fetched from Stripe and its client_reference_id must
        name THIS venue. That check is what binds the two together — this
        blueprint's venue comes from the URL slug rather than from a login, so
        it is the only thing standing between a pasted session id and someone
        else's payment.
      * the family shares one Stripe account, so the session may belong to a
        sibling app — the same pubpulse_app tag the webhook filters on.
      * an 'open' session is one the customer abandoned; it is not a payment
        and must not grant access. Only a complete session counts, whether it
        was paid or is a card-backed trial with nothing due yet
        ('no_payment_required').

    Anything unexpected just returns and leaves the webhook to do its job —
    this is a shortcut for the customer sitting in front of the screen, never
    the authority on what was bought.
    """
    if not session_id or current_venue_plan(venue_id) == "active":
        return
    try:
        checkout = stripe.checkout.Session.retrieve(session_id)
    except stripe.error.StripeError:
        return
    md = getattr(checkout, "metadata", None)
    if getattr(md, "pubpulse_app", None) != "rotapulse":
        return
    if str(getattr(checkout, "client_reference_id", None) or "") != str(venue_id):
        return
    if getattr(checkout, "status", None) != "complete":
        return
    if getattr(checkout, "payment_status", None) not in ("paid", "no_payment_required"):
        return
    try:
        _activate_from_checkout(
            get_db(), venue_id,
            getattr(checkout, "customer", None),
            getattr(checkout, "subscription", None),
        )
    except stripe.error.StripeError:
        # The retrieve inside the helper failed, so nothing was written. The
        # webhook still owes us this subscription; show the pending state.
        return


@billing_bp.route("/success")
def success():
    """Where Stripe returns the landlord after Checkout.

    This page used to announce "you're subscribed" unconditionally, on the
    strength of nothing but the landlord having arrived here — it never looked
    at the session_id Stripe puts on the return URL, and plan only ever flipped
    in the webhook. That webhook is server-to-server: it can be delayed,
    retried, or (as has happened in this family) pointed at the wrong URL
    entirely, and while it is outstanding the landlord has handed over a card
    and register_venue_gate still shows them the locked screen. That reads as a
    payment that failed, and the natural response to it is to pay again.

    So: verify the Checkout Session Stripe named on the way in, record the
    subscription here too if the webhook hasn't landed yet, and then say only
    what current_venue_plan — the same gate that locks the app — agrees with.
    """
    venue = g.venue
    session_id = request.args.get("session_id")
    _reconcile_checkout_session(venue["id"], session_id)
    return render_template(
        "billing/success.html",
        venue=venue,
        confirmed=current_venue_plan(venue["id"]) == "active",
        sub=get_rota_subscription(get_db(), venue["id"]),
        session_id=session_id,
    )


@billing_bp.route("/cancelled")
def cancelled():
    return render_template("billing/cancelled.html", venue=g.venue)


@billing_bp.route("/subscription")
@require_permission("app_admin")
def subscription():
    venue = g.venue
    sub = get_rota_subscription(get_db(), venue["id"])
    staff_count = count_billable_staff(venue["id"])
    bands = [
        {"n": i + 1, "max": config.STAFF_TIERS[i][0], "price": config.STAFF_TIERS[i][1] / 100,
         "available": bool(_band_price(i + 1))}
        for i in range(len(config.STAFF_TIERS))
    ]
    required_band = tier_for_count(staff_count)
    return render_template(
        "billing/subscription.html",
        venue=venue,
        sub=sub,
        plan=current_venue_plan(venue["id"]),
        summary=subscription_summary(
            sub["subscription_status"] if sub else None,
            sub["stripe_subscription_id"] if sub else None,
            sub["current_period_end"] if sub else None,
        ),
        staff_count=staff_count,
        required_band=required_band,
        # Whether the band this venue needs can actually be bought online. If
        # not, the page says "contact us" instead of offering a button.
        required_band_available=bool(_band_price(required_band)),
        current_band=(sub["current_tier"] if sub else None),
        bands=bands,
        max_staff=config.MAX_BILLABLE_STAFF,
        poa_email=config.POA_CONTACT_EMAIL,
        # Not the id alone: it is kept after a cancellation, which left a
        # cancelled venue looking at "Change band" (a 500) with no way to
        # subscribe again -- the "cancelled venue still looks subscribed"
        # report. Same test as the second-subscription guard in upgrade().
        active=has_live_subscription(sub),
        # Billing works as soon as band 1 has a price. Requiring EVERY band
        # meant one unconfigured band (band 5, Nov 2026) switched subscribing
        # off for every venue; an unpriced band is now shown as "contact us".
        stripe_configured=bool(_band_price(1)),
        # A returning customer is charged at Checkout with no trial, so the
        # page mustn't offer them one.
        returning_customer=is_returning_customer(sub),
    )


@billing_bp.route("/manage", methods=["POST"])
@require_permission("app_admin")
def manage():
    venue = g.venue
    db = get_db()
    sub = get_rota_subscription(db, venue["id"])
    if not sub or not sub["stripe_customer_id"]:
        flash("There's no subscription to manage yet — subscribe below first.", "error")
        return redirect(url_for("billing.subscription"))
    try:
        portal_session = stripe.billing_portal.Session.create(
            customer=sub["stripe_customer_id"],
            return_url=url_for("billing.subscription", _external=True),
            **cardless.add_card_flow(request.form, url_for("billing.subscription", _external=True)),
        )
    except stripe.error.StripeError as exc:
        if _forget_deleted_customer(db, venue["id"], exc):
            flash("That billing record no longer exists at Stripe — please subscribe again.", "error")
        else:
            flash("Sorry — we couldn't open the billing portal just now. Please try again shortly.", "error")
        return redirect(url_for("billing.subscription"))
    return redirect(portal_session.url, code=303)


def register_webhook(app):
    """Registered directly on the app, not on billing_bp — Stripe calls one
    fixed URL, no /v/<slug> prefix. CSRF-exempt (see app/__init__.py) — no
    session, no CSRF token, authenticity comes from the signature."""

    @app.route("/billing/webhook", methods=["POST"])
    def stripe_webhook():
        payload = request.get_data()
        sig_header = request.headers.get("Stripe-Signature", "")
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, config.STRIPE_WEBHOOK_SECRET)
        except (ValueError, stripe.error.SignatureVerificationError):
            abort(400)

        db = get_db()
        if event["type"] == "checkout.session.completed":
            checkout = event["data"]["object"]
            # Shared Stripe account: this event is broadcast to every sibling
            # app's webhook. Only act on it if it's tagged as ours — otherwise a
            # sibling's checkout would also (wrongly) fire RotaPulse.
            md = getattr(checkout, "metadata", None)
            if getattr(md, "pubpulse_app", None) != "rotapulse":
                return "", 200
            venue_id = getattr(checkout, "client_reference_id", None)
            if venue_id:
                # Exactly the write the /billing/success return page performs,
                # shared so the two paths can't disagree about what a completed
                # checkout means. Whichever gets here first wins; the other is
                # the same UPDATE with the same values.
                _activate_from_checkout(
                    db, venue_id,
                    getattr(checkout, "customer", None),
                    getattr(checkout, "subscription", None),
                )

                venue = db.execute("SELECT name FROM venue WHERE id = ?", (venue_id,)).fetchone()
                venue_name = venue["name"] if venue else "your venue"
                customer_details = getattr(checkout, "customer_details", None)
                payer_email = getattr(customer_details, "email", None) or getattr(checkout, "customer_email", None)
                if payer_email:
                    send_email(
                        payer_email,
                        "Your RotaPulse subscription is confirmed",
                        f"Thanks — {venue_name} is now on a paid RotaPulse subscription.\n\n"
                        "You can manage your plan, payment details and invoices any time from "
                        "your subscription page in RotaPulse.",
                    )
                if config.SUBSCRIBER_NOTIFY_EMAIL:
                    send_email(
                        config.SUBSCRIBER_NOTIFY_EMAIL,
                        f"New RotaPulse subscription: {venue_name}",
                        f"Venue: {venue_name}\nPayer email: {payer_email or '(not available)'}\nPlan: active (paid)",
                    )

        elif event["type"] in ("customer.subscription.updated", "customer.subscription.deleted"):
            sub = event["data"]["object"]
            status = getattr(sub, "status", None)
            active = status in ("active", "trialing")
            # current_period_end is already directly on this event object —
            # no extra Stripe API call needed here, unlike checkout.session.completed.
            period_end = _period_end_iso(sub)
            existing = db.execute(
                "SELECT venue_id FROM rota_subscription WHERE stripe_subscription_id = ?", (sub.id,)
            ).fetchone()
            db.execute(
                """UPDATE rota_subscription SET plan = ?, subscription_status = ?, current_period_end = ?
                   WHERE stripe_subscription_id = ?""",
                ("active" if active else "inactive", status, period_end, sub.id),
            )
            db.commit()
            if existing is not None:
                _push_entitlement(db, existing["venue_id"])

        return "", 200

    return stripe_webhook


def set_comp(db, venue_id, grant):
    """Grant or revoke a complimentary subscription: full access with no
    Stripe object behind it. Shared by the support picker's Comp button
    (family_admin.comp) and PricePulse's all-apps button
    (internal.venues_comp), so the two can't drift. Returns False when the
    venue has no subscription row.

    Revoking over a real Stripe subscription drops only the comp marker: its
    webhook owns the plan, and revoking a comp must not cancel paid access.
    The band machinery is untouched: enforce_band() no-ops without a
    stripe_subscription_id, so a comped venue's staff count can change freely."""
    sub = db.execute(
        "SELECT stripe_subscription_id FROM rota_subscription WHERE venue_id = ?",
        (venue_id,),
    ).fetchone()
    if sub is None:
        return False
    if grant:
        db.execute(
            "UPDATE rota_subscription SET plan = 'active', subscription_status = 'comp' "
            "WHERE venue_id = ?",
            (venue_id,),
        )
    elif sub["stripe_subscription_id"]:
        db.execute(
            "UPDATE rota_subscription SET subscription_status = NULL WHERE venue_id = ?",
            (venue_id,),
        )
    else:
        db.execute(
            "UPDATE rota_subscription SET plan = 'inactive', subscription_status = NULL "
            "WHERE venue_id = ?",
            (venue_id,),
        )
    db.commit()
    _push_entitlement(db, venue_id)
    return True
