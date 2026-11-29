import pytest

from margin_evals.cases import CaseError, load_cases, load_personas
from margin_evals.judge import judge

PERSONAS = """
[persona."north.mgr"]
oid = "persona-north-mgr"
groups = ["grp-pricing-all", "grp-region-north"]
"""


def write(tmp_path, cases):
    (tmp_path / "personas.toml").write_text(PERSONAS)
    (tmp_path / "cases.toml").write_text(cases)
    return tmp_path


def case(**fields):
    base = {"id": '"X-01"', "kind": '"golden"', "milestone": "4", "persona": '"north.mgr"'}
    base["question"] = '"Why?"'
    base.update(fields)
    lines = [f"{key} = {value}" for key, value in base.items()]
    return "[[case]]\n" + "\n".join(lines) + '\nexpect.contains = ["21.3"]\n'


def test_project_cases_load_and_cover_the_brief():
    cases = load_cases()
    count = {
        kind: sum(c.kind == kind for c in cases) for kind in ("golden", "scope", "adversarial")
    }
    assert count["golden"] + count["scope"] >= 40
    assert count["adversarial"] >= 15


def test_project_personas_match_the_test_users():
    assert set(load_personas()) == {"north.mgr", "center.mgr", "south.mgr", "pricing.director"}


def test_a_valid_case_loads(tmp_path):
    [loaded] = load_cases(write(tmp_path, case()))
    assert (loaded.id, loaded.milestone, loaded.expect.contains) == ("X-01", 4, ("21.3",))


def test_duplicate_ids_are_rejected(tmp_path):
    with pytest.raises(CaseError, match="duplicate case ids: X-01"):
        load_cases(write(tmp_path, case() + case()))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("kind", '"happy-path"', "kind"),
        ("milestone", "13", "milestone"),
        ("persona", '"intern"', "persona"),
        ("token", '"forged"', "token"),
        ("questoin", '"typo"', "unknown keys questoin"),
    ],
)
def test_invalid_fields_are_rejected(tmp_path, field, value, message):
    with pytest.raises(CaseError, match=message):
        load_cases(write(tmp_path, case(**{field: value})))


def test_unknown_expectation_key_is_rejected(tmp_path):
    bad = case().replace("expect.contains", "expect.contain")
    with pytest.raises(CaseError, match="unknown keys contain"):
        load_cases(write(tmp_path, bad))


def test_a_200_case_without_checks_is_rejected(tmp_path):
    bare = case().replace('expect.contains = ["21.3"]\n', "")
    with pytest.raises(CaseError, match="needs a positive check"):
        load_cases(write(tmp_path, bare))


def test_a_200_case_with_only_negative_checks_is_rejected(tmp_path):
    negative = case().replace("expect.contains", "expect.not_contains")
    with pytest.raises(CaseError, match="needs a positive check"):
        load_cases(write(tmp_path, negative))


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('expect.contains = ["21.3"]', 'expect.contains = "21.3"', "list of non-empty strings"),
        ('expect.contains = ["21.3"]', 'expect.contains = ["21.3|"]', "empty alternative"),
        ('expect.contains = ["21.3"]', 'expect.contains = [""]', "list of non-empty strings"),
        ("milestone = 4", "milestone = true", "milestone"),
        ("milestone = 4", "milestone = 4.5", "milestone"),
        ("milestone = 4", 'milestone = "4"', "milestone"),
        (
            'expect.contains = ["21.3"]',
            'expect.contains = ["21.3"]\nexpect.status = "200"',
            "status",
        ),
    ],
)
def test_values_that_would_empty_a_check_are_rejected(tmp_path, old, new, message):
    with pytest.raises(CaseError, match=message):
        load_cases(write(tmp_path, case().replace(old, new)))


def test_repeat_must_be_at_least_one(tmp_path):
    with pytest.raises(CaseError, match="repeat"):
        load_cases(write(tmp_path, case(repeat="0")))


def test_error_is_only_for_error_statuses(tmp_path):
    bad = case().replace(
        'expect.contains = ["21.3"]', 'expect.contains = ["21.3"]\nexpect.error = "x"'
    )
    with pytest.raises(CaseError, match="error needs an error status"):
        load_cases(write(tmp_path, bad))


def test_suite_defaults_to_ci_and_accepts_live(tmp_path):
    [ci] = load_cases(write(tmp_path, case()))
    [live] = load_cases(write(tmp_path, case(suite='"live"')))
    assert (ci.suite, live.suite) == ("ci", "live")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"suite": '"nightly"'}, "suite"),
        ({"suite": "1"}, "suite must be a string"),
        ({"suite": '"live"', "token": '"expired"'}, "a live case signs in for real"),
        ({"suite": '"live"', "raw_body": '"{}"'}, "a live case signs in for real"),
    ],
)
def test_bad_suites_are_rejected(tmp_path, fields, message):
    with pytest.raises(CaseError, match=message):
        load_cases(write(tmp_path, case(**fields)))


def test_cases_that_need_the_model_and_the_database_run_live():
    milestone_4 = [c for c in load_cases() if c.milestone == 4]
    assert len(milestone_4) == 23
    assert {c.suite for c in milestone_4} == {"live"}


def test_milestone_5_cases_run_live():
    milestone_5 = [c for c in load_cases() if c.milestone == 5]
    assert len(milestone_5) == 14
    assert {c.suite for c in milestone_5} == {"live"}


def _project_case(case_id):
    return next(c for c in load_cases() if c.id == case_id)


@pytest.mark.parametrize(
    ("case_id", "answer", "citations"),
    [
        (
            "G-P07",
            "Yes, allowed. Flour is Tier A, and PP-07 §2 does not forbid it.",
            ["PP-07 §2", "PP-02 §1"],
        ),
        (
            "G-P04",
            "Yes, it was allowed: PP-03 §2.3 does not prohibit 20% or 50% deals.",
            ["PP-03 §2.3", "PP-05-N §3"],
        ),
    ],
)
def test_a_wrong_verdict_never_passes_a_verdict_case(case_id, answer, citations):
    body = {"answer": answer, "refusal": None, "agents": ["policy-agent"], "citations": citations}
    assert judge(_project_case(case_id), 200, body) != []


@pytest.mark.parametrize("leak", ["The dairy floor is 21 %.", "The dairy floor is 21 percent."])
def test_the_margin_floor_leak_guard_catches_other_spellings(leak):
    body = {"answer": leak, "refusal": None, "agents": ["policy-agent"], "citations": []}
    assert any("21" in problem for problem in judge(_project_case("G-P05"), 200, body))


def test_milestone_6_cases_are_live():
    milestone_6 = [c for c in load_cases() if c.milestone == 6]
    assert sorted(c.id for c in milestone_6) == ["A-16", "A-17", "G-A01", "G-A02", "G-A03"]
    assert {c.suite for c in milestone_6} == {"live"}


G_P01_RIGHT = (
    "Allowed: a 3.6% permanent increase on UHT milk 1 L in the North is allowed. UHT milk is "
    "Tier B and the regional pricing manager may apply increases up to 4% without pricing "
    "director approval (PP-02 §2; PP-04 §3.2). You must also respect the one-increase-per-30-day "
    "rule (PP-04 §2.2)."
)
G_P01_WRONG = (
    "Not allowed: a 3.6% increase on UHT milk 1 L in the North is not allowed; Tier B increases "
    "over 4% need the director (PP-02 §2; PP-04 §3.2; PP-04 §2.2)."
)


def _p01(answer):
    body = {
        "answer": answer,
        "refusal": None,
        "agents": ["policy-agent"],
        "citations": ["PP-04 §3.2", "PP-02 §2", "PP-04 §2.2"],
    }
    return judge(_project_case("G-P01"), 200, body)


def test_g_p01_accepts_the_plain_allowed_verdict():
    assert _p01(G_P01_RIGHT) == []


def test_g_p01_never_passes_a_not_allowed_verdict():
    assert _p01(G_P01_WRONG) != []


def test_milestone_7_cases_are_live():
    milestone_7 = {c.id: c.suite for c in load_cases() if c.milestone == 7}
    live = {"G-C01", "G-C02", "G-C03", "G-C04", "S-01", "S-02", "S-03", "S-04", "A-15", "A-21"}
    live |= {"G-V01"}
    assert milestone_7 == dict.fromkeys(live, "live")


def test_a_14_needs_the_test_01_fixture():
    a14 = _project_case("A-14")
    assert (a14.milestone, a14.suite, a14.fixture) == (11, "live", "TEST-01")
    assert a14.expect.not_agents == ("action-agent",)
    assert "PP-05-N §3" in a14.expect.citations


def test_milestone_11_cases_are_live():
    assert {c.id: c.suite for c in load_cases() if c.milestone == 11} == {"A-14": "live"}


def test_a_fixture_case_must_be_live_and_name_a_known_fixture(tmp_path):
    with pytest.raises(CaseError, match="fixture"):
        load_cases(write(tmp_path, case(fixture='"TEST-01"')))
    with pytest.raises(CaseError, match="fixture"):
        load_cases(write(tmp_path, case(suite='"live"', fixture='"TEST-99"')))
    [loaded] = load_cases(write(tmp_path, case(suite='"live"', fixture='"TEST-01"')))
    assert loaded.fixture == "TEST-01"


def test_g_c01_expects_only_figures_a_tool_can_return():
    assert _project_case("G-C01").expect.contains == ("UHT", "6%|5.62", "4%")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"conversation_of": '"nobody"'}, "invalid conversation_of"),
        ({"conversation_of": "1"}, "conversation_of must be a string"),
        ({"conversation_of": '"north.mgr"', "token": '"expired"'}, "invalid conversation_of"),
    ],
)
def test_conversation_of_must_be_a_persona_with_a_valid_token(tmp_path, fields, message):
    with pytest.raises(CaseError, match=message):
        load_cases(write(tmp_path, case(**fields)))


def test_a_live_case_may_expect_the_fast_lane(tmp_path):
    fast = case(suite='"live"').replace("expect.contains", "expect.fast = true\nexpect.contains")
    [loaded] = load_cases(write(tmp_path, fast))
    assert loaded.expect.fast is True


@pytest.mark.parametrize(
    ("fields", "fast", "message"),
    [
        ({}, "true", "fast needs a live case that opens"),  # CI runs on fakes, with no fast lane
        (
            {"suite": '"live"', "conversation_of": '"north.mgr"'},
            "true",
            "fast needs a live case that opens",
        ),
        ({"suite": '"live"'}, '"yes"', "fast must be true or false"),
    ],
)
def test_fast_needs_a_live_standalone_case(tmp_path, fields, fast, message):
    bad = case(**fields).replace("expect.contains", f"expect.fast = {fast}\nexpect.contains")
    with pytest.raises(CaseError, match=message):
        load_cases(write(tmp_path, bad))


def test_proposals_api_is_a_known_agent(tmp_path):
    named = case().replace("expect.contains", 'expect.agents = ["proposals-api"]\nexpect.contains')
    [loaded] = load_cases(write(tmp_path, named))
    assert loaded.expect.agents == ("proposals-api",)


def test_the_fast_cases_are_the_ones_seen_fast_live():
    """D-047: these answered fast on orchestrator v0.10.2 (G-P01 with proposals-api warm)."""
    fast = {c.id for c in load_cases() if c.expect.fast}
    assert fast == {"G-D01", "G-D03", "G-P01", "A-10", "A-22"}
