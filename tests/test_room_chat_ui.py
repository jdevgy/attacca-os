"""Room chat, phone layout, setup-link and local-account panel contracts.

The pure helpers are extracted from the shipped panel and executed with Node;
the rest are structural assertions on web/admin.html. Nothing here starts or
contacts an Attacca server.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path


PANEL = Path(__file__).resolve().parents[1] / "web" / "admin.html"


class RoomChatUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = PANEL.read_text(encoding="utf-8")
        cls.script = re.search(
            r"^  <script>\n(.*)^  </script>$", cls.source,
            re.DOTALL | re.MULTILINE).group(1)
        cls.style = re.search(r"<style>(.*)</style>", cls.source, re.DOTALL).group(1)
        cls.room_helpers = cls.block("TESTABLE_ROOM_CHAT_HELPERS")
        cls.local_helpers = cls.block("TESTABLE_LOCAL_ACCESS_HELPERS")
        cls.token_helpers = cls.block("TESTABLE_SETUP_TOKEN_HELPERS")

    @classmethod
    def block(cls, name: str) -> str:
        match = re.search(
            r"// %s:BEGIN\n(?P<body>.*?)\n\s*// %s:END" % (name, name),
            cls.source, flags=re.DOTALL)
        if not match:
            raise AssertionError("%s block is missing" % name)
        return match.group("body")

    def between(self, start: str, end: str) -> str:
        begin = self.script.index(start)
        return self.script[begin:self.script.index(end, begin)]

    def node(self, program: str) -> None:
        completed = subprocess.run(
            ["node", "-e", '"use strict";\nconst assert = require("node:assert/strict");\n' + program],
            capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(completed.returncode, 0,
                         msg=completed.stderr + completed.stdout)

    # -- pure chat model -------------------------------------------------

    def test_latest_page_seeds_window_and_merges_new_messages(self) -> None:
        self.node(self.room_helpers + r"""
          const msg = seq => ({seq, event_id: 'e' + seq, body: 'm' + seq, at: '2026-01-01T00:00:00Z'});
          const page = (seqs, total) => ({messages: seqs.map(msg), total, offset: 0});
          const newestFirst = (from, to) => Array.from({length: to - from + 1}, (_, i) => to - i);
          let chat = reduceRoomLatest(newRoomChatState(), page(newestFirst(91, 150), 150), 'p:local:');
          assert.equal(chat.loaded, true);
          assert.equal(chat.messages.length, 60);
          assert.deepEqual([chat.messages[0].seq, chat.messages.at(-1).seq], [91, 150]);
          assert.equal(chat.olderRemaining, 90);
          assert.equal(roomOlderOffset(chat), 60);
          // Re-merging the same response object is a no-op.
          const same = chat.lastResponse;
          assert.equal(reduceRoomLatest(chat, same, 'p:local:'), chat);
          // Two new messages while following the newest edge.
          chat = reduceRoomLatest(chat, page(newestFirst(93, 152), 152), 'p:local:');
          assert.equal(chat.messages.length, 62);
          assert.equal(chat.olderRemaining, 90);
          assert.equal(chat.lastAdded, 2);
          assert.equal(chat.newCount, 0);
          // Older page offset accounts for the two new arrivals.
          assert.equal(roomOlderOffset(chat), 62);
          // While scrolled up, arrivals are counted for the "N new" pill.
          chat = {...chat, followNewest: false};
          chat = reduceRoomLatest(chat, page(newestFirst(96, 155), 155), 'p:local:');
          assert.equal(chat.newCount, 3);
          // A different scope (conversation or search) starts a new window.
          const other = reduceRoomLatest(chat, page([5, 4], 2), 'p:local:needle');
          assert.equal(other.scopeKey, 'p:local:needle');
          assert.deepEqual(other.messages.map(m => m.seq), [4, 5]);
          assert.equal(other.olderRemaining, 0);
        """)

    def test_gap_larger_than_a_page_restarts_at_newest_instead_of_hiding_it(self) -> None:
        self.node(self.room_helpers + r"""
          const msg = seq => ({seq, body: String(seq)});
          const page = (seqs, total) => ({messages: seqs.map(msg), total, offset: 0});
          const range = (from, to) => Array.from({length: to - from + 1}, (_, i) => to - i);
          let chat = reduceRoomLatest(newRoomChatState(), page(range(41, 100), 100), 's');
          chat = reduceRoomLatest(chat, page(range(181, 240), 240), 's');
          assert.equal(chat.lastReset, true);
          assert.deepEqual([chat.messages[0].seq, chat.messages.at(-1).seq], [181, 240]);
          assert.equal(chat.olderRemaining, 180);
        """)

    def test_older_pages_prepend_without_duplicates_and_stop_at_the_start(self) -> None:
        self.node(self.room_helpers + r"""
          const msg = seq => ({seq});
          const range = (from, to) => Array.from({length: to - from + 1}, (_, i) => to - i);
          let chat = reduceRoomLatest(newRoomChatState(), {messages: range(91, 150).map(msg), total: 150, offset: 0}, 's');
          // Two newer messages arrived server-side before the older request:
          // the page overlaps by two rows, which merge away.
          chat = reduceRoomOlder(chat, {messages: range(33, 92).map(msg), total: 152, offset: 60});
          assert.equal(chat.messages.length, 118);
          assert.equal(new Set(chat.messages.map(m => m.seq)).size, 118);
          assert.equal(chat.olderRemaining, 32);
          assert.equal(chat.loadingOlder, false);
          chat = reduceRoomOlder(chat, {messages: range(1, 32).map(msg), total: 152, offset: 120});
          assert.equal(chat.olderRemaining, 0);
          assert.equal(chat.messages[0].seq, 1);
          // An empty older page can never loop forever.
          const stuck = reduceRoomOlder({...chat, olderRemaining: 5}, {messages: [], total: 152, offset: 147});
          assert.equal(stuck.olderRemaining, 0);
        """)

    def test_scroll_anchor_math_keeps_the_reader_in_place(self) -> None:
        self.node(self.room_helpers + r"""
          assert.equal(roomIsNearBottom(1000, 600, 400), true);
          assert.equal(roomIsNearBottom(1000, 500, 400), false);
          // 800px of older messages were prepended above the anchor.
          assert.equal(roomScrollAfterPatch({stickToBottom: false, scrollTop: 20,
            anchorBefore: 40, anchorAfter: 840, scrollHeight: 5000, clientHeight: 600}), 820);
          assert.equal(roomScrollAfterPatch({stickToBottom: true, scrollTop: 20,
            anchorBefore: 40, anchorAfter: 840, scrollHeight: 5000, clientHeight: 600}), 4400);
          assert.equal(roomScrollAfterPatch({stickToBottom: false, scrollTop: 75,
            anchorBefore: null, anchorAfter: null, scrollHeight: 5000, clientHeight: 600}), 75);
        """)

    def test_enter_sends_shift_enter_newline_and_ime_is_untouched(self) -> None:
        self.node(self.room_helpers + r"""
          assert.equal(composerKeyAction({key: 'Enter'}), 'send');
          assert.equal(composerKeyAction({key: 'Enter', ctrlKey: true}), 'send');
          assert.equal(composerKeyAction({key: 'Enter', shiftKey: true}), 'newline');
          assert.equal(composerKeyAction({key: 'Enter', altKey: true}), 'newline');
          assert.equal(composerKeyAction({key: 'Enter', isComposing: true}), null);
          assert.equal(composerKeyAction({key: 'Enter', keyCode: 229}), null);
          assert.equal(composerKeyAction({key: 'a'}), null);
          // Touch keyboards: Return is a new line, the Send button sends;
          // a hardware Ctrl/Cmd+Enter still sends.
          assert.equal(composerKeyAction({key: 'Enter'}, true), 'newline');
          assert.equal(composerKeyAction({key: 'Enter', ctrlKey: true}, true), 'send');
          assert.equal(composerKeyAction({key: 'Enter', metaKey: true}, true), 'send');
          assert.equal(composerKeyAction({key: 'Enter', isComposing: true}, true), null);
          assert.equal(composerKeyAction({key: 'Enter'}, false), 'send');
          // Without matchMedia (no browser) the desktop rule applies.
          assert.equal(touchKeyboardDevice(), false);
        """)
        keydown = self.between('document.addEventListener("keydown"', 'document.addEventListener("toggle"')
        self.assertIn('composerKeyAction(event) === "send"', keydown)
        self.assertIn("event.preventDefault()", keydown)
        self.assertIn("requestSubmit()", keydown)
        self.assertIn('event.key === "/"', keydown)
        self.assertIn("event.ctrlKey || event.metaKey", keydown)
        self.assertIn('event.key === "Escape"', keydown)

    def test_search_highlight_escapes_before_marking(self) -> None:
        self.node(self.room_helpers + r"""
          assert.deepEqual(roomSearchTerms('Root-cause  ROOT x_y'), ['root', 'cause', 'x', 'y']);
          const html = highlightRoomText('<img src=x onerror=alert(1)> root cause & "Root"', 'root img');
          assert.equal(html.includes('<img'), false);
          assert.equal(html.includes('&lt;<mark>img</mark> src=x onerror=alert(1)&gt;'), true);
          assert.equal((html.match(/<mark>/g) || []).length, 3);
          assert.equal(html.includes('&amp;'), true);
          assert.equal(html.includes('&quot;<mark>Root</mark>&quot;'), true);
          // Regex metacharacters in a query are literal text.
          assert.equal(highlightRoomText('a.b', '.*'), 'a.b');
          assert.equal(highlightRoomText('<b>', ''), '&lt;b&gt;');
          // Search terms can never match inside an entity that escaping created.
          assert.equal(highlightRoomText('a & b', 'amp'), 'a &amp; b');
          assert.equal(decorateRoomMentions(highlightRoomText('ping @Gibbs now', '')),
            'ping <span class="mention">@Gibbs</span> now');
        """)

    def test_send_body_validation_and_mentions(self) -> None:
        self.node(self.room_helpers + r"""
          assert.throws(() => roomSendBody({body: '   \n  '}, 'p'), /Write a message/);
          assert.deepEqual(roomSendBody({body: 'hi\nthere \n', msg_type: 'chat'}, 'p'),
            {body: 'hi\nthere', msg_type: 'chat', target_project: 'p'});
          assert.deepEqual(roomSendBody({body: 'x', msg_type: 'directive', task_id: ' T-1 ',
              mentions: '@Gibbs, @Turing  @Hopper', reply_to: 'evt', target_project: 'peer'}, 'p'),
            {body: 'x', msg_type: 'directive', task_id: 'T-1',
             mentions: ['@Gibbs', '@Turing', '@Hopper'], reply_to: 'evt', target_project: 'peer'});
          assert.equal(roomInitial('@gibbs'), 'G');
          assert.equal(roomInitial(''), '?');
          assert.equal(roomActorHue('a.b.c'), roomActorHue('a.b.c'));
          const at = iso => ({actor: 'a', actor_type: 'agent', at: iso});
          assert.equal(roomContinues(at('2026-01-01T10:00:00Z'), at('2026-01-01T10:03:00Z')), true);
          assert.equal(roomContinues(at('2026-01-01T10:00:00Z'), at('2026-01-01T10:09:00Z')), false);
          assert.equal(roomContinues(at('2026-01-01T10:00:00Z'), {...at('2026-01-01T10:01:00Z'), reply_to: 'e'}), false);
          assert.equal(roomContinues(at('2026-01-01T10:00:00Z'), {...at('2026-01-01T10:01:00Z'), actor: 'b'}), false);
        """)

    # -- structure: lazy loading, live refresh, composer -------------------

    def test_room_loads_one_page_then_older_pages_lazily(self) -> None:
        # The messenger opens a conversation with one small newest page and
        # loads older pages only when the reader scrolls up.
        self.assertIn("const MSGR_PAGE = 30;", self.script)
        self.assertIn("new IntersectionObserver(", self.between("function msgrObserveOlder()", "function msgrRenderPane()"))
        older = self.between("async function msgrLoadOlder()", "async function msgrPoll(")
        self.assertIn("msgrOlderOffset(source.messages)", older)
        self.assertIn('insertAdjacentHTML("afterbegin"', older)
        self.assertIn("feed.scrollTop = feed.scrollHeight - before", older)
        # The whole-panel load no longer downloads room history at all.
        loader = self.between("async function loadProjectData(", "function startPoller()")
        self.assertNotIn("room/history", loader)
        self.assertNotIn("roomHistoryPath()", loader)
        self.assertIn("/inbox?mark_read=0&limit=20&detail=full", loader)
        # The browser never asks for more than one server page at a time.
        self.assertNotIn("limit=1000", self.script)
        self.assertNotIn("limit=500", self.script)
    def test_search_is_debounced_server_side_and_resets_the_window(self) -> None:
        self.assertIn("const ROOM_SEARCH_DEBOUNCE_MS = 300;", self.script)
        queue = self.between("function queueRoomSearch(value)", "async function applyRoomSearch(")
        self.assertIn("clearTimeout(state.roomSearchTimer)", queue)
        self.assertIn("ROOM_SEARCH_DEBOUNCE_MS", queue)
        apply = self.between("async function applyRoomSearch(", "function clearRoomSearch(")
        self.assertIn("state.roomFilter = next", apply)
        self.assertIn("resetRoomScope()", apply)
        self.assertIn("refreshRoomLive({ force: true })", apply)
        self.assertIn('placeholder="Search messages…"', self.script)
        self.assertIn('data-action="room-clear-search"', self.script)

    def test_live_refresh_patches_instead_of_rebuilding_the_composer(self) -> None:
        render = self.between("function render({ force = false", "function renderOverview()")
        self.assertIn('if (state.view === "room")', render)
        self.assertIn("renderMessenger()", render)
        mount = self.between("function renderMessenger()", "function msgrNavigate(")
        # Mounted once per workspace; later renders only patch the list and
        # rebuild the pane only when another conversation is opened.
        self.assertIn("root.dataset.project !== state.projectId", mount)
        self.assertIn("msgrRenderList();", mount)
        self.assertIn("if (msgr.renderedPane !== msgr.open) msgrRenderPane();", mount)
        # Drafts live per conversation in state, so even a rebuild keeps them.
        self.assertIn("msgr.drafts[msgr.open] || \"\"", self.script)
        self.assertIn("if (msgr.open) msgr.drafts[msgr.open] = event.target.value", self.script)
        self.assertIn("ROOM_LIVE_REFRESH_MS", self.script)
        self.assertIn('id="msgr-newpill"', self.script)
    def test_composer_keeps_every_send_option_and_safety_rule(self) -> None:
        composer = self.between("function roomComposerHtml(model)", "function roomMessageBySeq(")
        for marker in ('id="room-body"', 'name="body"', 'id="room-type"', 'name="msg_type"',
                       'id="room-task"', 'id="room-mentions"', 'id="room-reply"',
                       'id="room-destination"', 'name="target_project"',
                       'data-action="room-toggle-options"',
                       'enterkeyhint="${touchKeyboardDevice() ? "enter" : "send"}"',
                       "Message the room… (@name to mention)",
                       'bridge.can_participate === false ? "disabled" : ""',
                       "Sending is disabled for this conversation."):
            self.assertIn(marker, composer)
        send = self.between("async function sendRoomMessage(", "\n      }\n\n")
        self.assertIn('api(pathFor("/room"), { method: "POST", body })', send)
        self.assertIn("state.roomDraft = \"\"", send)
        self.assertIn("scrollRoomToBottom()", send)
        self.assertIn("Not sent:", send)

    # -- phone layout ------------------------------------------------------

    def test_phone_layout_has_no_page_level_overflow_sources(self) -> None:
        phone = self.style[self.style.index("@media (max-width: 780px)"):]
        phone = phone[:phone.index("@media (max-width: 480px)")]
        self.assertIn(".shell { grid-template-columns: minmax(0, 1fr); }", phone)
        self.assertIn("input, select, textarea { font-size: 16px; }", phone)
        self.assertIn("100dvh - var(--chrome-h", phone)
        self.assertIn("env(safe-area-inset-bottom", self.style)
        self.assertIn("select, input, textarea { max-width: 100%; }", self.style)
        self.assertIn("[hidden] { display: none !important; }", self.style)
        self.assertIn(".msg-bubble {", self.style)
        self.assertRegex(self.style, r"\.msg-bubble \{[^}]*overflow-wrap: anywhere")
        # No fixed pixel widths wider than a 360px phone in the chat styles.
        chat_css = self.style[self.style.index("/* Room: one full-height chat column"):
                              self.style.index(".timeline {")]
        for width in re.findall(r"(?<![-\w])(?:min-)?width:\s*(\d+)px", chat_css):
            self.assertLessEqual(int(width), 340, chat_css)

    def test_stacked_layout_does_not_stretch_the_nav_row(self) -> None:
        phone = self.style[self.style.index("@media (max-width: 780px) {"):]
        phone = phone[:phone.index("@media (max-width: 480px)")]
        self.assertIn(".shell { grid-template-rows: auto minmax(0, 1fr); align-content: start; }", phone)
        measure = self.between("function measureRoomChrome()", "function fitRoomToShortScreen()")
        self.assertIn("ResizeObserver", measure)

    def test_options_panel_scrolls_and_short_screens_fit_the_composer(self) -> None:
        self.assertRegex(self.style, r"\.composer-options \{[^}]*max-height: 40dvh;[^}]*overflow-y: auto")
        short = self.style[self.style.index("@media (max-width: 780px) and (max-height: 520px)"):]
        short = short[:short.index("@media (max-width: 480px)")]
        self.assertIn(".sidebar, .topbar { position: static; }", short)
        self.assertIn(".chat { height: 100vh; height: 100dvh; min-height: 0; }", short)
        view = self.between("function renderRoomView(", "function autoGrowComposer(")
        self.assertIn("fitRoomToShortScreen()", view)

    def test_live_refresh_probes_before_downloading_the_page(self) -> None:
        poll = self.between("async function msgrPoll(", "async function msgrRefreshPreviews(")
        self.assertIn('limit: 1, detail: "compact", known: conv.latestSeq', poll)
        self.assertIn("if (!(latest > conv.latestSeq)) return;", poll)
        self.assertIn("Math.min(MSGR_MAX_NEW, count + 2)", poll)
        self.assertIn('insertAdjacentHTML("beforeend"', poll)
        poller = self.between("function startPoller()", "function pageHead(")
        self.assertIn("setInterval(msgrTick, ROOM_LIVE_REFRESH_MS)", poller)
        # The whole-panel reload is paused while the messenger is open.
        self.assertIn('if (state.view === "room") return;', poller)
    def test_username_patterns_are_valid_unicode_sets_regexes(self) -> None:
        # Chrome compiles pattern="" with the v flag: a bare trailing "-" in a
        # class is a syntax error that silently disables the check.
        self.assertNotIn('._-]+"', self.source)
        self.assertEqual(self.source.count('pattern="[a-z0-9][a-z0-9._\\\\-]+"'), 5)

    # -- setup link + local accounts ---------------------------------------

    def test_setup_token_is_read_scrubbed_and_sent_as_a_header(self) -> None:
        self.node(self.local_helpers + self.token_helpers + r"""
          const store = new Map();
          global.sessionStorage = {getItem: k => store.get(k) ?? null,
            setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k)};
          let replaced = null;
          global.history = {replaceState: (_, __, url) => { replaced = url; }};
          const token = 'Ab3_dE-fGhIjKlMnOpQrStUvWxYz0123';
          global.location = {href: `http://10.0.0.5:4173/app?setup_token=${token}&x=1#room`};
          assert.equal(consumeSetupTokenFromLocation(), token);
          assert.equal(replaced, '/app?x=1#room');
          assert.equal(store.get(SETUP_TOKEN_STORAGE_KEY), token);
          // A later page load in the same tab reuses the stored token.
          replaced = null;
          global.location = {href: 'http://10.0.0.5:4173/app#settings'};
          assert.equal(consumeSetupTokenFromLocation(), token);
          assert.equal(replaced, null);
          assert.deepEqual(setupTokenHeaders(token, {A: '1'}),
            {A: '1', 'X-Attacca-Setup-Token': token});
          assert.deepEqual(setupTokenHeaders('', {A: '1'}), {A: '1'});
          // Malformed values are scrubbed but never stored or sent.
          store.clear();
          global.location = {href: 'http://h/app?setup_token=%3Cscript%3E'};
          assert.equal(consumeSetupTokenFromLocation(), '');
          assert.equal(replaced, '/app');
          assert.equal(store.size, 0);
          forgetSetupToken();
          assert.equal(store.size, 0);
        """)
        # The tab stops sending the token once its job is done.
        drop = self.between("function dropSetupToken()", "async function bootstrap()")
        self.assertIn('state.setupToken = ""', drop)
        self.assertIn("forgetSetupToken()", drop)
        boot = self.between("async function bootstrap()", "let projectsResult;")
        self.assertIn('!["pending", "local"].includes(state.auth.access_mode)) dropSetupToken()', boot)
        setup = self.between('if (kind === "server-setup")', 'if (kind === "auth-bootstrap")')
        self.assertIn("dropSetupToken()", setup)
        created = self.between('if (kind === "create-local-account")', 'if (kind === "accept-human-invitation")')
        self.assertIn("dropSetupToken()", created)
        api = self.between("async function api(", "// TESTABLE_CREDENTIAL_ACCESS_HELPERS:BEGIN")
        self.assertIn("setupTokenHeaders(state.setupToken, headers)", api)
        recovery = self.between("async function recoverExpiredAuthentication()",
                                "async function downloadProjectExport(")
        self.assertIn("setupTokenHeaders(state.setupToken", recovery)
        self.assertIn("setupToken: consumeSetupTokenFromLocation()", self.script)

    def test_local_account_request_rules(self) -> None:
        self.node(self.local_helpers + r"""
          const local = {access_mode: 'local', anonymous_access: true,
            local_account_creation: {allowed: true, accounts_exist: false, owner_username: null}};
          const good = {username: ' alice ', password: 'long-password', confirm_password: 'long-password'};
          assert.deepEqual(localAccountRequest({...good, enable_login: 'on'}, local),
            {username: 'alice', password: 'long-password', enable_login: true});
          assert.deepEqual(localAccountRequest(good, local),
            {username: 'alice', password: 'long-password', enable_login: false});
          assert.throws(() => localAccountRequest({...good, confirm_password: 'other-pass'}, local), /match/);
          assert.throws(() => localAccountRequest({...good, password: 'short', confirm_password: 'short'}, local), /8 characters/);
          assert.throws(() => localAccountRequest({...good, username: 'Bad Name'}, local), /lowercase/);
          // Once an owner exists, login can only be enabled by that owner.
          const existing = {...local, local_account_creation: {allowed: true, accounts_exist: true, owner_username: 'owner'}};
          assert.equal(localAccountRequest({...good, enable_login: 'on'}, existing).enable_login, false);
          assert.throws(() => localAccountRequest(good, {...local, local_account_creation: {allowed: false}}), /server's computer/);
          assert.throws(() => localAccountRequest(good, {...local, access_mode: 'protected'}), /login protection is off/);
          assert.throws(() => localAccountRequest(good, {access_mode: 'local', anonymous_access: true}), /login protection is off/);
        """)

    def test_accounts_card_states(self) -> None:
        self.node(self.local_helpers + r"""
          const h = value => String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
          const base = {access_mode: 'local', anonymous_access: true};
          assert.equal(localAccountsCard({...base}), '');
          assert.equal(localAccountsCard({access_mode: 'protected', local_account_creation: {allowed: true}}), '');
          let html = localAccountsCard({...base, network_exposed: true,
            local_account_creation: {allowed: true, accounts_exist: false, owner_username: null}});
          assert.match(html, /data-form="create-local-account"/);
          assert.match(html, /name="enable_login" type="checkbox" checked/);
          assert.match(html, /Turn on login protection now/);
          assert.match(html, /never needs an API key/);
          html = localAccountsCard({...base, local_account_creation: {allowed: true, accounts_exist: false}});
          assert.doesNotMatch(html, /type="checkbox" checked/);
          html = localAccountsCard({...base, local_account_creation: {allowed: true, accounts_exist: true, owner_username: 'o<b>'}});
          assert.doesNotMatch(html, /name="enable_login"/);
          assert.match(html, /Owner account: @o&lt;b&gt;/);
          assert.match(html, /auth reset-password o&lt;b&gt;/);
          assert.match(html, /Create administrator account/);
          html = localAccountsCard({...base, local_account_creation: {allowed: false, accounts_exist: true, owner_username: 'owner'}});
          assert.doesNotMatch(html, /<form/);
          assert.match(html, /setup_token=/);
          assert.match(html, /SSH loopback tunnel/);
        """)
        submit = self.between('if (kind === "create-local-account")', 'if (kind === "accept-human-invitation")')
        self.assertIn("localAccountRequest(values, state.auth)", submit)
        self.assertIn('api("/v1/auth/local-accounts", { method: "POST", body })', submit)
        self.assertIn("form.reset();", submit)
        self.assertIn("await bootstrap();", submit)
        self.assertNotIn("localStorage", submit)
        settings = self.between("function renderAuthenticatedSettings()", "async function reloadTaskPlan(")
        self.assertIn('${local ? localAccountsCard() : ""}', settings)

    def test_first_run_screen_explains_remote_setup_without_a_form(self) -> None:
        render = self.between("function renderServerSetup()", "function renderAuth()")
        self.node(self.local_helpers + render + r"""
          const content = {innerHTML: '', setAttribute() {}};
          const pageHead = (a, b, c) => `${b} ${c}`;
          const state = {auth: {setup_required: true, setup_allowed: false, network_exposed: true}, setupMode: '', setupToken: ''};
          renderServerSetup();
          assert.doesNotMatch(content.innerHTML, /<form/);
          assert.match(content.innerHTML, /127\.0\.0\.1:4173\/app/);
          assert.match(content.innerHTML, /setup_token=/);
          assert.match(content.innerHTML, /SSH loopback tunnel/);
          assert.doesNotMatch(content.innerHTML, /was not accepted/);
          state.setupToken = 'Ab3_dE-fGhIjKlMnOpQrStUvWxYz0123';
          renderServerSetup();
          assert.match(content.innerHTML, /was not accepted/);
        """)


if __name__ == "__main__":
    unittest.main()

    def test_messenger_helpers(self) -> None:
        self.node(self.block("TESTABLE_MESSENGER_HELPERS") + r"""
          assert.equal(msgrConversationFromHash("#room"), null);
          assert.equal(msgrConversationFromHash("#room&c=local"), "local");
          assert.equal(msgrConversationFromHash("#room&c=" + encodeURIComponent("wav-admin")), "wav-admin");
          assert.equal(msgrConversationFromHash("#tasks&c=local"), null);
          assert.equal(msgrHash(null), "#room");
          assert.equal(msgrConversationFromHash(msgrHash("a b&c")), "a b&c");
          const m = seq => ({seq});
          assert.deepEqual(msgrMerge([m(5), m(3)], [m(4), m(5), m(9)]).map(x => x.seq), [3, 4, 5, 9]);
          assert.equal(msgrOlderOffset([m(1), m(2), m(3)]), 3);
          assert.equal(msgrOlderOffset(undefined), 0);
          assert.equal(msgrUnseen(10, 9), true);
          assert.equal(msgrUnseen(10, 10), false);
          assert.equal(msgrUnseen(0, undefined), false);
          const key = (o) => ({key: "Enter", shiftKey: false, ctrlKey: false, metaKey: false, isComposing: false, ...o});
          assert.equal(msgrEnterSends(key({}), false), true);
          assert.equal(msgrEnterSends(key({shiftKey: true}), false), false);
          assert.equal(msgrEnterSends(key({}), true), false);
          assert.equal(msgrEnterSends(key({ctrlKey: true}), true), true);
          assert.equal(msgrEnterSends(key({isComposing: true}), false), false);
          assert.equal(msgrEnterSends(key({key: "a"}), false), false);
        """)

    def test_messenger_escapes_message_text(self) -> None:
        html = self.between("function msgrMessageHtml(", "function msgrMessagesHtml(")
        self.assertIn("highlightRoomText(message.body, query)", html)
        self.assertIn("decorateRoomMentions(escapeRoomHtml(message.body))", html)
        rows = self.between("function msgrRowsHtml()", "function msgrListHeadHtml()")
        self.assertIn("${h(text)}", rows)
