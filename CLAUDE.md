# CLAUDE.md — RotaPulse (PubPulse app family)

> **Where the code lives:** Code lives at `C:\Users\steve\Code\rotapulse` on Steve's laptop, not in OneDrive. GitHub is the only other copy.

RotaPulse is the staff rota, attendance and labour-cost app in the PubPulse family. `README.md` has the stack,
local setup and architecture notes; this file holds the invariants and dated decisions that have to survive
between sessions. It was started on 10 September 2026 for the Rewardful decision below. Add to it rather than
re-deciding something already recorded here.

## Invariants — do not break these

- **`/healthz` is Render's Health Check Path, and it must stay cheap, public and honest
  (29 September 2026).** `GET /healthz` returns 200 `{"status": "ok"}` when
  `db.storage_is_reachable()` can open the database on the persistent disk (read-write, never
  create — `mode=rw`), read `sqlite_master`, and write to `data/`; otherwise 503
  `{"status": "unavailable"}`. The `rotapulse` service in Render has Health Check Path `/healthz`, so an
  instance that loses its disk is taken out of rotation and restarted instead of serving errors
  until someone notices. It is **not** `/health`: that one answers "which commit is live" and is 200
  whatever the disk is doing, so pointing Render at it would detect nothing. Rules: no auth or
  session; no body beyond the status word (no paths, error text or config); no schema, row or
  third-party checks (Brevo, Stripe, R2, the Hub) — Render polls every few seconds, and a sibling
  being down must never restart this app. Never `sqlite3.connect()` the real path without `mode=rw`
  here: a missing file would be created empty and the check would pass. Because a set Health Check
  Path also gates deploys, a change that breaks `/healthz` fails the deploy and Render keeps the
  previous one. Same endpoint and helper in pubpulse-hub, PricePulse, RotaPulse, TaskPulse and DiaryPulse —
  change one, change all. Tripwire: `tests/test_health.py`.

- **`create_app()` calls `db.init_schema()`, and must keep doing so.** That call is the only thing that makes
  a migration reach the live database. Every migration lives in `init_schema()` (`CREATE TABLE IF NOT EXISTS`
  + `_add_column_if_missing`), it is additive-only and idempotent, and nothing else in the running app runs
  it — not `wsgi.py`, not the Dockerfile, not `docker-entrypoint.sh`. Before 16 September 2026 it was absent,
  so three steps of leave work shipped to production with the code present and the columns missing.
  `/health` cannot catch that: it reports `RENDER_GIT_COMMIT`, an environment variable, so it confirms the
  deploy while the schema stays behind. `tests/test_schema_bootstrap.py` is the tripwire. TaskPulse still has
  this gap; pubpulse-hub and pricepulse do not.

- **`app_admin` belongs to the venue owner, and nothing outside `venues.setup()` may create or
  destroy it.** It is not a grant somebody made: it follows from owning the PubPulse account,
  and `setup()` writes `app_admin` + `rota_admin` once. `app/internal.py`'s Hub push must never
  write it, never delete it, and must never rewrite the owner's own person row
  (their `person.pub_id` is set; a staff person's never is). The reverse holds too: **a Hub
  person must never resolve to the owner's row.** `rota_auth`'s Hub-session lookup carries
  `AND person.pub_id IS NULL`, and a push that finds its Hub id on an owner's row takes it off
  and gives the person a row of their own (4 October 2026). `rota_auth` rebuilds the
  pair whenever a session that resolved to the owner by `pub_id` turns out to be missing
  `app_admin`, so a venue that has already lost it repairs itself on the next page view.
  Losing it is nearly silent — rota_admin still runs the whole day-to-day app, so all the owner
  sees is Settings gone from the menu and the pay-rate field gone from a staff record
  (25 September 2026).

- **No-card trials** (`app/cardless.py`, Hub D50, 28 December 2026): a pub a Brewery Partner
  introduced starts its first trial without a card. The Hub decides, asked at Checkout; any doubt
  means a card is needed. With no card at the end Stripe cancels and the app locks, nothing
  charged. `cardless.py` is the same file in all seven billed apps: change one, change all. Tests
  never reach the Hub (`tests/conftest.py`).
- **Affiliate attribution (Rewardful) rides on Stripe Customer `metadata.referral`, never on
  `client_reference_id`.** Here `client_reference_id` carries the venue id, and the webhook and the
  `/billing/success` reconcile both depend on it. The referral lives in PricePulse, the family's identity store.
  `billing.apply_referral_metadata` reads it from `GET {PRICEPULSE_INTERNAL_URL}/internal/pubs/<pub_id>/referral`,
  keyed by the venue's `pub_id` (never the venue id), and writes the affiliate's **link token**, falling back to
  the referral id only if no token was captured. It tags a new Customer after Checkout (`_activate_from_checkout`)
  and a returning one BEFORE `checkout.Session.create`, because a returning customer gets no trial and is charged
  at once. It never overwrites a `referral` already on the Customer, and doesn't warn when that differs from ours:
  Rewardful always rewrites it to its own UUID. It never raises, so a failed lookup or Stripe call is logged and
  activation carries on. Read Stripe objects with attribute access, never `.get()`. In tests, `tests/conftest.py`
  stubs the PricePulse lookup for every test so none can reach the real one.

- **Pay is for the Owner and Managers only, and Staff get no pay figure from any route
  (9 November 2026).** Hourly rates, per-staff costs, the day-cost ticker on the rota grid,
  the cost dashboard, payroll and its exports are all behind
  `require_permission("app_admin", "rota_admin")` in the route itself; hiding a link is never
  the gate. Staff routes (`staff_portal.py`, `media.avatar`) may load the person's own
  `rota_staff_detail` row but must never render a rate or cost, and no staff page carries a £
  sign at all. Tripwire: `tests/test_staff_never_sees_pay.py`, which walks the WHOLE URL map
  (GET and POST, both login paths) as Staff and fails on any planted pay figure, and fails
  loudly if a new route argument appears that it doesn't know how to fill. A new route is
  covered automatically; don't exempt one to make it pass.

## The sales demo ("The Pulse & Profit")

A rep's demo is this same code deployed a second time, in its own Render workspace, with
`DEMO_MODE=1` (`app/demo.py`, `app/demo_data.py`). Brief: `docs/demo-pub-brief.md` in `pubpulse-hub`. Off, it does nothing.

- **Never set `DEMO_MODE` in live, and never give the demo a live key or address.** It refuses to
  start with one. The keys that matter most are the Litestream/R2 ones: with those, an empty demo
  disk would restore live data and then stream demo data over the live backups.
- The demo pub is **never** created in live, and live data is **never** copied into the demo.
- Everything in it is invented and comes from `app/demo_pub.json`. The original is in
  `pubpulse-hub`; every other repo has an identical copy, checked by `tests/test_demo.py`.
- **For every feature, ask: does the demo need data for this?** If so, add it to
  `app/demo_data.py`. Does it send, charge, invite or touch an account? Add its route to
  `BLOCKED` there. A new external service needs its key prefix in `demo.FORBIDDEN_PREFIXES`.
- The `Demo` GitHub workflow checks on every push that the demo still loads, and updates it
  overnight if the app changed.
- Two demo-only doors: `/demo/sign-in` for the owner (`demo.add_owner_sign_in`, checked by the demo
  PricePulse, as the Hub does; live has only the shared cookie, which Render's own addresses
  can't share), and the "See it as ..." button in `app/demo_data.py`, which switches to the member of staff who starts
  latest today so the rep can clock in. Neither route exists in live.

## Decisions

### 2026-12-29 — The sales demo ("The Pulse & Profit")

The why and the shared rules are Hub D56. RotaPulse's part: 13 past weeks, this week and two
ahead, dated from today, all from `app/demo_pub.json`. Last week's clock-ins are exact so the
dashboard gives the brief's 32.3%; earlier ones vary by a few minutes. The last week is left
un-notified so the rep has something to press. On staff pages the browser's location is answered
with the pub's own, so clocking in confirms anywhere and the tablet never asks.

### 2026-12-10 — HR-Pulse link, Phase 1 (RotaPulse's half)

The brief and the FIXED API contract are in hrpulse `docs/rotapulse-link-brief.md` (section 11).
HR-Pulse drives the link (its wizard, its reconcile); RotaPulse answers and shows. A standalone
venue works exactly as before: every linked behaviour checks `venue_settings.hrpulse_linked`.

- **Stored:** `venue_settings.hrpulse_linked / _available / _linking / _company_id / _link_error /
  _synced_at / _link_url` (what HR-Pulse last told us), `venue_membership.hr_link_status`
  (NULL = not placed yet, `both`, `rota_only`) and `.hrpulse_person_id` (kept when unlinked, so
  relinking is quick), `hrpulse_link_apply` (plan_id → stored response, the idempotency key) and
  `hrpulse_link_change` (every value linking overwrote). `delete_venue_by_pub_id` clears both tables.
- **Endpoints** (`app/internal.py`, bearer `INTERNAL_API_SECRET`): `GET /internal/link/status`,
  `GET /internal/link/snapshot` (allowance/carry-over via `leave.allowance_for` /
  `carried_over_days`, approved leave only, erased people left out), `POST /internal/link/apply`
  (one transaction, idempotent on plan_id, 409 at the staff cap, 400 on a foreign membership) and
  `POST /internal/link/state`. Don't change paths or field names without HR-Pulse in step.
- **People `apply` creates** get person + membership (`both`) + `rota_staff_detail` + a `staff`
  `app_access` at `invited` with **no token, no `invited_at` and nothing sent**. The Staff page shows
  them as "Not invited yet" with **Send invite** (`resend_invite`, which issues the first token).
  The owner's own `rota_staff_detail` is never created by apply (it would make the owner billable).
- **Outbound** (`app/hrpulse_link.py`): `notify_changed()` POSTs `{HRPULSE_INTERNAL_URL}/internal/link/rotapulse-changed`
  from a daemon thread (5 s, failures logged) after every leave write: admin create, approve,
  decline/cancel/remove, history add, bulk add; and after an In-both member's allowance or carry-over
  changes on the staff record. A staff member's own PENDING request doesn't poke (snapshot is
  approved-only). Any new leave write site must call it after its commit. The link page's Unlink
  POSTs `/internal/link/unlink`, then sets `hrpulse_linked = 0` locally.
- **Screens:** the mode pill beside the identity chip (owner + managers; Standalone owner-only;
  never staff), Settings → Link with HR-Pulse (`/admin/settings/hrpulse`), In both / Rota only /
  Not placed yet tags and a one-line note on the Staff page when linked.
- **Render env:** set `HRPULSE_INTERNAL_URL` (e.g. `https://hrpulse.pubpulse.co.uk`) on the
  `rotapulse` service. Unset, the poke does nothing and Unlink says it couldn't reach HR-Pulse.

Tests: `tests/test_hrpulse_link.py`; `tests/conftest.py` stops every test reaching a real HR-Pulse.

### 2026-11-19 — A shift inside approved leave is flagged, never removed; weekly hours under the name

**Why:** a customer approved holiday after the rota was made and nothing showed it. Since 27 August
a real shift wins the grid cell over leave (so a claimed open shift is never hidden), which meant
leave arriving later was invisible, and neither approving nor adding leave looked at existing shifts.

**What holds now:**
- The shift still wins the cell and is **never deleted or moved automatically**; what to do with it
  is the manager's call. It gets `.shift-chip-on-leave` plus the leave-type badge, and a note above
  the grid counts them. Admin grid only: the staff Full rota must not show it (it would leak sick
  and maternity to colleagues).
- One rule decides a clash everywhere: `leave.shift_clashes_with_leave` (half days at either end of
  a longer booking leave that half workable; a single half day flags any shift). The leave screen
  and the flash after approve / add / add-for-everyone use `leave.shifts_during_leave` from TODAY
  onwards, so recording sick leave over a shift already worked says nothing.
- The hours under each name are **rostered** hours for the viewed week via `costs.shift_hours`
  (same figure the day-cost uses, no breaks). Nothing is shown at zero (owner's call).
- Row height: don't thicken a chip's border to flag it (use box-shadow); a 2px border made the row
  taller than 64px. Tripwire: `tests/test_leave_shift_clash.py`.
- Payroll never added leave to gross pay, but a shift CLOCKED on a day of approved paid leave is in
  the pay AND still in "Paid leave in this period" and the allowance. "Check these before you run
  payroll" now lists it (`payroll._worked_on_paid_leave`, also in the CSV and PDF). It warns only:
  the leave is not shortened automatically, because its days are frozen at approval and whether the
  day was holiday or work is the manager's decision.

### 2026-11-12 — An open shift is held back with the rest of an unnotified week

**Why:** "Staff can see shifts before the week is notified" (4 November) hid a draft week's
rostered shifts but not its open ones. `staff_portal.open_shifts`, `claim_open_shift_prompt` and
`claim_open_shift` looked only at `status = 'open'`, so staff could see and claim an open shift
while the manager was still drafting the rota, and the Settings hint said so on purpose.

**Rule:** staff can see and claim an open shift only when it is **released**, which means either

- its week is visible to staff (`rota_grid.week_visible_to_staff`: always while the tickbox is
  ticked, otherwise only once the week has a `week_notification` row), or
- its own **Notify staff** alert has gone out (a `shift_open_notification` row).

One function decides it, `rota_grid.released_open_shift_ids`, and the staff Open shifts list, the
claim page, the claim POST and the staff Full rota all call it. The POST is checked too because
its URL is guessable from a shift id. A refused claim flashes "That shift isn't available to
claim yet." and leaves the shift open.

- **A venue with the tickbox ticked (the default) is unchanged.** Every week is visible to its
  staff, so every open shift is released, alert or no alert. The stricter reading (alert or week
  notification needed everywhere) was rejected: it would have emptied the Open shifts list at
  every venue that posts open shifts without pressing Notify.
- **No "today always shows" exception**, unlike a person's own shift: nobody needs an unreleased
  open shift in order to clock in.
- **The staff pages show the staff view to everyone**, a manager included. The admin grid still
  shows every open shift, and marks an unreleased one "Not yet released to staff" on the chip and
  in both open-shift panels.
- **No schema change.** A shift re-opened after being alerted and claimed keeps its old alert row,
  so it counts as released again; it was already public once.
- **Claiming needs the shift's job role (owner said yes, same day).** When an open shift has a
  `venue_role_id`, only someone whose own `venue_membership.job_role_id` is that role can claim
  it: the same people `notify_open_shift` texts. `staff_portal._role_can_claim` decides, on the
  list, the claim page and the POST. This one DOES change released shifts at every venue: before,
  anyone could claim any open shift and the role only narrowed who was told.
  - A shift with no role is open to everyone, as before.
  - **Somebody with no job role set can't claim a role-specific shift.** The owner was asked how
    this case should behave and answered only "add the check", so the literal rule stands. If a
    venue reports "nobody can claim", look for staff with no job role on their record first.
  - Managers and the owner get the same rule on the staff pages. On the grid they can still drag
    a role-specific open shift onto anyone (`move_shift` has no role rule, on purpose).
  - Another role's shift stays on the staff Open shifts list, with "Kitchen only" where Claim
    would be. A refused claim flashes "That shift is for Kitchen only, so you can't claim it…".

`tests/test_unreleased_open_shifts.py`. Hub guide: `pubpulse-hub/knowledge/rotapulse.guide.md`.

### 2026-11-09 — Pay stays with Owner + Manager; shared tablets get a Staff login

**Why:** at The Cock the owner login was on the shared bar tablet, because only the owner
could invite people, so anyone at the bar could see everyone's pay here. The owner and
manager now have their own logins and the tablet gets a Staff one; the product change is in
pubpulse-hub (D32): a Hub Manager can now invite Staff, and the invite screen says "Using a
shared tablet? Give it its own Staff login, not the owner's."

**Role mapping, Hub → RotaPulse** (also in pubpulse-hub CLAUDE.md):

| Hub role | Recognised here by | `permission_level` | Pay / costs |
|---|---|---|---|
| Owner | `session['pub_id']` with no `person_id`, joined on `person.pub_id` | `app_admin` + `rota_admin` (only `venues.setup()` writes `app_admin`; `_restore_owner_access` repairs it) | see and edit |
| Manager | Hub push `level == "manager"`, or a local invite at `rota_admin` | `rota_admin` | see; rate read-only |
| Staff | Hub push `level == "staff"` (or any other value), or a local invite at `staff` | `staff` | never |

**What was checked rather than changed:** every pay and cost route was already gated to
`app_admin`/`rota_admin` server-side, billing (`/billing/*` subscribe, change band, portal,
subscription page) is `app_admin` only (the Owner), and a manager can already only invite
Staff locally (`test_manager_cannot_create_manager.py`). What was missing was proof that holds
as routes are added, hence the sweep test in the invariant above. Its positive controls also
check the Owner and a Manager DO see the figures, so the sweep can't pass by looking at
empty pages.

The same day's audit of the other apps found Staff seeing money in PricePulse (everything)
and DiaryPulse (booking money), and Managers able to reach billing in TaskPulse and
DiaryPulse — recorded in pubpulse-hub CLAUDE.md, not fixed here.

### 2026-11-04 — Staff bands: 26–50 added, 51+ is price on application; one table shared with HR-Pulse

**Decision (Nov 2026): RotaPulse and the planned HR-Pulse share ONE staff-band price table.** It lives in
`app/config.py::STAFF_TIERS`; when HR-Pulse is built, copy it exactly and change both together, along with the
App Costs page on pubpulse-web and the Hub guide (`pubpulse-hub/knowledge/rotapulse.guide.md`).

Bands, ex VAT, monthly only: 1–5 £10 · 6–10 £20 · 11–17 £34 · 18–25 £48 · **26–50 £68** · **51+ price on
application** (info@pubpulse.co.uk).

> **STILL TO DO (Stripe was unreachable on 4 Nov 2026, so this shipped without it):** create the £68/month
> RotaPulse Price for band 5 on product `prod_UyZF3oc3nIe0bK` — flat, `tax_behavior=exclusive`, monthly —
> and set `STRIPE_PRICE_ROTA_BAND5` to it on the `rotapulse` Render service. No subscription moves and no Price
> is archived. Until then the app is deliberately in a safe half-state: bands 1–4 work as before, band 5 shows
> "contact us" instead of a button, and the staff cap is **25**, not 50 (`billing.effective_max_staff`), with
> "Your team is over 25. Contact us for pricing at info@pubpulse.co.uk." Once the variable is set and the
> service restarts, the cap rises to 50 by itself with no code change. Then remove this note and the matching
> "until Band 5 can be bought online" sentence in `pubpulse-hub/knowledge/rotapulse.guide.md`.

- **The app refuses a 51st billable staff member** (`billing.staff_cap_reached`, limit
  `billing.effective_max_staff()` = the top band's max, or the highest *priced* band while one is unpriced). It reverses the old "above 25, stay on the top band, never
  block" rule. Every route that can make someone billable checks it first: invite (`create_staff`), approval
  (`approve_staff`), re-activation (`reinstate_staff`), the staff record (`edit_staff` — saving it creates the
  `rota_staff_detail` row that makes an active member billable, which is how a Hub-added person becomes billable)
  and the Hub push (`/internal/access` answers 409 and writes nothing). The message is
  `billing.staff_cap_message()`: "Your team is over 50. Contact us for pricing at info@pubpulse.co.uk." A person
  already counted is never refused, and revoking/leaving is never refused. "Billable" is unchanged: active
  membership + active access + a `rota_staff_detail` row, so admin-only accounts still don't count.
  Tripwire: `tests/test_staff_cap.py`.
- **Stripe is one flat monthly Price per band** (`STRIPE_PRICE_ROTA_BAND1..5`, quantity 1), not a tiered Price —
  the tiered one (`STRIPE_PRICE_STAFF_TIERED`, `scripts/create_stripe_price.py`) is retired. Adding a band means
  creating one new Price (`tax_behavior=exclusive`, or Managed Payments VAT goes wrong) and setting its env var on
  Render. Order no longer matters: billing counts as configured once band 1 has a price, and a band with no price
  is shown as "contact us" (upgrade/change-band flash that instead of a 400) and lowers the cap to the highest
  priced band. It used to need every slot filled, so one missing band would have switched subscribing off for
  everyone. Existing subscriptions never move when a band is added above them.

### 2026-10-13 — A notified week that changes can be re-sent, to the people affected only

Customer report: after "Notify staff of this week's rota", a later change reached nobody and
there was no way to send it again. The owner chose **changed since notified** over a plain
"re-send to everyone".

- **`week_notification_sent`** holds, per person per week, the shift lines they were last sent
  (`rota_grid._rostered_week` builds the same text for the message and for the record). The week
  is changed when somebody's current lines differ from their row, they have a row and no shifts,
  or shifts and no row. Nothing is recorded on each shift edit, so every route that touches a
  shift (create, edit, move, swap, claim, copy, clear) is covered without knowing about this.
- **`notify_week` is still once only.** `notify_week_changes` messages only the changed people,
  can repeat, and is rate-limited per venue like the open-shift alert.
- **A week that is over is never offered a re-send**, and ad_hoc (unplanned clock-in) shifts are
  left out of the comparison and the message.
- **A leaver** whose shifts were removed is not messaged; their row is just cleared.
- **A week notified before 13 October 2026** has no rows, so who changed is unknowable. While it
  is still running it gets "Send this week's rota again" (everyone rostered), which starts
  tracking it. The badge stays "Notified" for these, not "Changed".

`tests/test_notify_week_changes.py`. Hub guide: `pubpulse-hub/knowledge/rotapulse.guide.md`.

### 2026-09-22 — Help & feedback: the widget is the Hub's, the identity is ours

RotaPulse is the first app to carry the family's shared "Help & feedback" widget. Two
pieces, and the split matters:

- **The widget itself is served by the Hub** (`{{ pubpulse_hub_url }}/static/help-widget.js`,
  loaded in `base.html` for a signed-in person outside a support session). **Do not vendor a
  copy into `app/static/`.** One form across five apps is the entire point; four copies is
  four forms that drift until one of them is still sending a type the Hub stopped accepting.
- **`app/help_feedback.py` is ours, and its only job is saying who is submitting.** The
  widget posts here — on our own origin, with our own CSRF token — and this forwards it to
  the Hub with `INTERNAL_API_SECRET` (pubpulse-hub `docs/decisions.md` D3). It never posts
  to the Hub from the browser: that would mean a credentialed CORS surface on the identity
  hub and a Hub CSRF token fetched into our page.

**The browser never says who it is.** `pub_id`, `user_email`, `user_name` and `app` are all
set server-side from `g.person` / `g.venue` / the session, overwriting anything posted. A
`pub_id` trusted from a form would let any signed-in customer file feedback as any other —
and the Hub's "Your conversations" page keys off exactly those values, so it would be a way
to read a stranger's support replies too. An invited staff member has `person.pub_id = NULL`,
hence the fall back to `venue.pub_id` and then the shared cookie.

**No `register_venue_gate` on that blueprint, deliberately** — the same exemption the
billing blueprint has. That gate locks a whole venue when the subscription is not active,
and someone who has just been locked out is exactly the person who needs to ask why.

We validate nothing about the message and store nothing: lengths, enums and the screenshot
are the Hub's rules, checked in the Hub, and the screenshot is streamed straight through
rather than saved (a copy here would be a second store of customer screenshots with none of
the Hub's magic-byte checks or re-encoding done to it). The Hub's JSON and status code are
passed back untouched, because the widget shows `errors[0]` to the customer.

`app.pubpulse.co.uk` is now in the report-only CSP's `script-src` — added now rather than
when the policy is promoted, so promoting it cannot silently stop the widget loading.

The recipe, for when the other three apps follow: pubpulse-hub
`docs/help-widget-integration.md`. Tests: `tests/test_help_feedback.py` (14).

### 2026-09-25 — A pay rate that couldn't be edited was the owner losing app_admin

Reported after the first payroll run: a staff member's hourly rate had been entered wrongly
at onboarding and the Staff → Edit screen offered no way to correct it. The field was not
missing. It is `app_admin`-only (spec §2.1/§4) and has been since it was built, with a test;
what had gone was the owner's `app_admin`.

`app/internal.py::_link_or_create_person` matched an incoming Hub person to a local person
row **by email**, which exists for a good reason — RotaPulse's own invite flow is still how
staff are actually onboarded ([[family-access-plan]] Phase 4 is deferred), so the same human
can arrive down both paths and must not end up as two records. But the owner's person row
carries the landlord's account email, so a Hub person invited under that address adopted it,
and the next line —

    DELETE FROM app_access WHERE venue_membership_id = ? AND app_id = ?

— then took `app_admin` and `rota_admin` with it and put back a single row at whatever level
the Hub held. Everything else went on working, which is why it read as a missing field rather
than as lost access.

Three changes, and deliberately all three rather than only the one that stops it recurring:

1. The email match skips any row with a `pub_id` (that is the owner, by definition).
2. A push that still resolves to an owner's row — because an earlier version already stamped
   the Hub id on it — returns `{"ok": true, "skipped": "venue owner"}` without touching the
   person or their access. Ignoring it is right: the owner already holds more than any grant
   could give, and the alternative is renaming the landlord and demoting them.
3. `rota_auth._restore_owner_access()` puts the pair back for anyone the `pub_id` cookie
   already proves is the owner. A one-off repair script would have needed a Render Shell and
   would fix exactly one venue; this fixes the one that was broken, on the next page view,
   and any other that ever gets there.

Also, the Edit screen now **shows** a rota_admin the pay rate as read-only text saying only
the account owner can change it, instead of leaving the field out altogether. An absent field
reads as "this app can't do that" rather than "you can't" — which is a fair part of why a
wrong rate survived a payroll run. And `edit_staff` no longer treats an absent
`hourly_pay_rate` as 0: the rota_admin form has no such field, and `or 0` on a missing value
would wipe a rate rather than keep it.

Payroll reads the current rate live, so correcting the rate and re-running the report for the
period is the whole fix — there is no frozen historical figure to back-correct.

`tests/test_owner_app_admin_survives.py`.

### 2026-10-04 — A shared staff login that signed in as the owner

Reported at The Cock: a shared staff login, invited through the Hub under the landlord's own
account email, showed "Owner" in RotaPulse with pay rates visible. Demoting it to Manager on
the Hub's Staff & access page and pressing Re-sync access changed nothing, and the Hub said
the access was up to date.

This is the other half of the 25 September entry above. Change 2 there ignored a push that
resolved to an owner's row, which protected the owner and **left the Hub id stamped on that
row**. So the Hub person's session (`session['person_id']`) went on resolving to the owner's
person, with `app_admin`, and every later push for them was skipped while answering 200.

Two changes:

1. `rota_auth`'s Hub-session lookup adds `AND person.pub_id IS NULL`. A Hub person can never
   be the owner, whatever is stamped where. Until the next push they have no access at all,
   which is the right way round for a login that was showing pay rates.
2. `_link_or_create_person` detaches a Hub id it finds on an owner's row and carries on, so
   the person gets a staff row of their own at the level the Hub holds. Re-sync access is
   therefore the repair, and so is any role change. The `skipped: venue owner` return stays
   as a backstop.

Not repaired: the earlier bug may have overwritten the owner's `person.name`/`email` with the
Hub person's. Nothing records what they were, so the owner corrects the name on their own
staff record.

Not a code matter, but the same report: when a Hub person shares the owner's email and the
typed password matches the OWNER's, the Hub's login falls through to the owner login
(pubpulse-hub `app/main.py::login`) and that is a genuine owner session. A shared staff login
needs its own email address. And a Manager sees pay rates read-only by design; only Staff
does not.

Found the same afternoon, once that login really was Staff: `venues.entry()` sent every
session carrying a `pub_id` to the admin-only rota grid. A Hub person carries the pub's id
too, so "Open RotaPulse" at Staff level was refused and landed on the local login form under
"Your access to this venue isn't active". `entry()` now sends a Hub person whose only active
level is staff to the staff portal (`tests/test_venues_entry.py`).

`tests/test_owner_app_admin_survives.py`.

### 2026-09-21 — The approval step has to announce itself, at both ends

Support report from The Queens Head: "the account seems to get created but then cannot log in."
Nothing was broken. Staff finish their invite, land in `pending_approval`, and an admin has to
approve them before `rota_auth` grants any permission level. Neither side was told:

- The staff member typed the **right** password, `rota_login` let them through, and
  `require_permission` redirected them straight back to the login form with no flash at all —
  indistinguishable from a wrong password. `login()` now checks `access_statuses()` before
  creating the session and explains (`inactive_access_message()`, shared with
  `require_permission`'s redirect so a session that goes stale mid-visit says the same thing).
  A wrong password still gets the old vague message — never confirm account state to someone
  who hasn't proved who they are.
- The admin was told nothing whatsoever. Now: a count badge on the Staff nav link (context
  processor `_inject_pending_staff_approvals`, admins only, failure-swallowed like `whoami`),
  the same count on the Staff page, and an email to the venue's admins the moment someone
  finishes their invite (`onboarding._tell_admins_someone_is_waiting`).

**That email deliberately does NOT go through `notification_settings.notify_admins()`.** That
system is silent unless the venue has already enabled the event type and picked recipients,
which a venue setting itself up for the first time has not — so routing it there would have
sent nothing to the very people who hit this. Like the invite itself, it has to arrive by
default. Same reasoning as `remind_staff_to_clock_in`.

Still open, for the owner: whether an approval step earns its keep at all when the landlord
invited the person themselves.

### 2026-09-17 — A job role is archived, never deleted once it has been used

`delete_role` used to 500. `venue_membership.job_role_id`, `shift.venue_role_id` and
`leave_block_role.venue_role_id` all reference `venue_role(id)`, the connection runs with
`PRAGMA foreign_keys = ON`, and only the first and third had a friendly refusal in front of them.
Deleting a role that had ever appeared on a rota raised `sqlite3.IntegrityError: FOREIGN KEY
constraint failed`, and the landlord got an error page rather than an explanation. Old shifts are
never tidied up, so after a few weeks of use that is every role.

The owner's decision, 17 September 2026, was **archive — neither a plain refusal nor nulling the
shifts out**:

- **`venue_role.archived_at`** — NULL means in use. `app/roles.py` is the only place that knows the
  rule, and every screen that offers a role goes through its `active_roles()`.
- **Delete now only ever removes a role nothing has touched.** The roles screen works out per row
  which action can succeed and shows Delete or Archive accordingly, rather than a button that
  refuses for nearly everything on the page.
- **Nulling `shift.venue_role_id` out was considered and rejected.** On a future OPEN shift the
  role is what narrows `notify_open_shift` to the people who can work it, so a nulled-out kitchen
  shift would quietly text the whole venue — the same shape of trap as a blocked date left with no
  roles, which applies to everyone.
- **An archived role stays in a `<select>` that already holds it** (`active_roles(include_ids=…)`),
  labelled "(archived)". Leave it out and the browser posts nothing for it, so saving an unrelated
  field on that form silently clears the role.
- `create_role` **restores** an archived role of the same name (NOCASE) instead of tripping
  `UNIQUE(venue_id, name)`, and `rename_role` refuses a clash with a message. Both were 500s before,
  and they matter more now: the role in the way can be archived, and so not on the screen to explain
  itself.
- Role ids submitted for a **blocked date are still validated against ALL roles**, archived included.
  That check exists to reject another pub's role id; narrowing it to active roles would silently drop
  an archived one and leave the block with no roles at all — which applies to everyone.

The only free-standing "delete" left is for a role nobody ever used. `tests/test_admin_roles.py`
covers all of it.

### 2026-09-16 — Leave types, allowances and blocked dates: BUILT

The full design is in **`docs/leave-design.md`** — read it before touching leave. Agreed with
the owner 15-16 September 2026 and built in three steps, all of them shipped. Headlines, so
this file is enough to avoid a wrong turn:

- **Five leave types, of which only paid leave reduces a balance.** Lieu is recorded but has
  NO earned ledger, so there is no lieu balance to show.
- **Allowance is `full_time_allowance x (usual days per week / full_time days per week)`**,
  rounded UP to the next half day, never below the statutory minimum, editable, and NOT a flat
  28 for everyone — statutory holiday is 5.6 WEEKS, so a flat 28 gives a two-day-a-week cleaner
  roughly two and a half times their entitlement. A NULL `allowance_days` means "work it out";
  a number means somebody typed it and it is never recalculated over.
- **Days and hours are frozen at approval** (`leave.freeze_counts`) so editing an availability
  cannot rewrite last year's history. Every record stores hours as well as days, so the 12.07%
  irregular-hours model can be added later without a migration.
- **Carry-over is entered by hand, never automatic**, one row per person per holiday year.
- **Paid leave reaches the payroll report** in days and hours but is deliberately NOT added to
  gross pay: RotaPulse does not calculate holiday pay, because for variable hours that is a
  52-week average and it belongs with payroll.
- **Blocked dates** (`leave_block` + `leave_block_role`) stop STAFF requesting leave, never the
  admin, and never apply to sick or maternity. A block with no roles applies to everyone; a
  block with roles does not catch somebody with no role set.

The availability bug is fixed: `leave.working_pattern()` returns None when availability was
never set, instead of the old default-to-worked that counted a week's leave as 7 days. Anything
that cannot be counted is now NAMED on screen rather than shown as nought.


### 2026-09-10 — Affiliate attribution via Rewardful

**Decision (family-wide text, same in every repo):** PubPulse pays affiliates through Rewardful, which attributes a
customer by `metadata.referral` on the Stripe Customer, one referral per Customer. The referral is captured once,
at registration (`data-rewardful` form → `referral` / `affiliate_id` / `affiliate_token` → PricePulse
`/internal/register` → `pub_settings.referral_*`). Every family app tags the Stripe Customer it creates or reuses
for the pub with the affiliate's **link token** (the referral id only as a fallback), reading the values from
PricePulse `/internal/pubs/<id>/referral`: after Checkout completes for a new Customer, before the Session for a
returning one. A token makes Rewardful create a fresh referral per Customer. A referral id reused on a second
Customer is silently ignored (tested live on 10 September 2026). The tag is idempotent and never overwrites an
existing one. **Never use `client_reference_id` for Rewardful**: it carries the venue id here (`pub_id` in
PricePulse) and the webhooks depend on it. A failed tag is logged, never fatal. Commission rules (rate, window,
pending period) live in Rewardful, not in code.

**How RotaPulse does it:**
- `app/billing.py`: `apply_referral_metadata(pub_id, customer_id)`, with the one HTTP call isolated in
  `_fetch_referral` (5-second timeout, the existing `INTERNAL_API_SECRET` bearer). No secret, no customer or no
  `pub_id` (including the dev venue's `pub_id = 0`) means it returns before any call. An unreferred pub gets no
  Stripe call at all.
- Checkout here is keyed by venue, so both call sites resolve the venue's `pub_id` (the family account id, which
  isn't unique per venue) and pass that. A venue without a `pub_id` is skipped.
- Call sites: `_activate_from_checkout`, after its commit and the Hub push (shared by the webhook and the return
  page); and `upgrade()`, in the branch that reuses a stored Customer, before `checkout.Session.create`.
- Nothing else changed: every Checkout Session kwarg and the webhook's `metadata.pubpulse_app` filter are as they
  were. `PRICEPULSE_INTERNAL_URL` defaults to the live PricePulse, so the deploy needs no new env var.
- **Known gap, accepted:** a returning venue whose Stripe Customer was deleted in the Dashboard
  (`_forget_deleted_customer` cleared the id) gets a brand-new Customer from Checkout with no trial. Its first
  invoice is therefore paid before the tag can land and needs "Generate commission" by hand in Rewardful. This is
  rare, and not worth pre-creating Customers for.

**Tests:** 25 in `tests/test_referrals.py`, plus the autouse `no_real_pricepulse_lookup` stub in
`tests/conftest.py`.
