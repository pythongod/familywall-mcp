# Build progress

Resumable state for this project. A new session should read this file, then the
outputs of the last completed row, and continue at the first row that is not
`done`. See [implementation plan](implementation-plan.md) and
[task cards](tasks.md).

Current branch: `claude/integrate-upstream-0.2` (0.2.0 plus the single-event
calendar and list-edit extensions below).

## Delivery target for this pass

Local **stdio** MCP server plus hosted multi-user OAuth (P5) and Docker/HTTPS (P6).
The stdio server is live-verified (2026-09-14). Hosted mode is complete and tested
against the ASGI app directly but not yet verified against a real Claude/ChatGPT
custom connector over HTTPS; see compatibility table below.

## Phase status

| Phase | Task | Output | Status |
| --- | --- | --- | --- |
| P0 | 00A/00B/00C contracts, calendar, ADR | `docs/contracts/`, `docs/decisions/0001-auth-and-sdk.md` | done |
| P1 | 01A/01B foundation and offline harness | PR #1 | done |
| P2a | **02P read-only live probe** | contracts + `docs/compatibility.md` updated; commit `2323362` | **done 2026-09-13** |
| P2b | 02A transport, envelope, login | `familywall/wire.py`, `familywall/client.py` | **done**: `01e6ba8` |
| P2b | 02B discovery, family context, session lifecycle | `familywall/discovery.py`, `services/session.py` | **done**: `4ce6815` |
| P3 | 03A list wire adapters | `familywall/lists.py` | **done**: `7a655d5` |
| P3 | 03B list selection and mutation service | `services/lists.py`, `storage/memory.py` | **done**: `1382d8f` |
| P3 | 03C shopping MCP tools | `tools/` | not started |
| P4 | 04A calendar adapters and local ranges | `familywall/calendar.py`, `services/ranges.py` | **done**: `e4170c2` |
| P4 | 04B weekly overview service | `services/calendar.py` | **done**: `3effb9a` |
| — | 05 adapter, MCP tools, stdio server | `services/transport.py`, `tools/`, `server.py` | **done**: `69a0951` |
| — | **Live stdio check, read-only** | verified 2026-09-14 | **done** |
| P3 | **Live write check (create, move, delete, check)** | `taskcreate`/`taskmove`/`taskdelete`/`set_list_item_checked` all live-verified; see contracts/familywall.md | **done 2026-09-14** |
| — | stdio server entry point and local smoke test | `server.py`, `cli.py` | not started |
| P5 | OAuth + static multi-user config | `auth/provider.py`, `OAuthSqliteStore`, `FAMILYWALL_USER_<N>_*` env vars | **done**: `config.py`, `auth/provider.py` implemented and unit-tested; live-verified via ASGI tests with fake credentials |
| P6 | Containers and HTTPS | `Dockerfile`, `docker-compose.prod.yml`, `Caddyfile.example` | **done**: `uv sync --frozen --no-dev` (the Dockerfile's install step) and the resulting `familywall-mcp serve` process were run directly and answer `/health`; `docker build`/`docker compose` itself was not run (no Docker available in this environment) — verify a real image build before relying on it in production; not yet verified against real Claude/ChatGPT over HTTPS |
| — | **`create_calendar_event`** (timed, non-recurring, assigned to the signed-in member) | `familywall/calendar.py`, `services/calendar.py`, `services/ranges.py`, `tools/registry.py`; [handoff](handoffs/10-create-calendar-event.md) | **done**: live-verified 2026-09-25 (create, readback `confirmed`, cleanup delete) |
| 09B | Member resolver, `list_family_members`, assignment read models | `services/members.py`, `familywall/calendar.py`, `familywall/lists.py`, `tools/registry.py`; [handoff](handoffs/09b-member-resolver.md) | **done 2026-09-25**: offline, unit-tested (449 passing); live-verified 2026-09-25 (read-only parse of real events and list items; `list_family_members` in slice G) |
| — | **Brief 09 slice D — generalized receipts and in-place SQLite migration** (`resource_id`/`action`/`rejected`, legacy-schema migration, `create_calendar_event` records refusals as `rejected`) | `models.py`, `storage/sqlite.py`, `services/lists.py`, `services/calendar.py`; [handoff](handoffs/09d-receipts-migration.md) | **done, offline**: 21 unit tests added/updated (R1–R14), full check suite green |
| 09C | Attendees (`assigned_to`, default everyone) and the default reminder on `create_calendar_event` | `familywall/calendar.py`, `services/calendar.py`, `services/principal_context.py`, `server.py`, `tools/registry.py`; [handoff](handoffs/09c-calendar-attendees.md) | **done**: 488 passing (C1–C15); live-verified 2026-09-25 (everyone and named modes both `confirmed`, reminder read back, events deleted) — next: slice E |
| 09E | `set_calendar_event_attendees`: narrow attendees-only update, refusing unsafe events before any write | `familywall/calendar.py`, `services/calendar.py`, `tools/registry.py`; [handoff](handoffs/09e-set-event-attendees.md) | **done**: 524 passing (E1–E13); live-verified 2026-09-25 in slice G |
| 09F | List assignment: single-call `taskcreate2` `add_list_item` (supersedes create-then-move, [ADR 0003](decisions/0003-single-call-add.md)) and the new `set_list_item_assignees` | `familywall/lists.py`, `services/lists.py`, `models.py`, `tools/registry.py`; [handoff](handoffs/09f-list-assignment.md) | **done**: 518 passing (F1–F14); live-verified 2026-09-25 in slice G, including everyone on `taskcreate2` |
| 09G | Live acceptance of every brief 09 tool | [handoff](handoffs/09g-live-acceptance.md) | **done 2026-09-25**: all new and changed tools `confirmed` on disposable data; nothing left behind |
| — | **Single-event calendar and list-edit extensions, merged onto 0.2.0**: `get_calendar_events` (ranges up to 62 days, local times, location, description, reminders); `update_calendar_event` (partial) and `delete_calendar_event`, both refusing anything `evtupdateoption`/`evtdeleteoption` reports as part of a series; all-day events and reminders on `create_calendar_event`, defaulting to the creating member's own setting (`settingsgetperfamily`) instead of a fixed 30 minutes; `update_list_item`, `delete_list_item` and `delete_list` with name confirmation; localized names for the built-in lists; `set_list_item_checked` replays an `unknown` receipt as `unknown` | `familywall/calendar.py`, `services/calendar.py`, `services/calendar_writes.py`, `services/list_edits.py`, `services/lists.py`, `models.py`, `tools/registry.py` | **done**: 712 passing, full check suite green; live-verified 2026-10-10 on disposable events and a disposable list (timed and all-day create `confirmed` with attendees and reminders, partial update, reminder replace/clear, attendees switch, item edit/delete, delete confirmation, list delete; nothing left behind) |
| P7 | Acceptance and release | — | not started |

## What 02P settled, and what it changed

The read-only live probe on 2026-09-13 answered every blocking question and
**corrected four source-derived claims**. Full detail is in
[familywall.md](contracts/familywall.md#live-verification--02p-probe-2026-09-13)
and [calendar.md](contracts/calendar.md#live-verified-summary-2026-09-13).

Decisions now binding on implementation:

1. **P4 takes the "consume expanded occurrences" branch.** The server expands
   recurring occurrences. No recurrence library, no local expansion. The
   conditional sub-task in the original plan is cancelled, not deferred.
2. **All-day dates are read verbatim, never timezone-converted.** This is the
   single highest-risk normalisation rule in the project.
3. **Interval bounds are a half-open overlap** (`start < to && end > from`), so
   the boundary adapter is an identity match rather than a correction layer.
4. **`calendarId` is ignored by the server** and is not an access boundary. No
   tool may accept a caller-supplied calendar ID and imply it selects anything.
5. **Auth is `JSESSIONID` cookie + mandatory `tokencsrf` header.** No
   `webset`/`webget`, no analytics cookies, no `deviceId`, no `User-Agent`
   requirement.
6. **Failure envelopes are `aNN.un.un` and `aNN.ex.ex`**, both at HTTP 200.
   Session expiry is `un`/`501`/`NOAUTHENT`, not 401 and not HTML.
7. **`quantity` is not readable.** A tool that writes one cannot verify it, and
   must say so rather than imply success.

## Review findings worth carrying forward

Delegated implementation was reviewed rather than accepted on report. Every task
needed at least one correction round, and three defect classes recurred:

1. **Silently skipped requirements.** 02B shipped `_reauth_and_retry` as dead
   code that nothing called, so the bounded-read-reauth and never-retry-writes
   rules did not exist; 03B deferred four receipt-state-machine criteria to
   "integration testing" that were plain unit tests. Both reported high passing
   test counts truthfully. Numbering the required tests in the brief is what
   made the absences checkable.
2. **Mock-shaped correctness.** 03B called a `taskgetlist` endpoint that does
   not exist; its fake transport accepted it and all 234 tests passed. A green
   mock suite cannot tell you whether the real API would answer. **Every
   endpoint string must be checked against the contract, and the local stdio
   smoke test is the real gate for this phase.**
3. **Exception types that do not match the codebase.** 03B caught the Python
   builtins `TimeoutError`/`ConnectionError`/`OSError`, but the transport raises
   the project's own `TransportError`, which subclasses none of them — so a lost
   write would have propagated instead of yielding `unknown`. Caught only by
   checking the class hierarchy directly.

## How to run it locally

```
FAMILYWALL_MODE=stdio
FAMILYWALL_LOCAL_SUBJECT=<any stable local id>
FAMILYWALL_BASE_URL=https://api.familywall.com
FAMILYWALL_EMAIL=<account email>
FAMILYWALL_PASSWORD=<account password>
FAMILYWALL_ENABLE_WRITES=false
```

Then `uv run familywall-mcp serve`, which speaks MCP over stdio. Sixteen tools
are exposed; the README lists them.

**The write gate is off by default and must stay off until a live write check
has been run deliberately.** With it off, the write tools are still listed but
refuse before any upstream request with `writes_disabled`.

### Live verification, 2026-09-14

A real MCP client drove the server over stdio against a live account. Observed:
initialize succeeded; six tools listed; no tool schema accepts a credential,
subject, principal or family parameter; connection status, lists, list items and
a week overview all returned real data; the resolved timezone was
`Australia/Sydney` from discovery, not a hard-coded default; recurrence arrived
expanded (11 occurrences across 9 series ids in one week). Both write tools
refused with `writes_disabled`, and an endpoint audit of the whole run recorded
only `taskgettasklists`, `tasklist` and `evtlistinterval` — no write endpoint was
reached.

### Live verification, 2026-09-25 — `create_calendar_event`

Authorised by the account owner. The real tool created one disposable timed
event assigned to the authenticated member: `evtcreate` then `evtlistinterval`,
outcome `confirmed`, stored at exactly the requested instant in
`Australia/Sydney`. The event was then deleted by exact ID with `evtdelete`
(`"true"`, absent on readback). Details are in the
[calendar contract](contracts/calendar.md#mutations).

### Probe A1, 2026-09-25 — calendar attendees and updates

With the owner signed in to the web app, its own `evtcreate`, `evtupdate` and
`evtdelete` forms were captured (masked), and a partial `evtupdate` and a
daylight-saving create were scripted. Five disposable events were created and
all were deleted. Findings are in the
[calendar contract](contracts/calendar.md#probe-a1--the-web-apps-own-forms-2026-09-25).

### Probe A2, 2026-09-25 — list assignment

The web app's own `taskcreate2`/`taskupdate2` forms were captured (masked), and
partial-update, move and single-call-create checks were scripted. Four
disposable items were created and all were deleted. Findings are in the
[FamilyWall contract](contracts/familywall.md#probe-a2--list-assignment-and-the-2-endpoints-2026-09-25).

## Still `pending-live`

Recorded so they are not quietly dropped:

- **`taskmark` response shape** — its *effect* is live-verified (2026-09-14:
  check and uncheck both took effect, confirmed by readback, with an explicit
  `false` honoured), but its returned payload was never inspected. Low value to
  close: the service re-reads the list to confirm state either way.
- Calendar writes: `evtupdate` on an all-day event, and anything recurring
  (both refused or untested; a kept `where`/`description` is verified).
- Multi-family discovery shape — the probe account has one family, so the
  single-family refusal must fail closed on anything unexpected.

## Backlog

- **Recurring events (investigated 2026-10-10, not built).** The public web
  bundle registers `evtdelete(option, eventId)` and `evtupdate(option, …)`, and
  the web app's dialogs offer "only this event" (`OnlyOne`), "this and all
  following" (`OnlyAfter`) and "all" (`All`); `evtupdateoption` and
  `evtdeleteoption` already return those options per occurrence (live-verified
  2026-09-29). Next step would be a live spike on a disposable weekly test
  series: `evtdelete option=OnlyOne` on one occurrence, confirm the siblings
  remain and the index shows up in `recurrencyDeletedOccurence`, then the same
  for `evtupdate`. Creating series (`recurrency`, `recurrencyInterval`,
  `byDay`, `byMonthDay`, `recurrencyEndDate`) is a separate, later step.
- **Low priority:** a create-list tool (`taskcreatelist` is live-verified, used
  only by tests so far) and a move-item tool (`taskmove` is live-verified).
- **Upstream:** whether to propose these extensions to `ryanhunt/familywall-mcp`
  as a PR is open.

## Resume instructions

1. Read this table and the two contract files' live-verified sections.
2. Check `git log --oneline` for the last landed commit.
3. Continue at the first row that is not `done`. Each delegated task has a
   self-contained brief in `docs/briefs/` and a handoff in `docs/handoffs/`.
