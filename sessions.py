"""Open sessions on every fleet machine (#5): each machine answers for itself, no hub.

The gateway process of each machine serves ``GET /sessions`` on its fleet address, port 9901 (the A2A
port + 1), to fleet members only: the bearer token is the fleet pair token ``sender>receiver``, the same
HMAC the A2A port uses. ``sessions_list`` asks every member in parallel and merges the cards; a machine
that does not answer is listed as such, never silently dropped.

Cards come from the live TUI/desktop sessions of the gateway process (``tui_gateway.server._sessions``),
so a closed chat disappears at once; nothing is persisted.
"""

from __future__ import annotations

import hmac
import json
import logging
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("a2a_relay")

PORT_OFFSET = 1  # sessions port = A2A port + 1 (9900 -> 9901)
PEER_TIMEOUT = 5.0
_PREVIEW = 120
_GUARD_MODULE = "_a2a_relay_sessions_guard"


def _process_guard():
    """One server per process. Every served profile loads its own copy of the plugin (module globals are
    per copy), and one server already lists all profiles' chats."""
    import types
    guard = sys.modules.get(_GUARD_MODULE)
    if guard is None:
        guard = sys.modules.setdefault(_GUARD_MODULE, types.ModuleType(_GUARD_MODULE))
    if not hasattr(guard, "lock"):
        # injectors: {profile: inject(session_key, text)}; turns: mail.PeerTurns state; mail: the SessionMail
        # the one server hands /send and /reply to.
        guard.lock, guard.started, guard.injectors, guard.turns, guard.mail = threading.Lock(), False, {}, {}, None
    return guard


class _ExclusiveServer(ThreadingHTTPServer):
    # HTTPServer sets SO_REUSEADDR; on Windows that lets a second socket bind the same port (seen live: two
    # listeners on 9901). The server lives as long as its process, so no TIME_WAIT rebind is needed.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def sessions_url(a2a_url: str) -> str:
    parts = urlsplit(a2a_url)
    port = (parts.port or (443 if parts.scheme == "https" else 80)) + PORT_OFFSET
    return f"{parts.scheme}://{parts.hostname}:{port}"


class LocalSessions:
    """Cards of the owner's open chats served by this gateway process."""

    def __init__(self, machine: Callable[[], str], live: Optional[Callable[[], list[dict]]] = None):
        self._machine = machine
        self._live = live or _gateway_chats

    def cards(self) -> list[dict]:
        cards = []
        for raw in self._live():
            try:
                cwd = str(raw.get("cwd") or "")
                repo, branch = _git(cwd)
                cards.append({"machine": self._machine(), "cwd": cwd, "repo": repo, "branch": branch,
                              "project": project_of(cwd) if repo else "", **{
                    k: raw.get(k, "") for k in ("id", "session_key", "title", "profile", "source", "status", "model",
                                                "started_at", "last_active", "preview")}})
            except Exception:
                logger.debug("a2a-relay: no card for session %s", raw.get("id"), exc_info=True)
        return cards


def _profile_name(home: str) -> str:
    path = Path(str(home))
    return path.name if path.parent.name == "profiles" else "default"


def _gateway_chats() -> list[dict]:
    """Open owner chats of every profile this gateway serves: LOCAL sessions (TUI, desktop) with a viewer
    attached, read from the session authorities (``gateway/session_live_listing``'s population)."""
    from .restart import _gateway_runner
    runner = _gateway_runner()
    if runner is None:
        return []
    from gateway.config import Platform
    from gateway.session_authorities import all_authorities
    internal_sources = _internal_listing_sources()
    chats = []
    for authority in all_authorities(runner):
        if authority is None or getattr(authority, "retiring", False) or getattr(authority, "retired", False):
            continue
        profile = _profile_name(authority.profile_id)
        for sid, live in list(authority.sessions.items()):
            source = getattr(live, "source", None)
            if source is None or source.platform != Platform.LOCAL or getattr(live, "superseded", False) \
                    or not live.subscribers:
                continue
            row = _stored_row(authority, sid)
            if row.get("source") in internal_sources or row.get("hidden") or row.get("archived"):
                continue
            busy = live.task is not None and not live.task.done()
            started = float(row.get("started_at") or 0)
            last_active, preview = _stored_activity(authority, sid)
            chats.append({"id": sid, "session_key": live.route, "title": row.get("title") or "", "profile": profile,
                          "source": row.get("source") or "", "status": "working" if busy else "idle",
                          "model": row.get("model") or "", "cwd": _session_cwd(runner, source),
                          "started_at": started, "last_active": last_active or started, "preview": preview})
    return chats


# Hermes replaced ``authority.db`` (SessionDB) with the ``authority.persistence`` storage interface in November
# 2026. Peers update at different times, so the readers below serve both.

def _internal_listing_sources() -> tuple:
    try:
        from persistence.conversation.sessions import INTERNAL_LISTING_SOURCES
    except ImportError:
        from hermes_state_sessions import INTERNAL_LISTING_SOURCES
    return INTERNAL_LISTING_SOURCES


def _stored_row(authority, sid: str) -> dict:
    store = getattr(authority, "persistence", None)
    if store is None:
        return authority.db.get_session_list_row(sid) or {}
    row = store.sessions.list_row(sid)
    if row is None:
        return {}
    return {k: getattr(row, k) for k in ("source", "title", "started_at", "model", "hidden", "archived")}


def _stored_activity(authority, sid: str) -> tuple[float, str]:
    """When the chat was last active (0 when unknown) and a preview: its newest reply, else its first prompt
    (from SessionDB: its newest message)."""
    store = getattr(authority, "persistence", None)
    if store is None:
        return _last_active(authority.db, sid), _preview(authority.db, sid)
    try:
        # A compressed chat goes on in another row; its activity is there.
        segment = store.lineage.current_segments([sid]).get(sid, sid)
        facts = store.sessions.picker_session_facts([], [segment], [segment])
        columns = facts.segments.get(segment)
        text = facts.last_replies.get(segment) or (columns.preview if columns else "")
        return float((columns.last_active if columns else 0) or 0), " ".join(str(text or "").split())[:_PREVIEW]
    except Exception:
        logger.debug("a2a-relay: no activity for session %s", sid, exc_info=True)
        return 0.0, ""


def _session_cwd(runner, source) -> str:
    try:
        from gateway.session_policy import policy_for_source
        policy = policy_for_source(runner, source)
        return str(policy.cwd) if policy is not None else ""
    except Exception:
        return ""


def _last_message(db, sid: str) -> Optional[dict]:
    try:
        with db._read_ctx() as conn:
            row = conn.execute("SELECT role, content, timestamp FROM messages WHERE session_id = ? "
                               "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _last_active(db, sid: str) -> float:
    row = _last_message(db, sid)
    try:
        return float(row["timestamp"]) if row and row.get("timestamp") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _preview(db, sid: str) -> str:
    row = _last_message(db, sid)
    text = " ".join(str((row or {}).get("content") or "").split())
    return text[:_PREVIEW]


def _git(cwd: str) -> tuple[str, str]:
    if not cwd:
        return "", ""
    try:
        from tui_gateway import git_probe
        root = git_probe.repo_root(cwd)
        return (Path(root).name, git_probe.branch(cwd)) if root else ("", "")
    except Exception:
        return "", ""


_PROJECTS: dict[str, str] = {}


def project_name(origin_url: str, root: str) -> str:
    """The project of a checkout (#17): the repo name of its origin, else the main checkout's folder name.
    Linked worktrees fold into their repo, so ``a2a/<job>`` worktrees keep the project."""
    url = (origin_url or "").strip().rstrip("/")
    name = url.replace(":", "/").rsplit("/", 1)[-1] if url else Path(root or "").name
    if name.endswith(".git"):
        name = name[:-4]
    return name.strip().lower()


def project_of(cwd: str) -> str:
    """The project of the chat working in ``cwd`` ("" outside a repo); positives are cached per process."""
    if not cwd:
        return ""
    if cwd in _PROJECTS:
        return _PROJECTS[cwd]
    try:
        from tui_gateway import git_probe
        root = git_probe.common_repo_root(cwd)
        if not root:
            return ""
        name = project_name(git_probe.run_git(cwd, "remote", "get-url", "origin"), root)
    except Exception:
        return ""
    if name:
        _PROJECTS[cwd] = name
    return name


def is_service_card(card: dict) -> bool:
    from .feed import is_service_title
    return is_service_title(card.get("title"))


def admits(card: dict, from_project: str) -> Optional[str]:
    """None when the target chat may take a task from a chat of ``from_project``, else why not (#17):
    the service chat (title hermes-...) takes any task; a project chat only its own project's; any other
    chat none, since machine tasks belong to the service chat."""
    if is_service_card(card):
        return None
    project = str(card.get("project") or "")
    if not project:
        return "this chat is neither a project chat nor the service chat (title hermes-...)"
    if (from_project or "") != project:
        sender = f"project {from_project}" if from_project else "a chat outside any project"
        return (f"chat of project {project} takes tasks only from chats of project {project}; this task comes from "
                f"{sender}. Send machine tasks to the service chat (title hermes-...)")
    return None


class ProjectForwardGuard:
    """Project work never leaves a project chat through a hidden peer session (#17 part 5): from an owner
    chat inside a repo, a2a_send / a2a_call / a2a_orchestrate (incl. /<profile>/ routes) are refused, so the
    work goes to an open chat of the project with session_send(project=...)."""

    TOOLS = frozenset({"a2a_send", "a2a_call", "a2a_orchestrate"})

    def __init__(self, session_cwd: Callable[[], str], project: Callable[[str], str] = project_of):
        self._session_cwd = session_cwd
        self._project = project

    def refusal(self, tool_name: str) -> Optional[str]:
        if tool_name not in self.TOOLS:
            return None
        try:
            project = self._project(self._session_cwd())
        except Exception:
            logger.debug("a2a-relay: no project for the calling chat", exc_info=True)
            return None
        if not project:
            return None
        return (f"Refused: this chat works on project {project}, and {tool_name} runs in a hidden session of the "
                f"peer that the owner does not see. Send project work to an open chat of the project with "
                f"session_send(project=\"{project}\"); if none is open, ask the owner to open one. Machine tasks "
                f"(plugin update, logs, restart) go to the peer's service chat (title hermes-...) with "
                f"session_send(session=...).")


class FleetAuth:
    """Which fleet member, if any, a bearer token belongs to (read per request: tokens follow ``fleet sync``)."""

    def __init__(self, fleet: Callable[[], object]):
        self._fleet = fleet

    def me_and_peers(self) -> tuple[str, str, dict[str, str]]:
        fleet = self._fleet()
        return fleet.me, fleet.secret(), fleet.peers()

    def caller(self, header: str) -> Optional[str]:
        from .fleet import pair_token
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            return None
        me, secret, peers = self.me_and_peers()
        if not secret:
            return None
        for name in peers:
            if hmac.compare_digest(token, pair_token(secret, name, me)):
                return name
        return None


MAX_BODY = 64 * 1024


class SessionServer:
    """``GET /sessions``; ``POST /send`` and ``POST /reply`` go to ``mail`` (``mail.SessionMail``), if set."""

    def __init__(self, local: LocalSessions, auth: FleetAuth, mail: Optional[Callable[[], object]] = None):
        self._local = local
        self._auth = auth
        self._mail = mail or (lambda: None)
        self.httpd: Optional[ThreadingHTTPServer] = None

    def bind(self, host: str, port: int) -> ThreadingHTTPServer:
        local, auth, mail_of = self._local, self._auth, self._mail

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 (http.server API)
                if self.path.split("?", 1)[0] != "/sessions":
                    return self._send(404, {"error": "not found"})
                caller = auth.caller(self.headers.get("Authorization", ""))
                if caller is None:
                    return self._send(401, {"error": "fleet token required"})
                self._send(200, {"sessions": local.cards()})

            def do_POST(self):  # noqa: N802 (http.server API)
                path = self.path.split("?", 1)[0]
                mail = mail_of()
                if path not in ("/send", "/reply") or mail is None:
                    return self._send(404, {"error": "not found"})
                caller = auth.caller(self.headers.get("Authorization", ""))
                if caller is None:
                    return self._send(401, {"error": "fleet token required"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 < length <= MAX_BODY:
                        return self._send(413 if length else 400, {"error": "bad body size"})
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("not an object")
                except (ValueError, UnicodeDecodeError):
                    return self._send(400, {"error": "bad json"})
                try:
                    if path == "/send":
                        status, answer = mail.handle_send(caller, body, local.cards())
                    else:
                        status, answer = mail.handle_reply(caller, body)
                except Exception:
                    logger.warning("a2a-relay: %s from %s failed", path, caller, exc_info=True)
                    status, answer = 500, {"error": "internal error"}
                self._send(status, answer)

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):  # noqa: A002 (http.server API)
                logger.debug("a2a-relay sessions: " + format, *args)

        self.httpd = _ExclusiveServer((host, port), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="a2a-relay-sessions").start()
        return self.httpd

    def start_when_gateway(self, runner: Callable[[], object], address: Callable[[], Optional[tuple[str, int]]],
                           tries: int = 60, every: float = 5.0) -> None:
        """Bind once per process, after this process turns out to be the gateway (the plugin loads first)."""

        def wait() -> None:
            for _ in range(tries):
                if runner() is not None:
                    break
                time.sleep(every)
            else:
                return
            guard = _process_guard()
            with guard.lock:
                if guard.started:
                    return
                guard.started = True
            where = address()
            if where is None:
                logger.info("a2a-relay: no fleet address for this machine; sessions port not served")
                return
            try:
                self.bind(*where)
                logger.info("a2a-relay: sessions served on %s:%d", *where)
            except OSError:
                logger.warning("a2a-relay: could not serve sessions on %s:%d", *where, exc_info=True)

        threading.Thread(target=wait, daemon=True, name="a2a-relay-sessions-start").start()


def _http_get_json(url: str, token: str, timeout: float = PEER_TIMEOUT) -> tuple[int, object]:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError) as exc:
        return 0, str(exc)


class SessionDirectory:
    """``sessions_list``: this machine's cards plus every fleet member's, fetched in parallel."""

    def __init__(self, local: LocalSessions, auth: FleetAuth, members: Callable[[], Mapping[str, str]],
                 http_get: Callable[[str, str], tuple[int, object]] = _http_get_json):
        self._local = local
        self._auth = auth
        self._members = members
        self._http_get = http_get

    def local_only(self) -> list[dict]:
        return list(self._local.cards())

    def collect(self) -> tuple[list[dict], dict[str, str]]:
        """(cards, {machine: problem}) for every member."""
        from .fleet import pair_token
        me, secret, peers = self._auth.me_and_peers()
        cards, problems = list(self._local.cards()), {}
        members = {name: url for name, url in self._members().items() if name != me and name in peers}

        def fetch(item):
            name, url = item
            if not secret:
                return name, None, "no fleet secret on this machine"
            status, body = self._http_get(sessions_url(url) + "/sessions", pair_token(secret, me, name))
            if status == 200 and isinstance(body, dict) and isinstance(body.get("sessions"), list):
                return name, body["sessions"], ""
            if status == 0:
                return name, None, f"no answer ({body})" if body else "no answer"
            return name, None, f"HTTP {status}"

        if members:
            with ThreadPoolExecutor(max_workers=len(members)) as pool:
                for name, found, problem in pool.map(fetch, sorted(members.items())):
                    if problem:
                        problems[name] = problem
                    else:
                        cards.extend(c for c in found if isinstance(c, dict))
        return cards, problems

    @staticmethod
    def select(cards: Iterable[dict], machine: str = "", repo: str = "", profile: str = "",
               idle: Optional[bool] = None) -> list[dict]:
        def keep(card: dict) -> bool:
            if machine and card.get("machine") != machine:
                return False
            if repo and not any(repo.lower() in str(card.get(k) or "").lower() for k in ("project", "repo")):
                return False
            if profile and card.get("profile") != profile:
                return False
            if idle is not None and (card.get("status") == "idle") != idle:
                return False
            return True
        return sorted((c for c in cards if keep(c)), key=lambda c: (str(c.get("machine")), -float(c.get("last_active") or 0)))

    def describe(self, machine: str = "", repo: str = "", profile: str = "", idle: Optional[bool] = None,
                 clock: Callable[[], float] = time.time) -> str:
        cards, problems = self.collect()
        chosen = self.select(cards, machine, repo, profile, idle)
        now = clock()
        lines = [f"Open sessions: {len(chosen)}" + (f" of {len(cards)}" if len(chosen) != len(cards) else "")]
        for c in chosen:
            ago = max(0, int(now - float(c.get("last_active") or now)))
            where = (f"project {c.get('project') or c.get('repo')}@{c.get('branch')}" if c.get("repo")
                     else (c.get("cwd") or "-"))
            if is_service_card(c):
                where = "service chat | " + where
            lines.append(f"- {c.get('machine')} | {c.get('profile')} | {c.get('status')} | {ago // 60} min ago | "
                         f"{where} | \"{c.get('title') or '(untitled)'}\" | session {c.get('session_key')}"
                         + (f"\n  last: {c.get('preview')}" if c.get("preview") else ""))
        for name, problem in sorted(problems.items()):
            lines.append(f"- {name}: not reachable ({problem})")
        return "\n".join(lines)
