"""
Free trials with no card for pubs a Brewery Partner introduced (app/cardless.py;
pubpulse-hub D50). The checks are the same in all seven apps; only `site` below
knows how this app is laid out. No network: Stripe and the Hub are faked.
"""

from types import SimpleNamespace

import pytest
import requests
import stripe as real_stripe

from app import billing, cardless
from app.db import get_db
from tests.conftest import login_as_pub

REAL_ASK_HUB = cardless.ask_hub        # conftest.py answers "no" for every test


def _obj(**values):
    return real_stripe.StripeObject.construct_from(values, "k")


@pytest.fixture
def fake_stripe(monkeypatch):
    """Stripe as this app calls it; `sent` keeps what it was asked for."""
    sent = {}
    state = {"card": None, "cancel_at_period_end": False}

    def subscription(sid, **kwargs):
        return _obj(id=sid, status="trialing", default_payment_method=None,
                    cancel_at_period_end=state["cancel_at_period_end"],
                    customer=_obj(id="cus_1", invoice_settings=_obj(
                        default_payment_method=state["card"])))

    def preview(**kwargs):
        if not state["card"] and not state["cancel_at_period_end"]:
            # What Stripe really does for a trial that will stop with no card.
            raise real_stripe.error.InvalidRequestError("will cancel at the end of the trial", None)
        return _obj(amount_due=1200)

    def session(kind):
        return lambda **kw: sent.update({kind: kw}) or SimpleNamespace(url="https://stripe.example/x")

    monkeypatch.setattr(billing, "stripe", SimpleNamespace(
        api_key=None, error=real_stripe.error,
        Subscription=SimpleNamespace(retrieve=subscription),
        Invoice=SimpleNamespace(create_preview=preview),
        checkout=SimpleNamespace(Session=SimpleNamespace(create=session("checkout"))),
        billing_portal=SimpleNamespace(Session=SimpleNamespace(create=session("portal")))))
    return SimpleNamespace(sent=sent, state=state)


def _site(client, pub_id, set_, offer, checkout, checkout_data, subscription, manage, fake_stripe):
    def post_checkout():
        fake_stripe.sent.clear()
        assert client.post(checkout, data=checkout_data).status_code == 303
        return fake_stripe.sent["checkout"]

    def post_manage(data):
        assert client.post(manage, data=data).status_code == 303

    def get(url):
        return " ".join(client.get(url).get_data(as_text=True).split())

    return SimpleNamespace(pub_id=pub_id, set=set_, checkout=post_checkout, manage=post_manage,
                           offer=lambda: get(offer), subscription=lambda: get(subscription),
                           success=lambda: get(manage.rsplit("/", 1)[0] + "/success"))


@pytest.fixture
def site(app, client, venue, fake_stripe, monkeypatch):
    monkeypatch.setattr(billing.config, "STRIPE_SECRET_KEY", "x")
    monkeypatch.setattr(billing.config, "STRIPE_PRICE_ROTA_BANDS", ["b1", "b2", "b3", "b4", "b5"])
    monkeypatch.setattr(billing, "apply_referral_metadata", lambda *a: None)

    def set_(**cols):
        with app.app_context():
            conn = get_db()
            conn.execute(f"UPDATE rota_subscription SET {', '.join(f'{k} = ?' for k in cols)} WHERE venue_id = ?",
                         (*cols.values(), venue["id"]))
            conn.commit()

    set_(plan="inactive", stripe_customer_id=None, stripe_subscription_id=None)
    login_as_pub(client, venue["pub_id"])
    base = f"/v/{venue['slug']}/billing"
    return _site(client, venue["pub_id"], set_, f"{base}/subscription", f"{base}/upgrade", {"band": 1},
                 f"{base}/subscription", f"{base}/manage", fake_stripe)


def _from_brewery(monkeypatch):
    asked = []
    monkeypatch.setattr(cardless, "ask_hub", lambda pub_id, *a: asked.append(pub_id) or True)
    return asked


def test_a_brewery_pub_is_offered_and_given_a_trial_with_no_card(site, monkeypatch):
    asked = _from_brewery(monkeypatch)
    page = site.offer()
    assert "No card needed" in page and "add a card" not in page.lower().replace("’", "'")
    kw = site.checkout()
    assert kw["payment_method_collection"] == "if_required"
    assert kw["subscription_data"]["trial_period_days"] == 30
    assert kw["subscription_data"]["trial_settings"] == {
        "end_behavior": {"missing_payment_method": "cancel"}}
    assert set(asked) == {site.pub_id}


def test_everyone_else_still_gives_a_card(site):
    page = site.offer()
    assert "No card needed" not in page and "add a card" in page.lower()
    kw = site.checkout()
    assert kw["payment_method_collection"] == "always"
    assert "trial_settings" not in kw["subscription_data"]


def test_a_returning_brewery_pub_gets_no_second_trial(site, monkeypatch):
    _from_brewery(monkeypatch)
    site.set(plan="inactive", stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
             subscription_status="canceled")
    assert "No card needed" not in site.offer()
    kw = site.checkout()
    assert kw["payment_method_collection"] == "always"
    assert "trial_period_days" not in kw["subscription_data"]


def _on_trial(site):
    site.set(plan="active", stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
             subscription_status="trialing", current_period_end="2027-01-20")


def test_a_trial_with_no_card_says_so_and_goes_straight_to_adding_one(site, fake_stripe):
    _on_trial(site)
    page = site.subscription()
    assert "Your free trial ends on 20 January 2027" in page and "Add a card" in page
    assert "£12.00" not in page
    site.manage({"add_card": "1"})
    flow = fake_stripe.sent["portal"]["flow_data"]
    assert flow["type"] == "payment_method_update"
    assert flow["after_completion"]["redirect"]["return_url"] == fake_stripe.sent["portal"]["return_url"]


def test_once_a_card_is_added_the_page_is_back_to_normal(site, fake_stripe):
    _on_trial(site)
    fake_stripe.state["card"] = "pm_1"
    page = site.subscription()
    assert "£12.00" in page and "Your free trial ends" not in page
    site.manage({})
    assert "flow_data" not in fake_stripe.sent["portal"]


def test_a_trial_already_cancelled_is_not_asked_for_a_card(site, fake_stripe):
    _on_trial(site)
    fake_stripe.state["cancel_at_period_end"] = True
    assert "Your free trial ends" not in site.subscription()


def test_starting_a_trial_says_so_rather_than_subscribed(site, monkeypatch):
    _from_brewery(monkeypatch)
    _on_trial(site)
    page = site.success()
    assert "Your free trial has started" in page and "20 Jan" in page
    assert "add a card" in page.lower()
    site.set(subscription_status="active")
    assert "Your free trial has started" not in site.success()


def test_a_trial_with_a_card_is_told_when_it_will_be_charged(site):
    _on_trial(site)
    page = site.success()
    assert "You won't be charged before then" in page and "add a card" not in page.lower()


@pytest.mark.parametrize("status, body, expected", [
    (200, {"cardless_trial": True}, True), (200, {"cardless_trial": False}, False),
    (200, {}, False), (200, [], False), (401, {"cardless_trial": True}, False),
])
def test_only_a_clear_yes_from_the_hub_counts(monkeypatch, status, body, expected):
    monkeypatch.setattr(requests, "get", lambda *a, **k: SimpleNamespace(
        status_code=status, json=lambda: body))
    assert REAL_ASK_HUB(9, "https://hub.example", "secret") is expected


def test_the_hub_being_down_means_ask_for_a_card(monkeypatch):
    def down(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests, "get", down)
    assert REAL_ASK_HUB(9, "https://hub.example", "secret") is False
    assert REAL_ASK_HUB(9, "https://hub.example", None) is False
