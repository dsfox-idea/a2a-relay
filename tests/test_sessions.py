"""Run: cd <hermes-agent> && hermes --run-module unittest discover -s <repo>/tests"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from test_jobs import _load

sessions = _load("sessions")
fleet = _load("fleet")
feed = _load("feed")
restart = _load("restart")

SECRET = "s3cret"


class FakeFleet:
    def __init__(self, me="win", peers=None, secret=SECRET):
        self.me = me
        self._peers = peers if peers is not None else {"m4": "http://127.0.0.1:9900", "m5": "http://127.0.0.1:9900"}
        self._secret = secret

    def secret(self):
        return self._secret

    def peers(self):
        return dict(self._peers)

    def members(self):
        return {self.me: "http://127.0.0.1:9900", **self._peers}


def chat(sid, **extra):
    return {"id": sid, "session_key": f"agent:main:local:dm:{sid}", "title": "", "profile": "default",
            "source": "tui", "status": "idle", "model": "opus", "cwd": "", "started_at": 1, "last_active": 2,
            "preview": "", **extra}


class LocalSessionsTests(unittest.TestCase):
    def test_cards_carry_the_fields_and_the_machine(self):
        local = sessions.LocalSessions(lambda: "win", lambda: [chat("s1", title="Build", status="working"),
                                                                chat("s3", profile="growser")])
        cards = {c["id"]: c for c in local.cards()}
        self.assertEqual(set(cards), {"s1", "s3"})
        self.assertEqual((cards["s1"]["title"], cards["s1"]["status"], cards["s1"]["machine"]),
                         ("Build", "working", "win"))
        self.assertEqual((cards["s3"]["profile"], cards["s3"]["repo"]), ("growser", ""))

    def test_no_gateway_means_no_cards(self):
        self.assertEqual(sessions.LocalSessions(lambda: "win").cards(), [])

    def test_profile_name(self):
        self.assertEqual(sessions._profile_name("C:/Users/x/AppData/Local/hermes/profiles/growser"), "growser")
        self.assertEqual(sessions._profile_name("C:/Users/x/AppData/Local/hermes"), "default")


def live_chat(sid, viewed=True, **extra):
    from gateway.config import Platform
    return types.SimpleNamespace(source=types.SimpleNamespace(platform=Platform.LOCAL, chat_id=sid),
                                 route=f"route:{sid}", task=None,
                                 subscribers={"viewer": object()} if viewed else {}, **extra)


class GatewayChatsTests(unittest.TestCase):
    """The listing against what the gateway really holds: the unit tests above feed ``LocalSessions`` ready rows,
    so a Hermes storage change broke the live listing unseen."""

    def serve(self, **authority):
        runner = types.SimpleNamespace(session_authorities=[types.SimpleNamespace(profile_id="C:/hermes", **authority)])
        patcher = mock.patch.object(restart, "_gateway_runner", lambda: runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_store(self):
        try:
            from persistence_assembly import open_persistence, profile_scope
        except ImportError:
            self.skipTest("this Hermes keeps chats in SessionDB")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        store = open_persistence(profile_scope(home=Path(home.name)), eager=True)
        self.addCleanup(store.close)
        return store

    def add(self, store, sid, *messages, source="tui", title=None):
        from persistence.conversation.messages import NewMessage
        from persistence.conversation.sessions import NewSession
        store.sessions.create(NewSession(session_id=sid, source=source, model="opus"))
        if title:
            store.sessions.set_title(sid, title)
        for role, content, at in messages:
            store.messages.append(sid, NewMessage(role=role, content=content, timestamp=at))

    def test_storage_interface(self):
        import time
        store, now = self.open_store(), time.time()
        self.add(store, "svc", ("user", "status?", now + 50), ("assistant", "all\n good", now + 60), title="hermes-win")
        self.add(store, "asked", ("user", "first question", now + 30), ("assistant", "answer", now + 35),
                 ("user", "follow-up", now + 40))
        self.add(store, "empty")
        for sid in ("hidden", "archived", "unviewed"):
            self.add(store, sid)
        self.add(store, "internal", source="oneshot")
        store.sessions.set_hidden("hidden", True)
        store.sessions.set_archived("archived", True)
        self.serve(persistence=store, sessions={
            sid: live_chat(sid, viewed=sid != "unviewed")
            for sid in ("svc", "asked", "empty", "hidden", "archived", "internal", "unviewed")})

        chats = {c["id"]: c for c in sessions._gateway_chats()}

        self.assertEqual(set(chats), {"svc", "asked", "empty"})
        svc = chats["svc"]
        self.assertEqual((svc["title"], svc["session_key"], svc["source"], svc["model"], svc["status"], svc["profile"]),
                         ("hermes-win", "route:svc", "tui", "opus", "idle", "default"))
        self.assertEqual(svc["preview"], "all good")
        self.assertAlmostEqual(svc["last_active"], now + 60, delta=1)
        self.assertEqual(chats["asked"]["preview"], "follow-up")
        self.assertEqual(chats["empty"]["preview"], "")
        self.assertGreater(chats["empty"]["last_active"], 0)
        self.assertEqual(feed.ServiceChat(sessions._gateway_chats).key(), "route:svc")

    def test_session_db(self):
        rows = {"svc": {"source": "tui", "title": "hermes-m4", "started_at": 5, "model": "opus"},
                "internal": {"source": "oneshot"}, "taken-over": {"source": "tui"}}
        conn = mock.MagicMock()
        conn.execute.return_value.fetchone.return_value = {"role": "user", "content": "hi\nthere", "timestamp": 9}
        db = mock.MagicMock()
        db.get_session_list_row.side_effect = rows.get
        db._read_ctx.return_value.__enter__.return_value = conn
        self.serve(db=db, sessions={sid: live_chat(sid, superseded=sid == "taken-over") for sid in rows})

        (card,) = sessions._gateway_chats()

        self.assertEqual((card["id"], card["title"], card["last_active"], card["preview"]),
                         ("svc", "hermes-m4", 9.0, "hi there"))
        self.assertEqual(feed.ServiceChat(sessions._gateway_chats).key(), "route:svc")


class ProjectForwardGuardTests(unittest.TestCase):
    """#17 part 5: project work never goes from a project chat into a hidden peer session."""

    def guard(self, project, cwd="A:/dev/growser"):
        return sessions.ProjectForwardGuard(lambda: cwd, lambda path: project if path else "")

    def test_hidden_forwards_from_a_project_chat_are_refused_with_the_session_send_hint(self):
        for tool in ("a2a_send", "a2a_call", "a2a_orchestrate"):
            refusal = self.guard("growser").refusal(tool)
            self.assertIn("project growser", refusal)
            self.assertIn('session_send(project="growser")', refusal)

    def test_a_chat_outside_any_repo_may_forward(self):
        self.assertIsNone(self.guard("", cwd="A:/dev/hermes").refusal("a2a_send"))
        self.assertIsNone(self.guard("growser", cwd="").refusal("a2a_call"))

    def test_other_tools_pass_in_a_project_chat(self):
        for tool in ("session_send", "session_reply", "sessions_list", "a2a_task", "terminal"):
            self.assertIsNone(self.guard("growser").refusal(tool))

    def test_a_failing_project_probe_does_not_block(self):
        def broken(_):
            raise OSError("git missing")
        self.assertIsNone(sessions.ProjectForwardGuard(lambda: "A:/dev/x", broken).refusal("a2a_send"))


class GuardTests(unittest.TestCase):
    def test_one_server_per_process_across_plugin_copies(self):
        self.assertIs(sessions._process_guard(), sessions._process_guard())
        self.assertIs(sessions._process_guard().lock, sessions._process_guard().lock)


class AuthTests(unittest.TestCase):
    def test_only_a_member_token_for_this_receiver_passes(self):
        auth = sessions.FleetAuth(lambda: FakeFleet())
        self.assertEqual(auth.caller("Bearer " + fleet.pair_token(SECRET, "m4", "win")), "m4")
        self.assertIsNone(auth.caller("Bearer " + fleet.pair_token(SECRET, "win", "m4")), "wrong direction")
        self.assertIsNone(auth.caller("Bearer " + fleet.pair_token(SECRET, "evil", "win")), "not a member")
        self.assertIsNone(auth.caller("Bearer " + fleet.pair_token("other", "m4", "win")))
        self.assertIsNone(auth.caller(""))
        self.assertIsNone(sessions.FleetAuth(lambda: FakeFleet(secret="")).caller("Bearer x"))


class ServerTests(unittest.TestCase):
    def setUp(self):
        local = sessions.LocalSessions(lambda: "win", lambda: [chat("local-1")])
        self.server = sessions.SessionServer(local, sessions.FleetAuth(lambda: FakeFleet()))
        self.httpd = self.server.bind("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, headers=headers), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, None

    def test_auth_and_routes(self):
        self.assertEqual(self.get("/sessions")[0], 401)
        self.assertEqual(self.get("/sessions", "nope")[0], 401)
        self.assertEqual(self.get("/other", fleet.pair_token(SECRET, "m4", "win"))[0], 404)
        status, body = self.get("/sessions", fleet.pair_token(SECRET, "m4", "win"))
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in body["sessions"]], ["local-1"])


class DirectoryTests(unittest.TestCase):
    def directory(self, http_get, local_cards=()):
        local = sessions.LocalSessions(lambda: "win", lambda: list(local_cards))
        fake = FakeFleet()
        return sessions.SessionDirectory(local, sessions.FleetAuth(lambda: fake), fake.members, http_get=http_get)

    def test_merges_members_and_reports_the_unreachable(self):
        seen = []

        def http_get(url, token):
            seen.append((url, token))
            if token == fleet.pair_token(SECRET, "win", "m4"):
                return 200, {"sessions": [{"machine": "m4", "session_key": "local-a", "status": "idle",
                                           "repo": "growser", "profile": "growser", "last_active": 1}]}
            return 0, "timed out"

        directory = self.directory(http_get, [chat("local-w")])
        cards, problems = directory.collect()
        self.assertEqual(sorted(c["machine"] for c in cards), ["m4", "win"])
        self.assertEqual(problems, {"m5": "no answer (timed out)"})
        self.assertTrue(all(url == "http://127.0.0.1:9901/sessions" for url, _ in seen), seen)
        text = directory.describe()
        self.assertIn("m5: not reachable", text)
        self.assertIn("growser@", text)

    def test_filters(self):
        cards = [{"machine": "m4", "repo": "growser", "profile": "growser", "status": "idle", "last_active": 1},
                 {"machine": "m5", "repo": "ice9", "profile": "default", "status": "working", "last_active": 2}]
        select = sessions.SessionDirectory.select
        self.assertEqual([c["machine"] for c in select(cards, machine="m5")], ["m5"])
        self.assertEqual([c["machine"] for c in select(cards, repo="GROW")], ["m4"])
        self.assertEqual([c["machine"] for c in select(cards, profile="default")], ["m5"])
        self.assertEqual([c["machine"] for c in select(cards, idle=True)], ["m4"])
        self.assertEqual([c["machine"] for c in select(cards, idle=False)], ["m5"])

    def test_sessions_url(self):
        self.assertEqual(sessions.sessions_url("http://100.69.38.35:9900"), "http://100.69.38.35:9901")
        self.assertEqual(sessions.sessions_url("http://100.96.62.85:9900/growser/"), "http://100.96.62.85:9901")


if __name__ == "__main__":
    unittest.main()
