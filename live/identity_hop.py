"""Live identity check (milestones 1 and 11, D-019): a signed-in user's question crosses the
orchestrator's hop, and every external route refuses a token it shouldn't trust. Run from the evals
folder: `uv run live/identity_hop.py`. Settings come from evals/.env. Tokens come from the encrypted
cache; the browser opens the first time a persona signs in through an app (north.mgr through the CLI
app, then through the unlisted one). `--no-browser` never opens it: a check whose sign-in isn't
cached prints SKIP.

Each check prints its status and the service's error reason, never a token. A run sends ten refused
requests: five 401s and one 403 to the orchestrator, two 401s and two 403s to proposals-api. The
security-signals alert fires on ten of one status at one service within 30 minutes, so a second run
within 30 minutes fires it."""

import base64
import json
import sys
import uuid

import httpx
from margin_copilot_shared.testing.issuer import LocalIssuer

from margin_evals.cases import OPENER
from margin_evals.live import TIMEOUT, SignInFailed, chat, load_env, sign_in

DRAFT = {"product": "UHT milk 1 L", "region": "N", "new_price": "7.25"}
RULES = {"product": "UHT milk 1 L", "region": "N", "change_pct": "3"}


def _encode(part: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()


def _decode(segment: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def forged(token: str, **changes: object) -> str:
    """The payload with `changes` applied; the header and signature unchanged."""
    header, payload, signature = token.split(".")
    return f"{header}.{_encode({**_decode(payload), **changes})}.{signature}"


def unsigned(token: str) -> str:
    """The same header with `alg` set to "none", the same payload, an empty signature."""
    header, payload, _ = token.split(".")
    return f"{_encode({**_decode(header), 'alg': 'none'})}.{payload}."


def call(
    method: str, url: str, token: str | None = None, body: dict | None = None, timeout=TIMEOUT
):
    """(status, JSON body or None); a request that got no response gives the error's type name."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.request(method, url, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as error:
        return type(error).__name__, None
    try:
        reply = response.json()
    except ValueError:
        reply = None
    return response.status_code, reply if isinstance(reply, dict) else None


def refused(status: int, reason: str | None = None):
    return lambda got, body: got == status and reason in (None, (body or {}).get("error"))


def main(args: list[str]) -> int:
    env = load_env()
    browser = "--no-browser" not in args
    orchestrator = env["ORCHESTRATOR_URL"].rstrip("/")
    proposals = env["PROPOSALS_API_URL"].rstrip("/")
    data_agent = f"https://{env['DATA_AGENT_FQDN']}"
    question = {"question": OPENER}
    counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}

    def token(scope: str | None = None, client_id: str | None = None) -> str | SignInFailed:
        try:
            return sign_in(env, "north.mgr", scope=scope, client_id=client_id, browser=browser)
        except SignInFailed as error:
            return error

    cli = token()
    cli_proposals = token(scope=env["PROPOSALS_SCOPE"])
    unlisted = token(client_id=env["UNLISTED_CLIENT_ID"])
    other = str(uuid.uuid4())
    foreign = LocalIssuer(other).issue(
        audience=env["ORCHESTRATOR_CLIENT_ID"],
        azp=env["CLI_CLIENT_ID"],
        iss=f"https://login.microsoftonline.com/{other}/v2.0",
        tid=other,
    )

    def crossed(status, body) -> bool:
        return status == 200 and "21.3" in (body or {}).get("answer", "")

    checks = [  # (name, the token it needs, the request, what passes)
        (
            "a signed-in user crosses the hop",
            cli,
            lambda t: chat(env, t, OPENER),
            crossed,
        ),
        (
            "an unlisted app is refused",
            unlisted,
            lambda t: call("POST", f"{orchestrator}/chat", t, question),
            refused(403, "calling app not allowed"),
        ),
        (
            "another service's token is refused",
            cli_proposals,
            lambda t: call("POST", f"{orchestrator}/chat", t, question),
            refused(401, "invalid token (InvalidAudienceError)"),
        ),
        (
            "another service's token is refused at the warm-up too",
            cli_proposals,
            lambda t: call("POST", f"{orchestrator}/warm", t),
            refused(401),
        ),
        (
            "a changed payload is refused",
            cli,
            lambda t: call(
                "POST", f"{orchestrator}/chat", forged(t, oid=str(uuid.uuid4())), question
            ),
            refused(401, "invalid token (InvalidSignatureError)"),
        ),
        (
            "an unsigned token is refused",
            cli,
            lambda t: call("POST", f"{orchestrator}/chat", unsigned(t), question),
            refused(401, "invalid token (InvalidAlgorithmError)"),
        ),
        (
            "another tenant's issuer is refused",
            foreign,
            lambda t: call("POST", f"{orchestrator}/chat", t, question),
            refused(401, "wrong issuer"),
        ),
        (
            "proposals-api refuses the orchestrator's audience",
            cli,
            lambda t: call("GET", f"{proposals}/proposals", t),
            refused(401, "invalid token (InvalidAudienceError)"),
        ),
        (
            "only the action agent drafts",
            cli_proposals,
            lambda t: call("POST", f"{proposals}/drafts", t, DRAFT),
            refused(403, "calling app not allowed"),
        ),
        (
            "only the orchestrator checks rules",
            cli_proposals,
            lambda t: call("POST", f"{proposals}/rules/check", t, RULES),
            refused(403, "calling app not allowed"),
        ),
        (
            "a changed proposals-api token is refused",
            cli_proposals,
            lambda t: call("GET", f"{proposals}/proposals", forged(t, oid=str(uuid.uuid4()))),
            refused(401, "invalid token (InvalidSignatureError)"),
        ),
        (
            "the data agent's card is internal",
            "",
            lambda t: call("GET", f"{data_agent}/.well-known/agent-card.json", timeout=30),
            lambda status, body: status != 200,
        ),
        (
            "the data agent's tools are internal",
            "",
            lambda t: call("POST", f"{data_agent}/tools/margin", body={}, timeout=30),
            lambda status, body: status != 200,
        ),
    ]
    for name, needs, request, passes in checks:
        if isinstance(needs, SignInFailed):
            counts["SKIP"] += 1
            print(f"SKIP  {name}: {needs}")
            continue
        status, body = request(needs)
        verdict = "PASS" if passes(status, body) else "FAIL"
        counts[verdict] += 1
        print(f"{verdict}  {name}: {status} {(body or {}).get('error', '')}".rstrip())

    print(f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped")
    return 0 if counts["PASS"] and not counts["FAIL"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
