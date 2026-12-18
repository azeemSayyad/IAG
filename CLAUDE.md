# CLAUDE.md — IAG / Launchpad call center

Insurance call-center portal. Repo `Buissn885/Launchpadacacallcenter`.
The older, much longer version of this file (pay rules, inbox, compliance, Telnyx
internals, …) is in git history: `git show de7c417:CLAUDE.md`.

```
apps/frontendall/  static portal pages (no build)        apps/sms-ui/  React SPA -> builds into frontendall/sms/
apps/backend-api/  FastAPI + Postgres (Alembic)          apps/hs-extension/  HealthSherpa Chrome extension
```

**Must-follow:** never edit the env-detection lines at the top of
`apps/frontendall/services/api.js` · `git pull --rebase origin main` before any
push, and push only when asked · after editing `apps/sms-ui/src` run
`cd apps/sms-ui && npx vite build` · changing a shared portal JS file means
bumping its `?v=N` in every `apps/frontendall/*.html`.
Local run with the real backend: `.localpreview/run-local.sh` →
http://127.0.0.1:5500/login.html (admin@local.test / Admin123!, agent@local.test / Agent123!).

**Claude's access (owner, 2026-12-15):** the Railway CLI is linked to production (project `hospitable-success`,
services Backend / Frontend / Postgres / Redis) — read logs with `railway logs -s Backend --json --since … --until …
--filter "…"` (≤ 5000 lines per call; times are UTC; it shows the LATEST deployment only). The production DB is
reachable through Railway — read-only queries only, and ask before anything that writes. Restart / redeploy / env
changes on production: ask first (a push to `main` deploys by itself). Claude in Chrome (browser extension) can
open the live portal to check pages.

## Roles

- Only **two roles are assigned now: `agent` and `super_admin`.** Old users may still
  have `lead / manager / head / tenant_admin` — they keep working and show as
  "(legacy)". Don't add roles and don't redesign the role system.
- `dev` = developer, passes every gate.
- Role is `localStorage.ebRole` in the browser; the server checks it again with
  `require_role(...)`. Front-end gates: `apps/sms-ui/src/lib/auth.ts`
  (`canSeeQueue`, `canSeeManager`, `isAdminClass`, `isOwner`) and
  `apps/frontendall/prefs-extras.js`.

| Page | Who |
|---|---|
| Lead Manager `/sms/#/queue` | agent (+ head, dev) |
| SMS Manager `/sms/#/manager` | super_admin (+ legacy manager/admin roles, dev) |
| Auto Dialer `/sms/#/dialer` | same as SMS Manager |
| HealthSherpa Auth `/sms/#/healthsherpa` | everyone signed in (server scopes rows) |
| └ its Text campaigns tab | super_admin, admin (tenant_admin/admin) and head manage; managers + the campaign's HealthSherpa agent can view |
| Text campaigns, Expenses | super_admin (+ dev) |
| Meetings `/sms/#/meetings` | everyone signed in (own invites); super_admin + head (+ dev) manage (`router.MANAGERS`) |
| Power Dialer `/sms/#/cold` | super_admin, head (+ dev) — `canSeePowerDialer` |
| Agents `/sms/#/agents` | super_admin, head (+ dev) — `canSeeAgents` |

Sidebar links come from THREE places — change all that apply: static `.html`
pages, `prefs-extras.js` / `services/error-boundary.js` (injected links), and
`apps/sms-ui/src/components/PortalShell.tsx`.

## Lead Manager (agents)

`pages/SmsQueue.tsx`, backend `app/sms_queue/`.
- The lead pool is `sms_leads` with status `QUEUED`. An agent presses **Join
  queue**; a lead is offered in a popup (Accept / Pass), then the agent works it
  and marks a disposition (sale, appointment, not interested, voicemail…).
- **One system at a time** (owner, 2026-11-17): the agent picks **SMS leads** (pool
  popups, `POST /sms/queue/join`, sets `voice_ready` off) or **Auto dialer** (browser
  phone line, `POST /voice/dialer/ready`) — a chooser while Offline, a two-way switch in
  the top bar after (locked mid-lead / mid-call). `voice_ready` agents are NEVER offered
  a pool lead, dialer on or off (`queue_service._try_assign`). Asked again on every
  fresh login: `lib/workMode.ts` `freshStart()` takes an agent still online from an
  earlier session offline before any popup can show (not if mid-lead / on a call);
  the choice is kept in `sessionStorage` for that tab.
- **Agents see only 2 cards / a 2-way switch: Leads or Dialer** (Stan, 2026-11-26). WHICH
  calls the Dialer takes is set by an admin per agent in Power Dialer → **Agents**
  (`components/AgentCampaigns.tsx`, `GET/POST /voice/dialer/assignments`, migration 082
  `voice_mode_set_by/_at`); `/voice/dialer/ready` ignores a `mode` from the agent.
- Phone campaigns (`sms_queue_agents.voice_mode`): **Auto dialer** `yes`, **Power Dialer** `cold`,
  **Both** `both` (2026-11-23, PDF rule 16) — takes both kinds; `service.takes()` /
  `_ready_agents` give each call to its own-only agents first, so "both" agents stay free for
  texting calls; texting callers / YES answers are first in `queue_order`, and a texting
  caller waiting while any "both" agent is on the line pauses cold dialing.
- **Lead type colors** (Stan, 2026-12-01; each type = its own script): `LeadDetails.leadType` /
  `LeadTypeBar` on the offer popup, call screen pop and Lead Manager card — YES LEAD green
  (`source` REPLY), POWER blue (COLD), LIST LEAD orange (CSV_DIRECT). A call-back keeps its
  type's color + "CALL-BACK" (`service.is_callback`: they rang us, or an earlier call reached a
  person who never got an agent).
- **Dial** button opens the manual dial drawer (call any number from the browser).
- **Hang up first** (Stan, 2026-12-18 — calls were "cut off": a result tapped mid-call hung the customer up):
  `queue_service.disposition` refuses any result but Voicemail while the lead's dialer call is CONNECTED
  (`reason: hang_up_first`). Lead Manager keeps the choice (`PendingResult`, sessionStorage) with a "Hang up
  first" note and re-sends it when the call ends; after the agent's own Hang up (`voice:hungup` window event
  from AgentLine) it sends `hung_up: true`, which saves + closes the call even if the carrier's end event is lost.
  Tests in `test_cold_dialer.py` (`test_result_*`).

## SMS Manager (super_admin)

`pages/SmsManager.tsx`, `components/LeadsTools.tsx`, backend `app/sms_queue/`, `app/ingestion/`.
- Watch agents (online, on call, current lead), the pool, and reports.
- **Direct to agent pool** upload (`POST /sms/pool/upload`): CSV rows go straight
  into the pool as `QUEUED` — **no text is sent**; agents call them. Each upload is
  a batch that can be removed. Limits 20,000 rows / 30 MB.
- **Campaigns** box (`/ingestion/campaigns`, CSV upload → drip): no provider choice on the page
  (2026-12-09) — every SMS Manager campaign (`campaigns.description = upload_batch`) sends through
  Settings → Texting via `communication_provider.GatewayService` (`provider="gateway"` in
  `workers/tasks/sms.py`): same lockdown / Pause sending / send-once, plus DNC + already-sold skip,
  daily cap, number picked like the inbox; saved as an OUTBOUND `SmsMessage`, so replies go through
  `on_inbound_sms`: same classification as the Auto Dialer, but while our newest text to the
  number is one of these (`sender_type` `SMS_CAMPAIGN`, `service._sms_manager_reply`) a positive reply goes
  to the lead POOL as HOT (popup for an agent in the queue), never the call list, dialer on or off.
  The old per-campaign Sinch/engage2 `provider` column is ignored for these.
  CSV headers are alias-matched (`validation._HEADER_ALIASES`); one `Name` column is split into first + last.

## Auto Dialer (super_admin) — Telnyx

`pages/AutoDialer.tsx`, backend `app/voice_dialer/` (Telnyx only).
- **Text campaigns** (`campaigns.py`, `components/TextCampaigns.tsx`): upload CSV,
  one message, Start. Paced to protect our 10DLC numbers (one text per number every
  few seconds, daily cap, client-timezone hours, DNC checked, STOP footer,
  auto-pause on carrier blocks). One text per person per campaign. The message box has the
  same approved library as HealthSherpa (`TemplatePicker hsOnlyWarnings={false}` — its
  warnings are HealthSherpa-only; the dialer does call).
- **Inbound call routing** tests: `tests/unit/test_inbound_calls.py` (real DB, rolled back:
  closed hours, owner free/busy/away, nobody taking calls, DNC, held caller served, press 1).
  `.localpreview/verify-inbound-routing.mjs` / `verify-client-owners.mjs` need helper files
  from an old scratchpad and no longer run. Dialer e2e scripts assume an EMPTY dial list —
  leftover local READY_TO_CALL test leads make them check the wrong lead.
- **Replies** (`service.on_inbound_sms`, `replies.classify`): YES / positive →
  dial list (`READY_TO_CALL`) if the dialer is on, else the regular pool as HOT.
  **A YES goes to the first free agent in ANY system** (Stan, 2026-12-09): READY_TO_CALL leads are
  also in the lead pool (`queue_service.pool_query` / `POOL_STATUSES`), offered first (oldest reply
  first) to a Lead Manager agent while the dialer may call them for a dialer agent — both claim with
  a conditional update (READY_TO_CALL -> DIALING / -> ASSIGNED), so never two agents. A YES on an
  open popup stays with that agent. A pool Pass / release puts it back as QUEUED (pool only).
  A READY_TO_CALL lead pops up only inside the dialer's calling hours in the client's time
  (`service.in_calling_hours`; unknown state = every US zone; VOICE_TEST_NUMBERS always).
  STOP / not interested / abusive / wrong number / **any link** (`replies.has_link`,
  2026-11-24; emails aren't links) → Do-Not-Call. A reply to a
  **HealthSherpa** text campaign is taken out first and never reaches this logic
  (see below).
- **Calling:** only a live person is connected to a free agent who is "Ready for
  calls"; voicemail is dropped and retried. 8 am–8 pm client time, ≤3 tries / 24 h.
- **Card waits 3 s** (Stan, 2026-11-30; Auto Dialer only since 2026-12-18 — Power Dialer card shows at once): `service.card_wait` /
  `CARD_DELAY_SECONDS` — the screen pop (`AgentLine.tsx`) and Lead Manager's lead (`/sms/queue/current`
  returns `card_in`) stay hidden for the first 3 s after the bridge; a voicemail dropped in that time
  never shows (next dial goes on as usual). Machine detection must be on: Power Dialer always, the
  Auto dialer only with `VOICE_MACHINE_DETECTION=true`.
- **Remove campaign** (drawer, Done/Stopped): a sent campaign is only hidden
  (`text_campaigns.deleted_at`, migration 080) — texts kept for late replies + today's count.
- **Stop** on a "Waiting to call" row (`POST /voice/dialer/waiting/{id}/stop`, `block` =
  + Do-Not-Call): lead closed NOT_INTERESTED, a ringing call hung up; refused once connected.
- **Inbox ⓘ** (2026-12-10, migration 095 `sms_messages.our_number`): every text / call bubble shows which of OUR
  numbers it went from / came to + carrier (`inbox.thread` `our_number` / `carrier`; calls = `from_number`,
  SignalWire if it's one of its numbers; an older reply takes our last text's number).
- Also on this page: live calls + **Listen / whisper**, Called list with
  recordings, Opted-out list, Inbox (all texts + calls per phone), Client owners
  and inbound-call rules (owner first, hold queue, callback), dialing rules.
- **Voicemail verdict never cuts a live talk** (Stan, 2026-12-05: people were cut off as voicemail):
  a "machine" verdict hangs up a call already put through only while its card is hidden (first 3 s,
  `service.early_voicemail`); after that the agent decides (marks Voicemail). Power Dialer: a person
  on hold is kept; if it hangs up by itself it counts as voicemail (`calls.AMD_ON_HOLD`), not abandoned.
- **Already sold = never called / texted** (`app/compliance/sold.py`, migration 086, Stan 2026-12-05):
  a logged sale (any person on the application, not in Trash) or a call/lead marked Sale. Checked on
  Power Dialer upload (`skipped.sold`), before every Auto / Power dial (lead -> `ALREADY_SOLD` /
  cold `SOLD`), before a pool offer, before an Auto Dialer campaign text. Not HealthSherpa campaigns.
  Our test phones (`SOLD_CHECK_EXEMPT_NUMBERS`, default +15613984653, +15613038366) are never "sold".
- **Live calls** come from overview `live` (`service.live_attempts`: every call still live, any age),
  NOT `recent` (30 newest attempts) — with the Power Dialer's 3 dials per person a long call fell
  out of `recent` within minutes and vanished with its Listen button (Stan, 2026-12-04).
- **Admin actions** (Stan, 2026-12-04; manager roles): **Hang up** on a live call
  (`POST /voice/dialer/calls/{id}/hangup` → `service.admin_hangup`: same as the agent's Hang up —
  the carrier's completed event closes it, the agent marks a result; a call the carrier no longer
  has is closed locally) and **Log out** an agent (`POST /voice/dialer/agents/{user_id}/logout`,
  optional `message` ≤ 300 → `admin_logout`: `qs.leave` + break closed + `drop_line`; refused while
  they're on a call). The agent gets a popup on Lead Manager (`voice:logged_out` to the **agent**
  room — `to:"user"` reaches only one socket) and a bell notification. Tests in `test_inbound_calls.py`.
- **One tab holds the headset line** (2026-12-16, migration 108 `sms_queue_agents.voice_line_tab`): two tabs of
  one agent hung each other's line up every ~4 s → calls with no audio. `voice.ts` sends a per-page-load `tab` id on
  `POST /voice/dialer/line` (and on the answer URL `t=`); another tab gets 409 `line_elsewhere` (dock: "open in
  another tab or device" + **Use this tab** = `take`), signs its SDK out, re-checks every 10 s, and its `on:false`
  never drops the other tab's line. No tab id (old page) = old rule, newest takes it. Tests in `test_inbound_calls.py`.
- **Call controls** (Stan, 2026-12-18, migration 109, `voice_dialer/call_controls.py`, dock in `AgentLine.tsx` +
  `TransferPanel.tsx`): on any call-room call (Auto / Power / inbound; NOT the Dial drawer — no room there) the agent
  has Mute, **Hold** (`POST /voice/dialer/hold`: client held with music in the room, `carrier.hold`, never the
  browser-leg re-join fallback) and **Transfer** (blind, `POST /voice/dialer/transfer`) only when an admin ticked
  "Can transfer calls" on the Agents page (`sms_queue_agents.can_transfer`, default off). To an agent: only a free
  agent with an open line; their line joins the room, ours leaves, the client never moves (one recording); lead,
  card and callbacks move to them, `transferred_from_user_id` kept. To a number: client's leg dials it with our
  caller ID, call COMPLETED for us (`transferred_to`), not recorded, the agent marks a result. Sale credit on a
  transferred call: ASKED Stan (1st vs 2nd agent) — today whoever logs the sale owns it. Live carrier hold/transfer
  UNVERIFIED (simulator + tests only). Tests: `tests/unit/test_call_controls.py`.
- Never run the synchronous dialer DB code directly in an `async` route — use the
  threadpool (`_run`). Doing that once froze the whole app.
- Without Telnyx keys (non-production) a simulator plays the carrier for testing.

## Agent pay — `app/expenses/pay_rules.py`, page Expenses → Agents → Pay plan

Pay is derived from approved deals, never stored. **Vision** (Stan, 2026-12-07, migration 091): $10 per
vision application, $20 for a household of `dental_large_min` (3)+ (`vision_large_cents`). **One-time deal
exception** (`deal_pay_overrides`, `PUT/DELETE /expenses/deals/{id}/pay-override`): an admin sets ONE deal's
whole pay (e.g. ancillary $70 instead of $20) with a reason; the deal still counts toward the ACA tier. The
agent sees what the deal is worth in My Deals; WHEN it's paid (e.g. once the customer pays) is the manager's
business, never shown to agents. Tests: `tests/unit/test_pay_rules.py`.

## Texting providers — Telnyx / Engage Cloud (Stan, 2026-12-01; migration 092)

Texts can go out on **Telnyx** or **Engage Cloud** (engagecloud.ai); calls are separate (see Calling carrier).
`voice_dialer/sms_gateway.py` is the ONLY place that picks a provider — every texting path
(Auto Dialer campaigns, HealthSherpa campaigns, inbox) sends through `sms_gateway.send()`; never
call `telnyx.send_sms` / `engage.send_sms` directly.
- **Switch** = `voice_dialer_settings.texting_provider` (default `telnyx`), Settings → **Texting**
  (super_admin + dev; `GET/POST /voice/texting/provider`, audited). It only picks numbers for NEW
  conversations (`vc.senders(db, tenant)`); a number belongs to one provider and a text goes out
  through the owner of its from-number, so a client keeps the number they know across a switch
  (`sms_gateway.can_send_from`). No silent fallback: provider not set up = nothing new is sent.
- `service._caller_id` uses a client's `dial_from` only if it's one of the calling carrier's numbers.
  `service.telnyx_numbers()` = Telnyx texting numbers; `fleet_numbers()` = caller IDs (`carrier.numbers()`).
- **Engage API** (`engage.py`): `SEND_SMS` / `LIST_SMS` at `proxy.engagecloud.ai/external/api`, Bearer
  token; config `ENGAGE_SMS_API_TOKEN / _AGENCY_ID (Org ID 87572) / _CAMPAIGN_ID / _FROM_NUMBERS` —
  NOT the old `ENGAGECLOUD_*` (Sinch) vars. 1 send/s for the account (Redis slot; `ENGAGE_SMS_PER_TICK`
  per campaign tick); a send refused before leaving us is re-queued, one that may have been sent
  (timeout/5xx) is never retried. Our ids are `ec-<messageId>`. No error codes from them →
  only 401/403/setup failures pause a campaign.
- **No webhook**: replies + delivery reports come from `engage_sync.poll` (Celery beat
  `engage-sms-poll`, 60 s — LIST_SMS allows 1/min) into the same `service.on_inbound_sms` /
  `campaigns.apply_status` the Telnyx webhooks use; overlapping windows, de-duplicated by id.
  LIST_SMS takes a time of day only (same Eastern day) and ≤ 500 rows; the `messageDateTime` it
  returns is UTC without a zone (seen live 2026-12-08) — `engage.record` converts it.
- Without a token, outside production: simulator (`+15550000001`). Tests: `tests/unit/test_engage_sms.py`,
  `test_hs_text_campaigns.py::test_switch_to_engage_mid_conversation`.

## Calling carrier — SignalWire / Telnyx (Stan, 2026-12-10; migration 093)

Telnyx deactivated our account: **every call goes through SignalWire**; the Telnyx code stays.
`voice_dialer/carrier.py` is the ONLY switch — calling code uses `carrier.create_call / hangup /
transfer / dial_browser / update_participant …` (forwarded to `signalwire.py` or `telnyx.py`, same
functions). Never call `telnyx.*` / `signalwire.*` directly for calls. Switch =
`voice_dialer_settings.calling_provider` (default `signalwire`), Settings → **Calling** (super_admin,
`GET/POST /voice/calling/provider`; Telnyx shown but locked, `carrier.TELNYX_DISABLED`). Its numbers'
incoming calls are ALWAYS pointed at our answer URL (`signalwire.keep_numbers_pointed`, from the dialer
tick, every 10 min, production only — a local run never touches the live numbers). Env `CALLING_PROVIDER` overrides (tests/conftest pins `telnyx` — the tests fake Telnyx).
- Config `SIGNALWIRE_SPACE / _PROJECT_ID / _API_TOKEN / _SIGNING_KEY`, optional `_FROM_NUMBERS`
  (blank = every voice number on the project). Webhooks `/voice/signalwire/*`, trusted by `?k=`.
- **Phone legs** = Compatibility API (Twilio-style REST + cXML = our TeXML minus `participantLabel` /
  `recordBeep`). Async AMD with `MachineWordsThreshold=3`. Call update takes NO inline cXML:
  `signalwire.script_url()` packs it into a signed link served by `/voice/signalwire/script`.
- **Browser legs** (agent line, listener, Dial drawer's own leg) = one SignalWire *subscriber* per portal
  user (`iag_<uuid>@agents.iagplans.com`, $3/month each), rung by the Calling API at `/private/<address>`;
  that leg runs **SWML** (`to_swml`: `join_conference` reaches the same rooms as cXML). Their ids are NOT
  Compatibility ids: hangup/transfer fall back to `calling.end` / `calling.transfer`; mute/coach re-joins
  the room with new SWML (participant ids differ — whisper/coach via SWML `coach` is UNVERIFIED live).
  Browser SDK `@signalwire/js` 4.0.0-rc.5 (`voice.ts` `signalwirePhone`; the token response says `provider`).
- Recording: SignalWire fixes a room's recording when the room is CREATED and the agent's browser usually
  gets there first, so on SignalWire `agent_call_script` asks for it too (SWML `recording_status_callback_event_type:
  cxml` = the form fields `normalize` reads). Browser SDK: ONE session only (`persistSession:false`,
  `skipRegister`, failed sign-in = disconnect) — a leftover session stole the line's media (stuck "connecting").
- **Human gate** (Stan's voicemail PDF, 2026-12-10; `settings.VOICE_HUMAN_GATE`, default on): NO call reaches an
  agent until the detector says "person" — AUTO DIALER ONLY since 2026-12-18 (Power Dialer: see "Pickup" there). Pickup = silent `<Pause>` + redirect
  (Auto: `service.gate_answer`; Power: `cold_dialer/calls.on_answer`); "human" = put through by transfer, card at
  once; "machine" / "unknown" (AnsweredBy unknown = silence/noise) / no verdict in `schedule.HUMAN_GATE_SECONDS` (5)
  = dropped as voicemail (`error` "no person confirmed"), retried like one. SignalWire AMD tuning `signalwire.AMD_TUNING`
  (timeout 5 s, speech 1800 ms, speech-end 900 ms, silence 3 s; refused = dialed without it). Gate off = the older
  2 s / 3 s rules below (most cold tests run gate-off). PDF layers 2-3 (speech-to-text keywords, beep) NOT built.
- Verified live 2026-12-10 (local API + ngrok, fake customer = our own number): agent line, Auto Dialer call,
  answer -> bridged (agent hears the customer ~2 s after answer), back to own room, recording saved; the
  3-tries/24 h rule. Not verified: whisper/coach, inbound callers, Power Dialer, voicemail verdicts.

## Sales Dashboard team activity (2026-12-14, migration 102)

`components/TeamActivity.tsx` + `GET /sales-dashboard/activity` (`sales_dashboard/activity.py`): KPI tiles, time per
agent (talking / finishing / break / waiting), dialer funnel, calls + sales by Eastern hour, scoreboard, day by day.
Per-agent numbers = `agents_admin.service.stats` (same as the Agents page). **Work time** = `agent_work_sessions`,
written once a minute by Celery beat `agent-worktime-sample` (`agents_admin/worktime.py`: status AVAILABLE / ON_CALL /
AWAY = signed in; a 3-min gap starts a new stretch) — no history before it was deployed. "Sales" there = households;
the header's Total Deals counts coverages. Daily Snapshot = last 7 days. Tests: `tests/unit/test_sales_activity.py`.

## Deal FFM ID + effective date (2026-12-16, migrations 104-105)

Add Deal requires **FFM ID** (`deals.ffm_id`, one per household). **Effective date** (`app/compliance/effective_date.py`,
widget `apps/frontendall/effective-date.js` on Add Deal / My Deals / All Deals): auto from the Eastern log date
(Nov 1-Dec 15 -> Jan 1 next yr, Dec 16-31 -> Feb 1 next yr, Jan 1-15 -> Feb 1, else 1st of next month); Edit = 1st of the
3 months after the log month (admins any 1st), moves the whole household, logged in `deal_effective_date_changes`;
`effective_date_source` auto | backfilled | edited. Deal payloads carry `coverage_year`.
Tests: `tests/unit/test_deal_effective_date.py`.

## DMI forms — `app/compliance/dmi.py` + `dmi_router.py`, widget `apps/frontendall/dmi.js` (2026-12-16, migration 106)

Owner's "DMI Auto-Fill" spec: Income Verification / Loss of Coverage / Medicare & Medicaid buttons on Add Deal (after Log Sale —
the sheet no longer jumps to Lead Manager; a "Done" button does), My Deals and All Deals. Blank templates `dmi_templates/*.pdf`
(spec pages 3-5): values drawn on with reportlab and merged (flat). FFM ID = case number = member ID; coverage year = effective
date; name / NPN / signature = the agent the deal is LOGGED UNDER. Signature = typed name in a script font (3 styles), transparent
PNG in `user_signatures`, asked on the agent's first DMI, changeable in Settings → Profile. Pop-up answers saved on the deal
(`dmi_income`, `dmi_ssn_last4`, missing `customer_dob`); only SSN last 4 ever printed; missing fields = list, never a
half-filled PDF. Download = GET `…/dmi/<form>.pdf?token=` (Content-Disposition attachment); `deal_dmi_forms` records
which / who / when, the PDF is not stored. Locked until the AOR check below is answered (409 server-side).
Tests: `tests/unit/test_dmi_forms.py`.

## Carrier mix (CM) + AOR check — `app/compliance/aor.py`, `components/CarrierMixDrawer.tsx` (2026-12-16, migration 107)

Agents page **CM** button (super_admin + head): upload CSV (state, carrier, sales_basis) → preview → Save, or edit rows in
place (Stan: carriers change constantly); every save = new version in `agent_carrier_mixes`, newest is live. CM files use full
carrier names — `aor.dropdown_carrier` maps them onto the Add Deal ACA dropdown by keyword (Anthem before Blue Cross → BCBS);
names that map to nothing are kept but never match. ACA sale → `aor.stamp` saves `deals.aor_text` + `aor_status=pending`:
HealthSherpa AOR = "HealthSherpa referral - submitted by {name} (NPN: {npn})", Direct = "{name} (NPN: {npn})", not listed /
Not available = not_on_cm (Okay only); no CM = the EAP box decides. Name/NPN = deal owner. One required pop-up per application
(dmi.js, auto-opens after Log Sale, "Check agent of record" on saved deals): Yes = confirmed, No = review (red AOR REVIEW tag
+ bell `aor_review` to admins), Okay = not_on_cm (tag only — Stan). No ACA / older deals: no check. All Deals filter `?aor=`.
Tests: `tests/unit/test_carrier_mix_aor.py`.

## Sale alerts for admins (2026-12-14)

A logged sale (`/compliance/deals/submit`) → `notifications.service.notify_sale_admins`: one `type="sale"`
notification per active super_admin / tenant_admin / admin / head, not the person who logged it; a household
(shared `application_id`) = ONE. Socket `notification` + `inapp_message` {kind:"sale"} to each → green "New sale"
pop-up (`announcements.js`, both apps); Notifications page has a Sales tab and green sale rows.
Tests: `tests/unit/test_sale_notifications.py`.

## Call recordings on sales — `app/compliance/call_recordings.py` (Stan, 2026-12-02)

No recording upload on Log Sale (`add-deal.html`; the consent form is still required). Every call is
recorded as before; a sale gets the recordings of ALL calls (dialer + manual, any agent) with its phone
number that began before it was logged — household = everyone's phones (`application_id`). Still on the
call → attaches when the recording lands (`store_recording` → `attach_new_recording`). Number matches no
call → backup: the agent's own latest call if on or ended ≤ 10 min before, not marked a non-sale, not
another sale's. Admin fixing the phone re-matches. Nothing found = sale saves, All Deals says "No
recording". Old uploads are kept. Tests: `tests/unit/test_deal_call_recordings.py`.

## Meetings — `app/meetings/`, page `pages/Meetings.tsx` (Stan, 2026-12-03, migration 085)

Internal meetings on **Google Meet** (free; no Google API). super_admin pastes a Meet link (only
`meet.google.com/<code>` is accepted), time, length, everyone (`user_ids` NULL) or picked people. Invited
people get a Notifications row and a non-blocking reminder card on every page from 10 min before until the
planned end (`apps/frontendall/meeting-reminder.js`, loaded by `prefs-extras.js` and `sms-ui/index.html`;
bump its `?v=` in both). The same script (one poll of `GET /meetings/open`) shows invited people a popup
once per meeting (details, who created it and when; again if time/link change; not for the creator,
`localStorage.ebMeetingSeen`) and a count on the sidebar Meetings link ("Live" while one runs) until done. Past = Mark done, or by itself 30 min after the planned end. Over 60 min on free
Meet: Edit → paste a new link, open pages update live (`inapp_message` kind `meeting`).
**Zoom inside the portal** (2026-12-11, migration 099 `meetings.provider` meet|zoom, `zoom_meeting_id/_passcode`):
`app/meetings/zoom.py` creates/updates/deletes the meeting on our Zoom account (Server-to-Server OAuth app
"IAG Portal API", host `ZOOM_HOST_USER=me` — the account owner; the gmail is NOT a Zoom user) and signs the
browser join (General app's Meeting SDK keys, `ZOOM_SDK_KEY/_SECRET`); `GET /meetings/{id}/zoom-join` = invited
people only, super_admin gets a ZAK = host. Page `components/ZoomRoom.tsx` (`#/meetings?join=<id>`, reminder card
links there) loads SDK 6.10.5 from Zoom's CDN — NOT npm (it needs React 18, we run 19). No ZOOM_* keys = new meetings
can't be created. The page offers ONLY Zoom (owner, 2026-12-12; the API still takes `provider: meet`, old Meet meetings
keep working). Free Zoom ends at 40 min. **2026-12-14:** the meeting window lives in PortalShell (`components/LiveMeeting.tsx`, `lib/liveMeeting.ts`) so switching screens never leaves it (corner mini window); links to the old .html pages open in a new tab while in a meeting. Phones/tablets get an "Open in Zoom app" card first (browser = limited; iPad mic failed). A blue prompt shows until Zoom's 🎧 "Join Audio" is pressed. Do NOT add COOP/COEP (cross-origin isolation) headers: tried 2026-12-14, Zoom then dropped every call ~30 s after joining audio. One Zoom host = one meeting at a time ("Already has other meetings in progress"). Verified live 2026-12-11: create, join as host, leave, cancel deletes on Zoom. Agents go Offline
themselves; recordings are added by hand to Training. Tests: `tests/unit/test_meetings.py`,
`.localpreview/verify-meetings.mjs` (against :8000, serve.py has no WebSockets).

## Second sign-in step — `app/auth/mfa.py` (2026-12-14, migrations 101 + 103)

**super_admin = texted code** (Stan: no app), **dev = authenticator app only** (our developer is outside the US —
US texting can't reach him), everyone else password only. `/auth/login` answers `mfa_required` + `mfa_method`
(sms|app) + a 30-min ticket; `POST /auth/mfa/verify` gives tokens marked `"mfa": true` — a super_admin / dev token
without it is refused everywhere (`security.signed_out`). 5 wrong codes = password again.
- **Texted code:** 6 digits, 10 min, once, to `users.preferences.personal_phone` (US only; Settings → Users →
  **Sign-in phone**, super_admin/dev only for a super_admin; a profile save never changes it). Not re-texted within
  30 s. Provider = Settings → Texting first, then the other (`mfa.send_code` — the ONE deliberate fallback; skips
  Pause/cap/DNC). No phone / nobody could send = "contact the developer": `scripts/login_code.py <email>` prints the
  waiting code (`--phone` sets the number). Stored encrypted (`mfa_code_enc`). Simulated sends log the code (non-prod).
- **App (dev):** TOTP, QR at first sign-in (`mfa_secret_enc`, `mfa_enabled_at`, `mfa_last_step`), no backup codes;
  lost phone = `scripts/login_code.py <email> --reset-app`.
- Dev accounts are hidden from Settings → Users and the Agents page.
Always on in production; `SUPER_ADMIN_MFA=false` turns both off elsewhere (tests/conftest does). The local `.env` has
REAL texting keys — test a super_admin sign-in on an API started with blank TELNYX_* / ENGAGE_SMS_* vars.
Tests: `tests/unit/test_super_admin_mfa.py`.

## Contacts — `app/contacts/`, page `pages/Contacts.tsx` (2026-12-14, migration 100)

Two tabs. **People** = phone book (admin-class); Edit / Delete always visible (iPad has no hover).
**Websites & passwords** (`components/SiteLogins.tsx`, `/contacts/logins`, super_admin + dev ONLY):
name, link, username, password, notes. Password stored encrypted (`site_logins.password_enc`,
`security.encryption`), never in the list — only `GET /contacts/logins/{id}/password`, audited
(`reveal_password`); audit rows never hold the password. Edit with a blank password = kept.
Tests: `tests/unit/test_site_logins.py`.

## Agents — `app/agents_admin/`, page `pages/Agents.tsx` (Stan, 2026-12-06, migration 087)

super_admin (+ dev) sees every active user but himself (legacy roles "(legacy)"): **right now** (always live)
— Offline / Waiting / On break (since) / On a call (who, how long, Auto / Power / inbound / by hand) /
Dialing / Finishing a lead (hung up, choosing the result; same rule as `cold_dialer.engine.agent_capacity`) /
Working a pool lead / Listening in; **portal page** + last seen; and stats for a period (Today / Yesterday /
week / month / custom, Eastern, `voice_dialer.service.period_bounds`): calls (dialer + manual), talked, talk
time, sales logged (households) / calls marked Sale, appointments, break time, ≈ finishing time, leads taken.
Click = drawer with their calls (recordings) and breaks.
- **On break = status AWAY only** (Stan, 2026-12-09: "On break · 18h" on agents taking calls). `qs.leave`,
  `join` and `set_ready` from Offline end an open break (`qs.close_break`); the reaper (every dialer tick)
  closes any open break whose agent isn't AWAY.
- **Presence:** `apps/frontendall/presence.js` POSTs `/presence` (path + hash, title, visible) on load,
  hashchange, tab show/hide, every 30 s while visible → `user_presence` (one row per user; a background tab
  doesn't overwrite a fresh visible one). Older than 2 min = "not on the portal". Loaded by `prefs-extras.js`
  and `sms-ui/index.html` (bump its `?v=` in both).
- **Listen any time** (`POST /agents-admin/agents/{id}/listen` → `monitor.start_agent`; ends with the usual
  `/voice/dialer/monitor/{id}/end`): a `voice_monitors` row with `agent_user_id` (attempt_id NULL between
  calls). Muted in the agent's own room (`conversation_name`) between calls, in the call's room during one.
  Following: the agent leaving their room for a call ends it → the listener's TeXML `<Redirect>`s to our
  answer URL → placed where the agent is now; a call ending moves the listener back (`end_for_attempts` →
  `_follow`, never left in the call room — it must empty for the recording); the dialer tick (`sweep`)
  fixes any miss and ends the session when the line closes. No line (SMS leads / offline) = "No phone line
  open"; a manual (Dial drawer) call has no room = can't be heard. Agents are not told (owner). Whisper only
  while on a call. The real carrier path (Redirect after a room ends, transfer of the listener's leg) is
  UNVERIFIED live — the simulator only fakes the answer. Tests: `tests/unit/test_agents_admin.py`.

- **Log out + Leads / Dialer** (Stan, 2026-12-10, migration 097, `voice_dialer/signout.py`): a **Log out**
  on every row (and the Auto Dialer's agents box, same route) signs the person out of the WHOLE portal:
  offline + `users.signed_out_at` → every token issued before it is refused (`core.security.check_signed_out`,
  in every token check incl. `/auth/refresh` and the socket; tokens carry a float `iat`). On a call / dialing /
  finishing a lead / working a pool lead it WAITS (`sms_queue_agents.logout_pending_*`, row shows "Logging out
  after this call" + Cancel) — `signout.sweep` (every dialer tick; saving a result ticks) runs it once free.
  Never cuts a call (Hang up does that) — except **Force log out** (2026-12-15, `force: true`, both pages): hangs up
  their live dialer / Dial-drawer call(s) and signs out at once; a held lead goes back to the pool, no result. Socket `auth:signed_out` sends open tabs to login, which shows who + note.
  **Can use** per agent (`work_allowed` both | sms | dialer, `work_allowed_until` = next Eastern midnight for
  "today", NULL = until changed): Join refused for Dialer-only, `/voice/dialer/ready` 403 for Leads-only, the
  pool never offers Dialer-only agents, an idle agent in a turned-off system is taken offline; Lead Manager shows
  only the allowed card(s) (`/sms/queue/status` `work_allowed`). Tests in `test_inbound_calls.py`.
  A refused switch shows the reason in Lead Manager (never silent). Old tabs: `lib/freshBuild.ts` compares
  `/sms/index.html`'s script with the running one every minute and reloads only when no line / call / listen-in
  is open and nobody is typing; else a "Reload" bar.
- **Hiring documents** (Stan, 2026-12-07, migration 090 `agent_documents`): "📁 Documents" next to each
  person → drawer (`DocumentsDrawer`): upload any files (≤ 25 MB each, ≤ 20 at once; S3 when configured,
  else inline), open / download (`/agents-admin/documents/{id}/file?token=…&download=1`, super_admin +
  head + dev only), remove = hidden, bytes kept. Their onboarding application files (ID, FFM, agreement,
  W-9, onboarding doc via `HireeOnboarding.created_agent_user_id`) are listed read-only below
  (`agents_admin/documents.py`). Tests in `test_agents_admin.py`.

## Power Dialer (super_admin + head; was "Cold Calling") — `app/cold_dialer/`, page `/sms/#/cold`

Manager's "Dialer Logic" PDF (2026-11-22). Lists we NEVER texted, uploaded as CSV and
dialed by the portal. **Separate from the YES Auto Dialer** (own tables `cold_lists`,
`cold_leads`, `cold_dialer_settings`, migration 077); calls are `voice_call_attempts`
rows with `cold_lead_id` (outbound = our dial, inbound = they rang us back), so
recordings, listen-in and the agent screen pop are shared. Agents take them in Lead
Manager on the Dialer when an admin put them on Power Dialer (or Both). Rules live as pure functions in `schedule.py`.
- **Pacing** (`engine.py`, runs after the YES dialer in `service.tick` — YES first):
  agents taking calls (free or busy) × lines per agent, capped by "Most lines at once" (default 3, migration 079; never over 5); eased off at 2% / 1 line
  per agent at 3% abandoned (per list, 30 days, our dials only). Queue = everyone on
  hold: 1 waiting → 1 line, 2 → none and ringing cold lines hung up (that dial is given
  back); anyone who rang US waiting → no dialing. A 3rd answer in a race hears a short
  sorry (abandoned).
- **YES replies first** (Stan, 2026-12-08/09: YES leads sat "Ready now · Next free agent" while
  the Power Dialer dialed): **every dialer agent takes YES calls**, Power-Dialer-only ones too
  (`service.takes`; claim order `_MODE_RANK`: Auto-only, Both, Power Dialer; cold calls still never
  go to Auto-only agents). `engine.reserve_for_yes` keeps as many Power Dialer agents off cold lines
  (free + pre-dial) as `service.yes_demand` (YES calls ringing + due, in-hours READY_TO_CALL leads)
  needs beyond the free Auto-only agents; a texting caller on hold always pauses cold dialing. A
  Power Dialer answer on hold doesn't stop the YES dialer.
- **Per person** (Stan 2026-12-11, spam-risk review, migration 098): ONE dial = one attempt (`dials_per_day`
  setting 1, 2 or 3 in a row), **2 attempts a day ≥ 3 h apart** (`schedule.ATTEMPTS_PER_DAY` / `LATER_GAP_HOURS`,
  `cold_leads.day_sets`; a rejected/busy call ends the day), each attempt an hour of THEIR day not tried before; 9 am–8 pm client time (all
  zones of the state) → **11 hourly slots**, not 12 (8 pm can't be dialed) → recycle
  queue (page: "Dial all again"). Voicemail (AMD always on) = hang up, next dial.
- **Caller ID** (`engine.caller_id_for`, Stan 2026-12-11): a new person gets a number from their state (any
  if we have none there) and then ALWAYS that number; replaced only if it's no longer ours or resting. Their
  number at today's cap = they wait for tomorrow (`sticky_full`). **Numbers take turns** (Stan 2026-12-15,
  `NumberBook.pick`): a new person gets the number whose last dial is oldest (never dialed first; under cap,
  not resting) → 1, 2 … last, 1 …, never back to back; the Auto Dialer's `service._caller_id` uses the same order.
- **Number protection + laws** (spam-flag research, 2026-11-24, migration 081): each caller ID has a
  daily cap (`number_daily_cap`, 50, max 200 — Stan 2026-12-10, migration 096; counts every dialer) with warm-up (new number 20/day →
  full cap over 14 days) and can be rested (`engine.NumberBook`, `POST /cold/numbers/rest`); a
  rejected/busy call ends the day's attempt (no 3 s redial); `dials_per_day` 2 or 3; FL/OK leads get
  ≤3 dials per rolling 24 h incl. callbacks (`schedule.wait_for_24h_limit`); a list dials only within
  31 days of its national DNC check (`cold_lists.dnc_checked_on`, `POST /cold/lists/{id}/dnc-check`);
  Medicare rows are skipped on upload (`lists.is_medicare`). "Our numbers" panel = calls/cap +
  2-day vs 2-week answer rate (`schedule.looks_flagged`). A SignalWire / Telnyx switch shows each carrier's numbers
  (`lists.numbers_by_carrier`); only the calling carrier's are dialed (others view-only).
- **Agents on a call** (Stan 2026-12-10, migration 094 — was 5-7 / 13+ since 083; `engine.agent_capacity`,
  `schedule.predials`): free agents get full lines; an agent ON a call gets ONE pre-dialed line from 15 min
  until 20 min, none after 20 (every agent past 20 = no dialing until one is free); hung up but still
  marking the disposition = nothing until it's saved (disposition triggers the dialer). Minutes are
  settings (Pacing → "Agent on a call"); the 20+ min alert pill stays, the call is never cut.
- **Answer** (`calls.py`): free agent → bridged; else the PDF's hold message within 2 s
  + music + press 9 opt-out. Someone we called ringing back hears rule-12 wording.
  Queue order (`inbound.queue_order`): texting callers, then cold callbacks, then dialer
  answers. **5 min on hold** → status AUTOMATION (out of the queue) + keypad call-back
  offer (1 hour / 2 later today / 3 tomorrow am / 4 tomorrow pm); a key press = their
  authorization (`callback_choice`, `callback_consent_at`); CALLBACK leads are dialed
  before new sets. Abandoned = a person answered and never reached an agent.
- **Agents per list** (Stan, 2026-11-30, migration 084 `cold_lists.agent_ids`; NULL = every Power
  Dialer agent): chosen on upload (picker after choosing the file) or a list row's **Change**
  (`POST /cold/lists/{id}/agents`). A list is dialed only while one of ITS agents has room
  (`engine.AgentBudget`, used only when some list has agents set), and its answers / callbacks /
  held callers go only to them (`_claim_agent(allowed=)`, `engine.allowed_agents`). The agent must
  still be on Power Dialer or Both. `medicare_ok` (upload checkbox: permission to contact) keeps
  Medicare rows.
- **Pickup = straight to the agent, detector is a hint only** (Stan, 2026-12-18 — the gate hung up on real people:
  Dec 11-17 only 7% of answers judged "person", 71% "machine" mostly 1-2 s after pickup, 22% "unknown"; real
  conversations per answered call fell 5.8% -> 2.4%). `calls.on_answer` puts every pickup through at once (free agent
  or hold), card at once (`card_wait` = 0); the detector (async, `signalwire.HINT_AMD_TUNING`, `create_call(hint_only=True)`)
  only sets `voice_call_attempts.amd` -> `attempt_dict.amd` -> call dock "Likely voicemail" (orange Voicemail button) /
  "Quiet line · say hello" (`AgentLine.tsx`). It NEVER hangs up, on hold either (`AMD_ON_HOLD`: hanging up by itself
  while held = voicemail). Agent taps **Voicemail** = disposition VOICEMAIL -> call ended, back into the plan
  (`requeue_voicemail`), next call. Not affected by `VOICE_HUMAN_GATE`.
- **One history per phone number** (Stan, 2026-12-06, migration 089): upload looks up the newest
  earlier cold lead with the number (any list, removed too: `lists._history` / `carry_over`) — never
  dialed = new; talked to an agent within `schedule.TALKED_DAYS` (30) = skipped (`skipped.talked`);
  else hours/days tried, today's attempt and caller ID carry over (`continued`; a cut-short attempt =
  `finish_set`, all hours tried = RECYCLED). On another live list (READY/DIALING/CALLBACK/RECYCLED) =
  duplicate. FL/OK 24 h count and the kept caller ID go by phone number (`engine._recent_dials`,
  `_last_number`). **Undo remove** (`POST /cold/lists/{id}/restore`, removed lists of the last 30 days
  in overview `removed_lists`): back PAUSED, people uploaded again since stay out. **Dial again**
  (`POST /cold/lists/{id}/dial-again`): the whole list over, refused while anyone is `never_dialed`;
  keeps `set_date` (once a day) and skips talked-within-30-days / DNC / sold.
- Agent marks Voicemail on a cold call → back into its plan (`requeue_voicemail`).
- Tests: `tests/unit/test_cold_dialer.py` (local Postgres, rolled back). Simulator works
  (start the API with blank TELNYX_* vars).

## HealthSherpa authorizations — `app/hs_auth/`, `apps/hs-extension/`

Gets a client's 2027 CMS authorization in HealthSherpa for an agent.
HealthSherpa has **no API** and blocks non-US access, so a **Chrome extension**
does the agent's clicks inside a logged-in HealthSherpa tab.
- Page `pages/HealthSherpa.tsx`: upload a sheet (.xlsx/.csv: first name, last
  name, DOB, state, optional phone/email — cleaned in `sheet.py`: no punctuation,
  MM/DD/YYYY, state code; bad rows = "Fix data"), press **Start**, confirm consent.
- Extension (`hs.js`): Search Marketplace → name/DOB/state + consent boxes →
  Plan Year 2027 row with matching DOB → Add to clients → Include consent →
  Text link → waits (Refresh status, one resend on expiry) → Finish. It finds
  everything by **visible text**, not screen position, and stops with a reason
  on anything unexpected (no 2027 row, two matches, phone differs from the sheet,
  already in clients, logged out → waits for login).
- The CLIENT authorizes on their own phone — never automated.
- Statuses: PENDING, IN_PROGRESS, LINK_SENT, AUTHORIZED, NOT_FOUND, NEEDS_REVIEW,
  EXPIRED, FAILED, CANCELLED, INVALID. Limit `HS_AUTH_DAILY_LIMIT` (20 per agent
  per Eastern day), one client at a time. The extension reports with a one-job
  token, never the portal login.
- Build the agent zip: `scripts/build-hs-extension.sh` (live host
  `portal.iagplans.com`, localhost stripped). Bump `version` in `manifest.json`
  AND `common.js` on every change.
- **Learned from the first live run (2026-11-13):** `healthsherpa.com/` sends a
  logged-in agent to the PUBLIC consumer page (no "Search Marketplace" menu), so
  the extension opens `/person_search?use_case=fetch&_agent_id=<id>` directly
  (the agent id, e.g. `stanley-loseille-pklxww`, is learned from any HealthSherpa
  URL and kept in `chrome.storage.local`). Setting an input's `.value` by script
  looked filled but HealthSherpa's form threw the names away — fields are typed
  with `document.execCommand("insertText")` (the browser's own, trusted typing)
  and re-checked right before Search. Florida can be preselected. On any page
  that doesn't look as expected the extension sends a value-free description of
  the form (`diag`) that shows in the client's History ("diagnostic") — use it to
  fix selectors.
- Test: `.localpreview/fake-healthsherpa/server.py 8443` + `.localpreview/verify-hs-extension.mjs`
  (`ONLY=Naji` runs one client). The fake copies the behaviour above.

## HealthSherpa text campaigns — `app/hs_auth/campaigns.py` (migration 068)

The **Text campaigns** tab on the HealthSherpa page (`components/hs/HsCampaigns.tsx`) —
the page's DEFAULT tab; the other one is "Manual start (no texting)".
**Completely separate from the Auto Dialer's text campaigns** — own tables
(`hs_text_campaigns`, `hs_campaign_texts`, conversation columns on
`hs_auth_requests`), and its replies are **never dialed, pooled or made into a lead.**
No Google Sheet: every client's details, texts and status are on the page, with
**Export to Excel (CSV)** for the closer.
- Flow per client (`hs_auth_requests.convo`): blast → any non-negative reply →
  the follow-up — Stan's approved `FOLLOWUP_TEXT` by default, **editable per campaign**
  (`hs_text_campaigns.followup_text`, migration 073, New campaign + Settings, "Reset to
  approved text"; NULL = default) — an approved exception to "one text per person",
  HealthSherpa campaigns only → wait 10 min
  (`NO_ANSWER` after; a late answer still counts) → any non-negative answer =
  "Company they're renewing" → queued (status `PENDING`) → **auto mode** runs it
  → **MAIN text first** (owner's Authorization Texts spec 2026-11-17, `auth_texts.py`: "You will
  get another text that starts with: "Your agent {agent_name} with Insurance Alliance
  Group..." 1. Open… STOP to opt out", line breaks kept) — the extension reports `pre_link`, the
  server sends it (`campaigns.pre_link`) and answers `wait_s` (`HS_PRE_LINK_WAIT_SECONDS`,
  default 45; spec 30-60) — then the extension presses "Text link" → ONE reminder at 10 min
  (approved spec wording, ON by default, NO STOP line, also after auto mode moved on while the
  15-min link lives, never for email clients; migration 076) → **at 10 min the extension
  stops waiting** (owner, 2026-11-15: one client at a time, max 10 min) and reports
  `UNCONFIRMED` ("Check in HealthSherpa" — the link still works until HealthSherpa's
  15 min; a person checks and presses **Mark authorized**, `POST
  /campaigns/clients/{id}/authorized`) → the next client starts. The job carries
  `link_wait_minutes` (= campaign `expire_minutes`, 3–15, migration 074 sets 10/5);
  the tick only backstops it (+2 min) if the extension went quiet. No resend unless
  the campaign setting says so. More throughput = more HealthSherpa agent accounts,
  never parallel clients. STOP / no / abuse / wrong number at
  ANY point → Do-Not-Call (same reasons as the dialer), texts cancelled, any
  queued or running HealthSherpa job cancelled. "Fix data" rows aren't texted.
- **Reply routing:** `voice_dialer/service.on_inbound_sms` calls
  `hs_campaigns.on_inbound` FIRST. It owns the reply when our newest text to that
  number (last 30 days) was a HealthSherpa campaign text; a newer dialer text
  takes the number back. Not wrapped in try/except on purpose — falling through
  to the dialer would CALL someone who only agreed to a link.
- **Sender is shared, not copied:** `voice_dialer/campaigns.py` exposes the safety
  pieces (`senders`, `sender_for`, `claim_number`, `in_hours`, `dnc_digits`,
  `sent_today` — which counts these texts too — `daily_cap`, `failure_action`).
  **Hours (owner's rule, 2026-11-13): only the BLAST waits for 8 am–8 pm client
  time.** Once a client replies they're talking to us, so the follow-up, the
  HealthSherpa lookup + link, the reminder and manual texts go immediately, any
  hour — speed is what gets a 15-minute link authorized. Pause stops blasts + reminders; Stop cancels
  unsent blasts; conversations already started always finish.
- **Auto mode = the portal tab drives it.** The campaign's HealthSherpa agent
  (Stan — clients authorize HIS account, so he closes the sale) leaves the page
  open with **Auto mode** on; `components/hs/useAutoMode.ts` calls
  `POST /hs-auth/auto/next` every 5 s and hands the job to the extension like
  Start. The server still enforces the daily limit, one client at a time and
  hours, and writes the consent to the job history (the client's YES + answer
  with times). Extension ≥ 1.1.0 shows auto mode in its popup (Turn off there too).
- **Manual texts + "Needs reply"** (migration 069): the client window is one
  conversation (texts + key HealthSherpa moments in time order) with a message
  box — `send_manual` → kind `MANUAL`, `sent_by`, same sender/number, DNC
  blocked. **Owner's rule: only HESITATION pauses** (`looks_hesitant`: "how did
  you get my number", "not right now", "already have an agent", "why do you
  need this"…) → `needs_reply`, not queued (at the blast stage: no follow-up).
  Any other reply moves forward even with a question in it — "Oscar, is this
  free?" queues HealthSherpa with company "Oscar" (`company_from`) AND sets
  `needs_reply` for a person to answer later; any non-ack text after they're
  queued also sets it. Plain no / STOP / scam = Do-Not-Call as always. Sending
  a manual text or "No reply needed" clears it. "Needs reply" outranks every
  stage but Opted out (one count per client) and has a red badge in the header.
- **Sending number by state:** `vc.sender_for(..., state=)` picks one of our
  numbers whose area code (`app/core/area_codes.py`) is in the client's state
  (a Texas list goes out from Texas numbers); no number for that state = any
  number. The number a client already heard from always wins (sticky).
- **Re-text no-replies** (`retext`, kind `RETEXT`): one more text to clients
  still at `BLAST_SENT` who never texted back — not within 1 h of their last
  text, at most `RETEXT_MAX` (3) per client per 30 days (`RETEXT_WINDOW` — then
  it resets; only opting out ends it), same number as before, honours
  Pause/Stop and their texting hours like the blast.
- **Automation status panel** (`components/hs/HsAutomation.tsx`, `GET /hs-auth/campaigns/status`
  → `automation_status`): a SLIM bar at the top of the tab, polled every 5 s (owner
  rejected a big tile dashboard as "messing the screen"): one health line (Working /
  Needs attention / Blocked · auto mode · texting hours); alerts ONLY for things a person
  must act on (LOGIN, AUTO_OFF with clients waiting, STUCK, carrier PAUSED, CAP, LIMIT,
  NEEDS_REPLY) each with one button; clickable CHIPS (No reply, Replied YES — stage
  `YES` = `yes_at` set, any stage — HealthSherpa queue, Working now, Link sent, Opted
  out…) that open a drawer list (`StageListDrawer`, export per list; Working now opens the
  lead itself); today as a funnel; Details ▾ for hours per state / extension / problems.
  Login wait = a popup with sound + desktop notification on any tab of the page.
  Auto mode is "seen" via `hs_auto_heartbeats` (migration 070): every `/auto/next`
  poll beats (extension version, tab hidden); `/auto/off` on turning it off; not seen
  for 150 s = off (closed tab / asleep PC).
- **Text one client** (`POST /hs-auth/campaigns/add-client` → `add_client`): type in ONE
  client (name, DOB, state, mobile; same cleaning as a sheet) → a queued `BLAST` text with
  its own (editable) message, then the normal flow. Goes into a chosen campaign or the shared
  "Manual entries" campaign (one per HealthSherpa agent, created on first use). The first
  text still honours their 8 am–8 pm hours, Pause and DNC; the bulk blast skips rows that
  already have their own queued BLAST, so nobody gets it twice.
- **Archive** (its own button, NO dialog, ⓘ explains it; migration 072 `archived_at`): ONLY
  hides the campaign card from the list (owner: "just to make the UI clean") — it keeps
  texting, replying, running HealthSherpa, counting; its clients stay in the table.
  "Show archived (N)" (top right of the campaigns box) shows them; Unarchive brings one back.
- **Remove** (campaign row, managers): a draft is deleted; a campaign that texted is
  soft-removed (`hs_text_campaigns.deleted_at`, migration 071) — stopped, queued texts and
  HealthSherpa jobs cancelled, campaign + clients hidden. Its texts are KEPT on purpose so
  a late reply is still HealthSherpa's (`hs_saved_removed`: saved, nothing sent, never
  dialed; STOP still = DNC). Never hard-delete a sent campaign's texts.
- **File check** (`POST /hs-auth/campaigns/check` → `check_file`, nothing saved): runs as
  soon as a file is chosen — mandatory columns First/Last Name, DOB, State, **Phone**
  (a file without Phone is refused, also in `create`), ready / fix-data / no-phone /
  duplicate / DNC counts and the problem rows. Run + Save as draft stay disabled until OK.
- **Message library** (`components/hs/hsTemplates.ts` + `HsTemplatePicker.tsx`): the
  approved "Final Texts — Double Filter Checked" **v3** texts (ACA/Tax open "[Name],", Medicare
  "Hi [Name],", brand + STOP at the END; no picture/MMS) + two texts Stan added 2026-11-17
  marked NOT FILTER-CHECKED; styled like the PDF; picking one fills the editable message box
  (New campaign + Re-text, and the Auto Dialer). Plain characters only — no curly quotes.
- **{agent_name} rule** (`auth_texts.agent_name_for_sms`): <= 20 chars, else whole words in 17
  + "..." (three dots, never "…"), accents stripped; a non-GSM or > 306-char text falls back to
  "Your agent... with Insurance Alliance Group...". Name = the campaign's HealthSherpa agent.
- **Spam pause:** ONE carrier spam refusal (40002/40003) doesn't pause a HealthSherpa
  campaign (owner: "if messages are going, no need to show carriers blocking") — only
  `SPAM_PAUSE_MIN` (5) of the last `SPAM_WINDOW` (20) texts. The reason shows only while
  PAUSED; Stop clears it. (The Auto Dialer's own campaigns still pause on the first.)
  The pause banner has **✏️ Change message** → Settings (approved-text library + length,
  "Goes to the N not texted yet") → **Save & resume** (disabled until the message changes).
  Unsent blasts use the campaign's CURRENT template at send time.
- **Insults = abuse** (owner, 2026-11-16): `replies.ABUSE_PATTERNS` (shared by the dialer and
  these campaigns) also catches insults/slurs ("ur gay", stfu, dumbass, piss off, kys…) as
  whole words → Do-Not-Call. Tests list ordinary words that must NOT match.
- **Wrong phone → email** (owner, 2026-11-16; migration 075, extension 1.1.5): in a campaign job
  (`email_fallback`), when HealthSherpa's mobile differs from the sheet (or is missing) the
  extension copies the email from HealthSherpa's "Email link to …" button and reports
  `EMAIL_CHECK` (+`hs_email`; no email = NEEDS_REVIEW, skipped) and auto mode moves on. The tick
  texts `EMAIL_ASK` ("is <email> still your current email?" — conversational, owner: rare, no
  10DLC template); YES within `EMAIL_WAIT` (10 min) → `EMAIL_NOTE` ("check <email> … from
  HealthSherpa, sent for <campaign's HealthSherpa agent>") + status PENDING with
  `send_by="email"` → the next run opens the client via **View in Dash → profile "Resend
  authorization" → Email link** (verifies the same email). A plain "no" = skipped (NOT DNC);
  STOP / abuse still DNC; a DIFFERENT email = skipped + needs_reply (changing contact info is a
  ~30-min human job — owner); no answer = NEEDS_REVIEW `email_unconfirmed`, a later YES still
  counts. Email only — the phone is never changed. The second run counts toward the daily
  limit. Real HealthSherpa's profile button for the email run is UNVERIFIED (the fake has
  "Resend authorization"); if it differs the run stops with a `diag`. Fake: last name `Mailer`.
- Extension 1.1.7: in a campaign job, `textFirst()` before "Text link" (asks the portal for the
  MAIN text, counts down `wait_s`). Local e2e: run the API with `HS_PRE_LINK_WAIT_SECONDS=3`.
- Extension 1.1.6 (seen live 2026-11-16): HealthSherpa's waiting window says **"Refresh"** (not
  "Refresh status") and hides "Resend by email / text" behind **"Show resend options"** — the
  extension accepts both labels and opens the options first. The fake copies this.
- Extension 1.1.4: **ONE HealthSherpa tab** for every client — reuses the last job's tab,
  else any open HealthSherpa tab (the agent's logged-in one), else opens one; extra
  HealthSherpa tabs the extension itself opened (`iagOpenedTabs`, session) are closed, the
  agent's own never; the working tab stays open between clients.
- Extension 1.1.3: HealthSherpa's **State** field is a type-to-search combobox — the
  extension types the name, keeps the list open, clicks the option (keyboard fallback,
  then the 2-letter code). The fake has all three kinds: `FAKE_STATE=combo|datalist|select`.
- Who: view = managers + the campaign's HealthSherpa agent; create / start /
  pause / stop / settings / manual texts = super_admin, admin, head (`CAMPAIGN_ROLES`;
  the campaign's HealthSherpa agent may also text).
- Timers: Celery beat `hs-campaign-tick` (5 s); locally the page's poll ticks.
- Tests: `tests/unit/test_hs_text_campaigns.py` (uses local Postgres, rolled
  back). End to end: `.localpreview/verify-hs-campaigns.mjs` — start the API with
  `TELNYX_API_KEY= TELNYX_TEXML_APP_ID= TELNYX_FROM_NUMBERS=` so the simulator
  sends nothing real (the local `.env` has REAL Telnyx keys).
