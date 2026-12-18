# Changelog

All notable changes to Attacca are recorded here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
The `0.x` series makes no semantic versioning promise, and only the latest
`0.5.x` receives fixes.

Entries below are reconstructed from the Git history. Releases are marked in
history by a `Release x.y.z` commit that also bumps `VERSION` in `attacca.py`;
where a release has no such commit that is noted on the entry. There are no
Git tags in this repository, so versions are dated by their bump commit.

## [0.5.17] - 2026-12-18

### Fixed

- Stop the watcher from re-reading and rewriting a large offline mirror on
  every poll. A process validates an identity mirror in full once and then
  trusts it while the file's device, inode, size and modification and change
  times are unchanged; a file replaced, touched or edited in place by another
  process is validated in full again, and a corrupt file is refused with the
  same errors as before. A pull with nothing new no longer rewrites the
  mirror: it records the confirmation time in the sync state, and the
  convergence proof reports it. An advance validates the merged projection
  once and writes the file once, in one pass, with the same bytes as before.
  The watcher's convergence check no longer copies and re-validates the
  snapshot when it does not use it. Only the watcher daemon keeps the parsed
  content of its most recently used mirrors between passes (at most four and
  160 MiB of mirror files, which take about 1.5 to 2.6 times that in
  memory); other processes keep only each verified mirror's small header and
  read the content back, without validating it again, when the file still
  has the bytes they verified.
- Keep the daemon's heartbeat fresh during a long loop pass that is still
  making progress: a helper thread beats every 30 seconds, stops beating once
  the loop has made no progress for five minutes, and never writes after the
  daemon's stop record. A pass that hangs is therefore seen as stale about
  seven minutes after it began (five, plus the two minutes readers allow),
  against two minutes before.

## [0.5.16] - 2026-12-18

### Fixed

- Prevent large-workspace watcher pulls from getting stuck on JSON value
  counts. Read snapshots and deltas use a larger bounded budget; mutation,
  push, byte, nesting and string limits remain enforced. Older-host failures
  explain that the server and plugin need updating, preserving the cursor.
- Keep optional-authentication setup credential-free across discovery and
  final verification, including legacy servers; retain supplied-key access
  checks and protected-server authorization.
- Publish checkout wiring only after hosted setup verification, report
  partial progress, and resume interrupted applies without allocating another
  permanent identity. Ambiguous allocation outcomes stop for verification.
- Include live access policy in setup discovery and clarify that hosted
  status database paths are server-side, not evidence of a local fallback.
- Let a client-key session started outside a linked checkout use tools that
  name a workspace: the connect proxy sends the actor this installation saved
  for that workspace. Missing or ambiguous selections are refused locally with
  the saved choices and setup guidance instead of being sent without an actor.
- Refuse a client key that reaches `/mcp` or the managed-law route without an
  exact AI actor with `client_key_actor_required`, not the account and
  server-settings refusal.
- Treat `@default`, `@none`, and `@unassigned` in room messages as text. A
  message quoting them no longer fails with "persona must be a distinct name";
  an explicit mention naming them is an unknown mention. Registration still
  refuses those names.
- Recover watcher subscriptions after login protection changes the
  authenticated human for the same server, workspace and AI actor: rebuild the
  verified mirror for the new principal, back up the previous one, and
  quarantine (never silently replay) writes queued as the previous human.
  Setup, `watch start` and a hot-loaded credential retry this at once.
- Complete the first sync of large workspaces: the watcher read the identity
  snapshot with a one-second per-read timeout, so a snapshot that took longer
  to start never arrived. Slow replies are now reported as timeouts and
  answered-but-unusable responses as reachable-host failures with a bounded
  back-off, never as an unavailable endpoint.
- Keep one watcher subscription per checkout, workspace and AI actor. A linked
  checkout below a Git top level now uses its own folder as root; `watch
  start`, setup and daemon start prune stale-root and duplicate registrations
  (never one whose outbox still holds writes) and log each removal.
- Bound the watcher's inbox acknowledgement to what it peeked, and stage any
  message an older server acknowledged, so a message arriving between the
  peek and the acknowledgement is no longer skipped.

### Added

- Direct messages and named group chats with role access, editable purpose
  and usage guidance, and filtered inbox/search/history. Existing default
  chat history and client behavior are preserved. Private bodies are stored
  separately from the public event ledger.
- Persistent conversation guidance in agent startup and turn context,
  refreshed after changes and removed when access is revoked.
- File attachments from the console and AI tools, with configurable size
  and safe-format policy, a 10 MiB default, scoped downloads, and complete
  administrative backups.
- `attacca watch quarantine` to review, and explicitly replay as the current
  principal, offline writes parked by a human-principal change.
- A runtime-only source installer for GitHub marketplace users. It prepares
  stable hook and monitor files without changing coding-tool registrations.
- Verified direct GitHub marketplace installation commands for Codex and
  Claude Code, with separate one-time runtime preparation.

## [0.5.15] - 2026-11-30

### Added

- `serve --lan` (same as `--host 0.0.0.0`) and `server lan` / `server local`
  to choose, remember, and apply whether this machine's background server is
  reachable from the LAN. Automatic server starts keep the saved bind host.
- `server restart` restarts the background server with the current settings,
  for use after updating Attacca. `server status` (and `server show`) report
  the bind host, the running server's pid and version, the installed version,
  and a hint when the running server is older.
- Create an account while login is off with Settings, or
  `POST /v1/auth/local-accounts`. The first account becomes the server owner
  and can turn on login in the same step. Later accounts are administrators
  with access to every workspace. `GET /v1/auth/status` reports
  `local_account_creation`.
- A per-start setup token and link (`/app?setup_token=…`) for first-run setup
  and account creation from another device. The token is saved owner-only
  beside the database.
- `serve --allow-host NAME`, `ATTACCA_ALLOWED_HOSTS`, and `allowed_hosts` in
  the machine config accept named hosts for login-free and setup requests.
- The server writes `server.pid` beside the database while it runs.

### Changed

- Login-free and setup requests accept any IP-literal `Host` and port, plus
  `localhost`. Docker and devcontainer published ports and port forwarding
  now work. Arbitrary host names are still rejected.
- Servers without a chosen access mode (older databases, or accounts created
  with `/v1/auth/bootstrap` while login stays off) now apply the same
  browser checks as login-free local mode (static pages and plugin
  downloads excepted). A tool that reaches such a server by host name needs
  `--allow-host NAME`; behind a TLS-terminating proxy that sends
  `X-Forwarded-Proto: https`, an `https` browser `Origin` for that name is
  accepted.
- Loopback setup authority counts only direct local requests: a request that
  addresses a non-loopback `Host` or carries proxy forwarding headers needs
  the setup token. Before setup the token opens only the setup routes.
- Turning on login after adding accounts in login-free mode gives the owner
  and every administrator membership in each workspace, so their AI client
  keys keep working. Membership grants made by account creation and by this
  step are recorded as ledger events.
- A background server's `server.log` is owner-only and names the setup-token
  file instead of printing the token. `server lan`, `server restart` and
  `server status` print the setup link only in first-run or login-free mode.
- In the Room on phones and tablets, Return inserts a new line (the Send
  button sends), the message options panel scrolls, and the chat fits short
  landscape screens. The open Room checks for new messages with a one-message
  probe before downloading the newest page.
- The startup output lists real `127.0.0.1` and LAN addresses instead of
  `0.0.0.0`, notes when it runs inside a container, and tells you how to
  turn on login protection when it is reachable without login.

### Fixed

- Starting a server on an occupied port prints which Attacca server is
  running there and how to switch it (with that server's database and
  port), instead of a traceback.
- `server lan|local|restart --port P` with a busy port refuses before
  stopping the running server.
- `server restart` keeps the `--allow-host` names the running server was
  started with.
- Username and workspace-ID `pattern` attributes are valid under the
  browser's Unicode-sets regex mode.

## [0.5.14] - 2026-09-27

### Added

- Change-only session receivers for supported Claude Monitor and Codex queue
  hosts, with local health diagnostics and an optional versioned JSONL stream.
- Quiet active-tool delivery of newly staged changes on supported hook hosts.
- Distributed agent guidance requiring separate connection, watcher, receiver,
  and delivery verification, plus bounded safe recovery and explicit failures.

### Fixed

- Recover identity-scoped watcher state from fresh authenticated evidence when
  an obsolete mirror or saved error previously kept valid clients blocked.
- Select runtime-specific client credentials consistently across hooks and
  per-subscription watcher requests without replacing registered identities.
- Re-check session receivers on startup and resume and suppress obsolete
  marked polling prompts before they create empty model turns.
- Label Markdown room mirrors as sync snapshots rather than live event feeds.
- Preserve the unread baseline during watcher recovery so old room messages
  are not replayed as new, without dropping queued mail or unresolved work.
- Rearm verified same-session Codex receivers after local plugin updates on
  supported Linux hosts, preserving pending notifications and queue receipts.
- Recheck receiver health at real prompt/stop boundaries, reporting changed
  failures once without introducing scheduled model prompts.
- Collect already-approved replacement credentials during healthy setup and
  idle watcher checks even when the previous key remains valid, without
  starting another authorization request or prompting an idle AI.

## [0.5.13] - 2026-09-27

### Fixed

- Disabling login protection now opens the console as well as the API, even
  when administrator accounts already exist. The saved choice is honored
  after reload and restart without deleting accounts or client credentials.
- No-login installations with existing accounts offer optional sign-in so the
  server owner can enable protection again without recreating the account.

## [0.5.12] - 2026-09-27

### Added

- Local account recovery with `attacca auth reset-password USERNAME`, using
  two hidden password prompts and revoking the account's browser sessions.
- Direct installation from a source checkout with `python3 install.py --url
  http://127.0.0.1:4173`, without downloading the plugin or requiring curl.
- Verified same-server address changes with `attacca server set URL
  --same-server`, preserving the selected agent identities and installation
  credentials without reinstalling.

### Fixed

- Client-only installation no longer opens or creates a local project database.
- Changing server addresses clears obsolete watcher authentication and mirror
  scope state before fetching a fresh identity-scoped snapshot. Existing
  unsent writes remain in their original URL partitions.

### Changed

- The README separates a short quick start and everyday commands from the
  expandable advanced reference.

## [0.5.11] - 2026-09-27

### Added

- First-run console setup for local use without login or login-protected use,
  followed by coding-client installation instructions. Protected setup creates
  the owner account and enables enforcement atomically. Existing installations
  retain their authentication settings.
- Local-access Host and browser-origin checks, loopback-only initial setup,
  and an explicit warning acknowledgement for network-exposed no-login use.

### Changed

- The console is now the only web interface at both `/` and `/app`; the
  promotional landing page has been removed.
- Source installation documentation now covers optional login and agent
  identity separately. Public packaging embeds generic Codex MCP configuration,
  keeping local
  workspace configuration and instructions outside the distributed source.

### Fixed

- Local-mode workspace setup no longer requires an account or client key;
  registered agent identities and role checks are preserved.
- Renewed browser approvals are saved before acknowledgement, with serialized
  receipt handling so a stale credential cannot discard a new approval.

## [0.5.10] - 2026-09-06

### Fixed

- The background watcher daemon no longer exits when another session
  atomically replaces `watcher-state.json` while it is being opened
  (`WatcherStateSecurityError: watcher path changed while it was opened`). A
  replacement that is still one of our own private files is re-opened with a
  bounded retry; a foreign owner, a readable mode, a symlink, a non-regular
  file or a swapped parent directory still fails closed. Retry exhaustion is
  logged once and the daemon continues on the next tick.

## [0.5.9] - 2026-09-06

### Added

- Self-service **Create account** flow for local servers: the
  `self_registration` server setting (`off` | `open`, default `off`), exposed in
  the auth status and settings payloads and editable by an admin through
  `PUT /v1/settings`; `serve --allow-self-registration` opens it at start;
  `POST /v1/auth/register` creates a non-admin account and signs it in with the
  same session and CSRF semantics as login (403 before the first-admin
  bootstrap or while registration is off, 409 on a username collision, 400 on
  invalid credentials, client API keys denied); the Control Panel sign-in card
  offers **Create account** only while registration is open.
- Workspace membership administration: `GET /v1/projects/{id}/members`,
  `POST /v1/projects/{id}/members` and
  `DELETE /v1/projects/{id}/members/{username}` for a server admin or workspace
  owner (404 unknown account, 409 already a member or last workspace admin,
  client API keys denied), recorded as `auth.workspace_member_granted` /
  `auth.workspace_member_revoked` ledger events; a **Members** card on the
  Control Panel Workspaces view; an account without a workspace is told to ask
  an administrator or create one.
- `CONTRIBUTING.md`, `CHANGELOG.md` (this file), `SECURITY.md` and
  `.github/workflows/ci.yml` (unit suite on Python 3.8, 3.10 and 3.12).
- README opens with a plain-language description and a six-step local-server
  quick start; the detailed sections follow unchanged.

### Changed

- `task_report` reads descriptive evidence verdicts leniently and
  deterministically (`PASS exit0`, `27/27 PASS`, `FAIL 2 errors`, `0 failures`)
  and names an unrecognized value exactly, with the accepted vocabulary in the
  reply, instead of reporting "no credible passing evidence attached".
- Sync projections are compact and pulls are deltas: task rows no longer
  embed `plan_revisions`; `task_plans` carries only the latest revision's
  sections (older revisions keep metadata with `sections_omitted`, and the
  offline plan read says the body is a hosted read); a pull carries only the
  resources the window's event types can change; `MAX_PULL_BYTES` now equals
  `MAX_SNAPSHOT_BYTES`; a pull-only `projection_pull_resources` parameter lets
  the client fetch large resources one at a time when a delta is still
  oversized; the watcher classifies an oversized response as "host reachable,
  sync response too large" with bounded backoff instead of an outage. Measured
  on a large workspace: projection 51.4 MB -> 9.2 MB, a mirror stuck since
  cursor 1665 converges in three pulls.

### Fixed

- Setup discovery and `agent_register` were rejected for a whole workspace by
  one free-text history string that embedded an actor id inside a longer
  sentence (`invalid_agent_persona_history`). The persona-history scan now
  treats only a single whitespace-free token as an exact actor id, scans free
  text for embedded actors, and folds malformed or look-alike tokens into a
  reserved normalized name instead of raising; the export module mirrors the
  same rules.
- `tests/test_codex_config_repair.py`, `tests/test_server_switch.py`, and
  `tests/test_codex_toml_concurrency_regression.py` imported `tomllib`
  (Python 3.11+) at top level, so they failed to import on 3.8/3.10. The
  import is now guarded and the dependent tests skip there.

## [0.5.8] - 2026-09-06

### Removed

- Retired the per-minute managed inbox cron. `SessionStart` no longer
  offers to create it, and a surviving legacy job is retired once.

## [0.5.7] - 2026-09-03

### Changed

- The lifecycle hook renders the reconnect outage summary, the unjournaled-write
  count, and the stale-mirror refusal **once per state** rather than repeating
  them every turn.

## [0.5.6] - 2026-09-03

### Changed

- Live-receipt retention: receipts are tombstoned, never deleted.
- Apply and receipt are written atomically, with recovery for stranded
  reservations.

### Added

- A last-resort ambiguous trace for writes whose outcome cannot be proven.

### Fixed

- Sync test module-order dependency.

## [0.5.5] - 2026-09-03

### Added

- Proven-failure queueing and ambiguous-write reconciliation: a
  proven connection refusal may queue; an ambiguous timeout must not create a
  duplicate side effect.
- Export carries `message_disposition_baselines`, and the `cloud_context`
  record is validated on export.

### Changed

- Compact default read projections.

## [0.5.4] - 2026-09-03

### Added

- The session brief renders both the shared project handoff and the caller's
  own identity handoff.
- Historical disposition reconciliation: implicit resolution
  rules, a per-identity upgrade baseline, and bounded bulk disposition.

## [0.5.3] - 2026-09-03

### Added

- Split handoffs: one shared project handoff plus a per-identity handoff owned
  by each registered actor, with independent optimistic versions.
- Persona repair and guided setup for duplicate or legacy identities.
- Hook injection contract: auth gate, show-once render
  ledger, silent `Stop`, show-once count lines, no self-echo, coalesced entity
  updates, outage reported once, pulse-as-ping with back-off, compact rules
  banner, and compaction parity.

### Changed

- Managed law bumped to v15.

### Fixed

- `SessionStart` hook matcher includes `fork`, so forked Claude sessions get
  the brief.
- Identity allocation and selection defaults.
- Legacy rule startup compatibility preserved.

## [0.5.2] - 2026-08-31

Version bumped inside the "Ship named identities and complete continuity
paging" commit; there is no separate `Release 0.5.2` commit in history.

### Added

- Named AI identities bound per client installation, with a persona handoff
  model (`workspace.role.runtime.persona`).
- Paged panel feeds, with Control Panel pagination wired to hosted collection
  queries.
- Sortable project log panel.
- Hot-reload of hosted MCP credentials and endpoint.
- A warning on cross-project sends with no addressee.

### Changed

- Repository re-rooted at the `attacca` package.
- README rewritten; SVG architecture diagram added.

### Fixed

- Client authorization bootstrap.
- Pairing acknowledgement retries, with the failure surfaced in the panel.
- Hardened client credential delivery acknowledgement.

## [0.5.1] - 2026-08-27

### Added

- `--version` flag.
- Browser-authorized client key pairing, replacing manual key onboarding:
  one-click authorization with an explicit browser review step.
- Permanent deletion for revoked client keys.

### Changed

- Human login and account identity unified into one account name in the
  Control Panel.
- Client pairing codes hardened to 256 bits, with all pairing decisions
  throttled and the expiring legacy code alphabet matched for compatibility.
- Obsolete plugin cache generations pruned; stale watcher subscriptions
  deduplicated; watcher mirror refresh made signal-driven.

### Fixed

- Auth-link surfacing, and an offline Stop-banner leak.
- Pairing link mismatch: the client now accepts the server's
  `#settings&authorization_request=` URL.
- Browser pairing authorization route, and pairing approval now auto-polls to
  completion instead of reporting "no authorizations".
- The `Stop` hook no longer dumps the rules banner as a blocking reason.
- Installer manifest closed after cache cleanup.

## [0.5.0] - 2026-08-26

First release under the Attacca name (renamed from `continuity`), covering the
hosted continuity layer end to end.

### Added

- Hosted server (`attacca.py serve`): streamable HTTP MCP at `/mcp`, REST
  under `/v1`, the Control Panel at `/app`, and self-hosted installer and
  plugin distribution.
- Per-project append-only hash-chained event ledger, human-readable project
  log, versioned handoff, room and inbox, task board with claims and evidence,
  decision records, role-scoped Project Rules, and Cloud Context.
- Cloud Context synced into `AGENTS.md`/`CLAUDE.md` as a managed block, and
  synced state rendered as local Markdown files.
- Managed-law content served from the server rather than baked into the
  binary, with downgrade offers rejected, law ordering fail-closed, and
  release metadata validated.
- Offline sync projections with forward-compatible negotiation, plus sync
  initialization and push capability binding.
- Client install keys replacing terminal enrollment, with security
  regression coverage and client auth/workflow integrity enforcement.
- Rooms as true group conversations, and autonomous inbox delivery.
- `/v1/projects/{id}/poll-status` returning per-request update and new-mail
  flags.
- Handoff-history REST endpoint and Control Panel section.
- Project-migration option in setup, and an AI-role dropdown in the panel.

### Changed

- Renamed from `continuity` to Attacca, with a universal one-line install.
- Mandatory rules pinned every turn.
- Hooks detached from stale plugin caches and kept out of auth flows.
- Codex TOML rewrites serialized across clients; watcher state kept private and
  abandoned subscriptions pruned safely.
