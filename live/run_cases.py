"""The live suite (D-033): live cases up to CURRENT_MILESTONE, against the deployed system.

    uv run live/run_cases.py                 # cases up to CURRENT_MILESTONE
    uv run live/run_cases.py --milestone 4   # before bumping CURRENT_MILESTONE
    uv run live/run_cases.py G-D01 A-10      # just these cases
    uv run live/run_cases.py --stream        # on the streamed path the web app uses (D-045)
    uv run live/run_cases.py --fixtures      # also cases whose test document is indexed (A-14)

The browser opens once per test user; sign in as the user it names. Prints every answer so the
case wording can be reviewed against it (D-029), then each question's time and cost, read from its
trace (MONITOR_WORKSPACE_ID; prices per million tokens in MODEL_INPUT/OUTPUT_USD_PER_MTOK).
"""

import sys
from itertools import groupby

from margin_evals import CURRENT_MILESTONE
from margin_evals.cases import OPENER, Case, load_cases
from margin_evals.judge import fell_back, judge, stream_problems
from margin_evals.live import chat, chat_stream, load_env, sign_in, stream_times
from margin_evals.telemetry import new_trace_id, report


def main(args: list[str]) -> int:
    sys.stdout.reconfigure(line_buffering=True)  # show progress through `| tee` too
    milestone = CURRENT_MILESTONE
    stream, fixtures = "--stream" in args, "--fixtures" in args
    args = [arg for arg in args if arg not in ("--stream", "--fixtures")]
    if args[:1] == ["--milestone"]:
        milestone, args = int(args[1]), args[2:]
    every = load_cases()
    cases = selected(every, milestone, args, fixtures)
    for case in selected(every, milestone, args, True):
        if case not in cases:
            print(
                f"skipped {case.id}: needs the {case.fixture} fixture"
                " (riad-data policies --with-fixtures, then --fixtures)"
            )
    if not cases:
        print("no live cases selected")
        return 1
    env = load_env()
    failed, traces = [], {}
    for persona, group in groupby(
        sorted(cases, key=lambda c: (c.persona, c.id)), lambda c: c.persona
    ):
        print(f"\nSign in as {persona} in the browser.")
        sign_in(env, persona)  # the browser opens here, once per user, if it must
        for case in group:
            token = sign_in(env, persona)  # silent; renewed near expiry (a group outlasts one)
            conversation_id = None
            if case.conversation_of is not None:  # open a conversation as someone else first
                _, opened = chat(env, sign_in(env, case.conversation_of), OPENER)
                conversation_id = (opened or {}).get("conversation_id")
            problems, lines = run_case(env, case, token, conversation_id, traces, stream)
            failed += [case.id] if problems else []
            print(f"{'FAIL' if problems else 'PASS'}  {case.id}  {'; '.join(problems)}")
            print("\n".join(lines))
    print(
        f"\n{len(cases) - len(failed)}/{len(cases)} passed"
        + (f"; failed: {' '.join(failed)}" if failed else "")
    )
    if not stream and any(case.expect.fast for case in cases):
        print("fast-lane cases (expect.fast) are checked for the fast lane only with --stream")
    print_report(env, traces)
    return 1 if failed else 0


def selected(cases: list[Case], milestone: int, ids: list[str], fixtures: bool) -> list[Case]:
    """Live cases up to `milestone`, only `ids` if any; a fixture case only with `fixtures`."""
    return [
        case
        for case in cases
        if case.suite == "live"
        and case.milestone <= milestone
        and (not ids or case.id in ids)
        and (fixtures or case.fixture is None)
    ]


def run_case(env, case, token, conversation_id, traces, stream) -> tuple[list[str], list[str]]:
    """Asks and judges one case: its problems, and lines that show each answer. A fast case
    (D-047) whose turn fell back is asked once more: a container scaled to zero misses the fast
    lane's 10 s deadline and falls back with the right answer, and that first call wakes it; a
    regression falls back both times. Every answer is judged. Only streamed steps show the lane."""
    problems, lines = [], []
    for attempt in ("", "#2"):
        trace_id = traces[case.id + attempt] = new_trace_id()
        if stream:
            status, body, events = chat_stream(env, token, case.question, conversation_id, trace_id)
            names = [e for e, _ in events]
            found = judge(case, status, body)
            if events or status == 200:  # a refused token or body is JSON, never a stream
                found += stream_problems(names)
            slow = case.expect.fast and status == 200 and fell_back(names)
        else:
            status, body = chat(env, token, case.question, conversation_id, trace_id)
            found, slow = judge(case, status, body), False
        problems += [f"again: {p}" for p in found] if attempt else found
        lines.append(f"      {status} {body}")
        if stream:
            lines.append(f"      stream: {stream_times(events)}")
        if not slow:
            return problems, lines
        if not attempt:
            lines.append("      fell back to the slow path (a cold container?); asked once more:")
    return [*problems, "took the slow path twice (D-047's fast lane fell back)"], lines


def print_report(env: dict[str, str], traces: dict[str, str]) -> None:
    if not env.get("MONITOR_WORKSPACE_ID"):
        print("\nno time and cost report: set MONITOR_WORKSPACE_ID (infra scripts/spike-env.sh)")
        return
    print("\nWaiting for the traces (ingestion takes a few minutes)...")
    print("\n" + "\n".join(report(env, traces)))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
