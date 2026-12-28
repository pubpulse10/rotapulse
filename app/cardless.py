"""
Free trials with no card, for pubs a Brewery Partner introduced
(pubpulse-hub docs/decisions.md D50, docs/referral-system-plan.md stage 2).

Everyone else gives a card to start a trial, as before. The Hub knows who was
introduced by a brewery, so the app asks it; any doubt (the Hub is down, no
shared secret) means "ask for a card".

With no card by day 30 Stripe cancels the subscription, the app's own webhook
handles that like any other cancellation, and the app locks. Nothing is
charged. "cancel" has to be asked for: otherwise Stripe raises an invoice
nobody can pay, and the app tells the pub its payment failed.

This file is the same in pricepulse, taskpulse, rotapulse, DiaryPulse,
barpulse, hrpulse and perkpulse. Change one, change all seven.
"""

import logging

import requests
from flask import g, has_request_context

logger = logging.getLogger(__name__)


def ask_hub(pub_id, hub_url, secret):
    """True only when the Hub says this pub may start a trial without a card."""
    if not (pub_id and secret):
        return False
    try:
        resp = requests.get(
            f"{hub_url}/internal/pubs/{int(pub_id)}/cardless-trial",
            headers={"Authorization": f"Bearer {secret}"}, timeout=3)
        return resp.status_code == 200 and resp.json().get("cardless_trial") is True
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Couldn't ask the Hub about a no-card trial for pub %s: %s", pub_id, exc)
        return False


def allowed(pub_id, hub_url, secret):
    """ask_hub(), asked once per request: a page can mention the card twice."""
    if not has_request_context():
        return ask_hub(pub_id, hub_url, secret)
    seen = g.setdefault("_cardless_trial", {})
    if pub_id not in seen:
        seen[pub_id] = ask_hub(pub_id, hub_url, secret)
    return seen[pub_id]


def without_card(session_kwargs):
    """Turn a Checkout Session that starts a trial into one that asks for no card."""
    session_kwargs["payment_method_collection"] = "if_required"
    session_kwargs["subscription_data"]["trial_settings"] = {
        "end_behavior": {"missing_payment_method": "cancel"}}


def needs_card(stripe, status, subscription_id):
    """True for a trial that will stop at its end because no card is on file.

    Looks where Stripe looks at the end of a trial: the defaults on the
    subscription and on its customer. Never raises; if Stripe can't be read
    the page says what it always said. A trial the pub has already cancelled
    is not waiting for a card.
    """
    if status != "trialing" or not subscription_id:
        return False
    try:
        sub = stripe.Subscription.retrieve(subscription_id, expand=["customer"])
        if getattr(sub, "cancel_at_period_end", False) or getattr(sub, "cancel_at", None):
            return False
        customer = sub.customer
        return not (sub.default_payment_method
                    or getattr(sub, "default_source", None)
                    or customer.invoice_settings.default_payment_method
                    or getattr(customer, "default_source", None))
    except Exception:  # noqa: BLE001 - see docstring
        return False


def add_card_flow(form, return_url):
    """Extra billing-portal arguments for the "Add a card" button: straight to
    Stripe's add-a-card page, which makes the new card the customer's default,
    then back here. Nothing extra for the ordinary "Manage billing" button."""
    if form.get("add_card") != "1":
        return {}
    return {"flow_data": {
        "type": "payment_method_update",
        "after_completion": {"type": "redirect", "redirect": {"return_url": return_url}}}}
