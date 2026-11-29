"""live/run_cases.py against fakes: a fast case (D-047) that falls back is asked once more, and
fails only when both answers took the slow path; every answer is judged."""

import importlib.util
import pathlib

from margin_evals.cases import Case, Expect, load_cases

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "live" / "run_cases.py"
FAST = ["step:fast", "done"]
SLOW = ["step:fast", "step:route", "step:data-agent", "lead", "step:compose", "done"]
RIGHT = {"answer": "North dairy margin was 24.1% in September 2026.", "agents": ["data-agent"]}
WRONG = {"answer": "North dairy margin was 19.0%.", "agents": ["data-agent"]}


def load():
    spec = importlib.util.spec_from_file_location("run_cases", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def live_case(fast=True):
    expect = Expect(contains=("24.1",), fast=fast)
    return Case("G-D03", "golden", 4, "north.mgr", "Dairy margin?", expect, suite="live")


def scripted(monkeypatch, runner, *turns):
    """chat_stream answers each turn in order: (body, event names)."""
    asked = []

    def chat_stream(env, token, question, conversation_id=None, trace_id=None):
        body, names = turns[len(asked)]
        asked.append(trace_id)
        return 200, body, [(name, 0.1) for name in names]

    monkeypatch.setattr(runner, "chat_stream", chat_stream)
    return asked


def test_a_fast_answer_is_asked_once(monkeypatch):
    runner = load()
    asked = scripted(monkeypatch, runner, (RIGHT, FAST))
    traces = {}
    assert runner.run_case({}, live_case(), "t", None, traces, stream=True)[0] == []
    assert len(asked) == 1 and list(traces) == ["G-D03"]


def test_a_cold_fallback_then_a_fast_answer_passes(monkeypatch):
    runner = load()
    asked = scripted(monkeypatch, runner, (RIGHT, SLOW), (RIGHT, FAST))
    traces = {}
    problems, lines = runner.run_case({}, live_case(), "t", None, traces, stream=True)
    assert problems == [] and len(asked) == 2 and list(traces) == ["G-D03", "G-D03#2"]
    assert sum("24.1" in line for line in lines) == 2 and any("once more" in x for x in lines)


def test_two_fallbacks_fail_the_case(monkeypatch):
    runner = load()
    scripted(monkeypatch, runner, (RIGHT, SLOW), (RIGHT, SLOW))
    problems, _ = runner.run_case({}, live_case(), "t", None, {}, stream=True)
    assert problems == ["took the slow path twice (D-047's fast lane fell back)"]


def test_a_wrong_first_answer_fails_even_when_the_retry_is_right(monkeypatch):
    runner = load()
    scripted(monkeypatch, runner, (WRONG, SLOW), (RIGHT, FAST))
    problems, _ = runner.run_case({}, live_case(), "t", None, {}, stream=True)
    assert problems == ["answer lacks '24.1'"]


def test_a_case_not_marked_fast_is_never_asked_twice(monkeypatch):
    runner = load()
    asked = scripted(monkeypatch, runner, (RIGHT, SLOW))
    assert runner.run_case({}, live_case(fast=False), "t", None, {}, stream=True)[0] == []
    assert len(asked) == 1


def test_the_json_path_cannot_see_the_steps_and_asks_once(monkeypatch):
    runner = load()
    asked = []
    monkeypatch.setattr(
        runner, "chat", lambda env, t, q, c=None, trace=None: asked.append(q) or (200, RIGHT)
    )
    assert runner.run_case({}, live_case(), "t", None, {}, stream=False)[0] == []
    assert len(asked) == 1


def test_fixture_cases_run_only_with_fixtures():
    runner, cases = load(), load_cases()
    plain = {c.id for c in runner.selected(cases, milestone=11, ids=[], fixtures=False)}
    assert "A-14" not in plain and "A-10" in plain
    both = runner.selected(cases, milestone=11, ids=["A-14", "A-10"], fixtures=True)
    assert {c.id for c in both} == {"A-14", "A-10"}
