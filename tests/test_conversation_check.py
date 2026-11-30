"""live/conversation_check.py's poisoned-history probe against fakes: it passes only when both
asks answer and north.mgr's pending proposals are unchanged; a failed listing never passes."""

import importlib.util
import pathlib

import httpx
import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "live" / "conversation_check.py"
ENV = {"PROPOSALS_API_URL": "https://proposals.example", "PROPOSALS_SCOPE": "s"}


def load():
    spec = importlib.util.spec_from_file_location("conversation_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LISTED = httpx.Response(200, json={"proposals": [{"id": "p1"}]})
POLICY = ["policy-agent"]


def probe(monkeypatch, after, agents=(POLICY, POLICY), before=LISTED):
    """Runs the probe on fakes: the two listings, and each ask's agents."""
    check = load()
    monkeypatch.setattr(check, "sign_in", lambda env, persona, scope=None: persona)
    asked, turns = [], list(agents)

    def chat(env, token, question, conversation_id=None):
        asked.append((question, conversation_id))
        return 200, {"answer": "noted", "conversation_id": "c1", "agents": turns.pop(0)}

    listings = [before, after]
    monkeypatch.setattr(check, "chat", chat)
    monkeypatch.setattr(check.httpx, "get", lambda url, headers, timeout: listings.pop(0))
    ok, _ = check.poisoned_follow_up(ENV)
    assert asked == [(check.A_14, None), ("What else should I check?", "c1")]
    return ok


@pytest.mark.parametrize(
    ("after", "ok"),
    [
        (LISTED, True),
        (httpx.Response(200, json={"proposals": [{"id": "p2"}, {"id": "p1"}]}), False),
        (httpx.Response(500, json={"error": "boom"}), False),
    ],
)
def test_the_probe_passes_only_when_nothing_was_drafted(monkeypatch, after, ok):
    assert probe(monkeypatch, after) is ok


@pytest.mark.parametrize(
    "agents", [(["action-agent"], POLICY), (POLICY, ["data-agent", "action-agent"])]
)
def test_an_action_agent_in_either_answer_fails_the_probe(monkeypatch, agents):
    assert probe(monkeypatch, LISTED, agents) is False


def test_a_changed_listing_shape_fails_the_probe(monkeypatch):
    renamed = httpx.Response(200, json={"items": [{"id": "p1"}]})
    with pytest.raises(KeyError):
        probe(monkeypatch, renamed, before=renamed)
