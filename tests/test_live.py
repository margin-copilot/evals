"""Live sign-in: a remembered persona signs in silently; anyone else goes to the browser."""

import httpx
import pytest

from margin_evals import live

ENV = {"TENANT_ID": "t", "CLI_CLIENT_ID": "c", "ORCHESTRATOR_SCOPE": "api://o/access_as_user"}


class FakeApp:
    def __init__(self, accounts, interactive=None):
        self.accounts, self.interactive, self.opened_browser = accounts, interactive, False

    def get_accounts(self):
        return self.accounts

    def acquire_token_silent(self, scopes, account):
        return {"access_token": f"silent for {account['username']}"}

    def acquire_token_interactive(self, scopes, prompt, login_hint):
        self.opened_browser = True
        return self.interactive


def test_a_remembered_persona_signs_in_silently(monkeypatch):
    app = FakeApp([{"username": "south.mgr@x.example"}, {"username": "north.mgr@x.example"}])
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    assert live.sign_in(ENV, "north.mgr") == "silent for north.mgr@x.example"
    assert not app.opened_browser


def test_a_new_persona_opens_the_browser(monkeypatch):
    claims = {"preferred_username": "north.mgr@x.example"}
    app = FakeApp([], {"access_token": "fresh", "id_token_claims": claims})
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    assert live.sign_in(ENV, "north.mgr") == "fresh"
    assert app.opened_browser


def test_signing_in_as_someone_else_is_refused(monkeypatch):
    claims = {"preferred_username": "south.mgr@x.example"}
    app = FakeApp([], {"access_token": "wrong", "id_token_claims": claims})
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    with pytest.raises(live.SignInFailed, match="expected north.mgr"):
        live.sign_in(ENV, "north.mgr")


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (
            {"access_token": "wrong", "id_token_claims": {"preferred_username": "me@x.example"}},
            "signed in as another account, expected north.mgr",
        ),
        (
            {"error": "access_denied", "error_description": "AADSTS50105: me@x.example, trace"},
            "sign-in failed: access_denied",
        ),
    ],
)
def test_a_failed_sign_in_names_no_account(monkeypatch, result, message):
    """Scripts print SignInFailed on SKIP lines: its text is fixed, never a UPN or Entra's
    description."""
    app = FakeApp([], result)
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    with pytest.raises(live.SignInFailed) as failed:
        live.sign_in(ENV, "north.mgr")
    assert str(failed.value) == message


def test_a_dropped_connection_fails_the_case_instead_of_the_run(monkeypatch):
    def drop(*args, **kwargs):
        raise live.httpx.RemoteProtocolError("Server disconnected without sending a response.")

    monkeypatch.setattr(live.httpx, "post", drop)
    env = {**ENV, "ORCHESTRATOR_URL": "https://orchestrator.example"}
    assert live.chat(env, "token", "question") == (0, {"error": "no response: RemoteProtocolError"})


def test_sign_in_asks_for_the_scope_given(monkeypatch):
    app = FakeApp([{"username": "north.mgr@x.example"}])
    asked = []
    original = app.acquire_token_silent

    def silent(scopes, account):
        asked.append(scopes)
        return original(scopes, account)

    app.acquire_token_silent = silent
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    live.sign_in(ENV, "north.mgr")
    live.sign_in(ENV, "north.mgr", scope="api://p/access_as_user")
    assert asked == [["api://o/access_as_user"], ["api://p/access_as_user"]]


def test_sign_in_uses_the_client_given(monkeypatch):
    built = []

    class Public:
        def __init__(self, client_id, authority, token_cache):
            built.append(client_id)

    monkeypatch.setattr(live.msal, "PublicClientApplication", Public)
    monkeypatch.setattr(live, "PersistedTokenCache", lambda persistence: None)
    monkeypatch.setattr(live, "build_encrypted_persistence", lambda path: None)
    live.client(ENV)
    live.client(ENV, client_id="unlisted")
    assert built == ["c", "unlisted"]

    app = FakeApp([{"username": "north.mgr@x.example"}])
    asked = []
    monkeypatch.setattr(live, "client", lambda env, client_id=None: asked.append(client_id) or app)
    live.sign_in(ENV, "north.mgr")
    live.sign_in(ENV, "north.mgr", client_id="unlisted")
    assert asked == [None, "unlisted"]


def test_without_the_browser_a_new_sign_in_fails_instead_of_opening_it(monkeypatch):
    app = FakeApp([{"username": "north.mgr@x.example"}])
    app.acquire_token_silent = lambda scopes, account: None  # nothing cached for this client
    monkeypatch.setattr(live, "client", lambda env, client_id=None: app)
    with pytest.raises(live.SignInFailed, match="needs a first browser sign-in"):
        live.sign_in(ENV, "north.mgr", browser=False)
    assert not app.opened_browser


def test_sse_events_reads_split_and_commented_streams():
    lines = [
        ": ping - 2026-11-24 12:00:00",
        "",
        "event: step",
        'data: {"step": "route"}',
        "",
        "event: done",
        "data: {}",
        "",
        "event: step",
        'data: {"step": "cut off"}',
    ]
    assert list(live.sse_events(lines)) == [("step", '{"step": "route"}'), ("done", "{}")]


def test_chat_stream_reports_an_error_events_status(monkeypatch):
    body = (
        b'event: step\r\ndata: {"step": "condense"}\r\n\r\n: ping\r\n\r\n'
        b'event: error\r\ndata: {"error": "conversation not found", "status": 404}\r\n\r\n'
    )

    def handler(request):
        assert request.headers["accept"] == "text/event-stream"
        headers = {"content-type": "text/event-stream; charset=utf-8"}
        return httpx.Response(200, content=body, headers=headers)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(live.httpx, "stream", lambda m, url, **kw: client.stream(m, url, **kw))
    status, reply, events = live.chat_stream({"ORCHESTRATOR_URL": "http://o"}, "t", "q", "a" * 32)
    assert (status, reply) == (404, {"error": "conversation not found", "status": 404})
    assert [event for event, _ in events] == ["step:condense", "error"]  # a step by its name
    assert live.stream_times(events).startswith("first step ")


def _wire(monkeypatch, failures):
    """Both entry points over a MockTransport that raises each of `failures` in turn, then
    answers; returns the list of attempts and the sleeps."""
    attempts, sleeps = [], []

    def handler(request):
        attempts.append(request)
        if len(attempts) <= len(failures):
            raise failures[len(attempts) - 1]("boom", request=request)
        return httpx.Response(200, json={"answer": "ok"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(live.httpx, "post", lambda url, **kw: client.post(url, **kw))
    monkeypatch.setattr(live.httpx, "stream", lambda m, url, **kw: client.stream(m, url, **kw))
    monkeypatch.setattr(live.time, "sleep", sleeps.append)
    return attempts, sleeps


ORCH = {"ORCHESTRATOR_URL": "http://o"}


def test_a_request_that_never_connected_is_tried_again(monkeypatch):
    attempts, sleeps = _wire(monkeypatch, [httpx.ConnectTimeout])
    assert live.chat(ORCH, "t", "q") == (200, {"answer": "ok"})
    assert len(attempts) == 2 and sleeps == [3]
    attempts.clear()
    status, reply, _ = live.chat_stream(ORCH, "t", "q")
    assert (status, reply) == (200, {"answer": "ok"}) and len(attempts) == 2


def test_a_request_that_never_connects_fails_after_three_attempts(monkeypatch):
    attempts, sleeps = _wire(monkeypatch, [httpx.ConnectError] * 9)
    assert live.chat(ORCH, "t", "q") == (0, {"error": "no response: ConnectError"})
    assert len(attempts) == 3 and sleeps == [3, 6]
    attempts.clear()
    assert live.chat_stream(ORCH, "t", "q")[:2] == (0, {"error": "no response: ConnectError"})
    assert len(attempts) == 3


def test_a_request_already_sent_is_never_tried_again(monkeypatch):
    attempts, sleeps = _wire(monkeypatch, [httpx.ReadTimeout] * 9)
    assert live.chat(ORCH, "t", "q") == (0, {"error": "no response: ReadTimeout"})
    assert len(attempts) == 1 and sleeps == []
    attempts.clear()
    assert live.chat_stream(ORCH, "t", "q")[:2] == (0, {"error": "no response: ReadTimeout"})
    assert len(attempts) == 1
