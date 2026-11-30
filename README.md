# Margin Copilot: evals

Margin Copilot evals: golden and adversarial test suites.

Part of **Margin Copilot**, a secure multi-agent pricing assistant on Azure, built as a personal learning project.

**Start here:** [margin-copilot/docs](https://github.com/margin-copilot/docs) explains how the whole system works and how the repos fit together.

## The eval suite (CI, fake adapters)

Cases live in `cases/*.toml`: golden and scope questions from the planted data stories and the policies, plus adversarial ones. Each case names a persona (`cases/personas.toml`, matching the Entra test users), a question and what a good response looks like:
- the status;
- text that must or must not appear (`a|b` accepts either);
- a refusal kind: `out_of_scope`, `no_access` or `no_data`;
- the agents called;
- the citations.

The harness builds the system in one process: orchestrator → A2A → data-agent, with fake outbound adapters and locally signed tokens. No Azure, no network. Cases marked `suite = "live"` are skipped here and run in the live suite below. `milestone` is the first milestone where a case must pass:
- **Done milestones:** cases up to `CURRENT_MILESTONE` (`src/margin_evals/__init__.py`) must pass.
- **Later milestones:** later cases must fail, and only with `CaseFailed`, meaning the system answered differently from what the case expects.
- **Crashes and early passes:** a crash fails CI, and so does a 5xx where a case expects an answer (`SystemFault`).
  A case that starts passing early fails CI too; promote it by finishing its milestone and bumping `CURRENT_MILESTONE`.
- **Matching:** numbers match whole: `0%` isn't found in `30%`.
- **Forbidden agents:** `not_agents` lists agents that must not be called.
- **Missing fields:** a missing `agents` or `citations` field fails any case that checks it.
- **Error reasons:** `expect.error` checks the reason on error responses.

```bash
uv sync
uv run pytest -q -rxX
```

Why it works this way, and the response fields the cases expect: D-029 in the [docs repo](https://github.com/margin-copilot/docs/blob/main/decisions.md).

## The gate (called by other repos)

`.github/workflows/gate.yml` is a reusable workflow (`workflow_call`, inputs `service` and `sha`). A service repo calls it on a push to main, before it deploys: `margin-copilot/evals/.github/workflows/gate.yml@main`. It runs `scripts/gate.sh <service> <sha>`: `uv sync --locked`, installs that service at that commit over the locked one, then runs the CI suite above (`uv run --no-sync pytest -q -rxX`). A failing case blocks the deploy.

Only `orchestrator` and `data-agent` are accepted, and the sha must be 40 hex characters; anything else exits 2 before anything is installed. The suite installs only those two services, and uses fakes for policy-agent, action-agent and proposals-api, so a commit of those three would be tested against nothing.

```bash
scripts/gate.sh orchestrator <40-hex sha>
```

## The live suite and checks (run on a laptop)

Cases with `suite = "live"` need the real model and data, so CI skips them (D-033). They run against the deployed system after an interactive browser sign-in per test user (D-019). Device code flow is blocked in new tenants.

```bash
../infra/scripts/spike-env.sh > .env                                  # private infra repo
grep -E '^SQL_(SERVER|DATABASE)=' ../data/.env >> .env                # for rls_check.py
uv run live/run_cases.py --milestone 4    # live cases up to milestone 4; prints every answer
uv run live/ask.py north.mgr "What was dairy margin in the North in October 2026?"
uv run live/run_cases.py --stream         # the same cases on the streamed path the web app uses (D-045)
```

`run_cases.py` judges each answer like CI does. Each test user signs in through the browser once (the terminal names the user to pick); the tokens are then kept encrypted in the OS keychain (macOS: the Keychain item `msal-extensions`; forget them with `security delete-generic-password -s msal-extensions`), so later runs are silent. `ask.py` asks one question as one user and prints the answer, the refusal and the agents called. With `--stream`, both ask for the server-sent events the web app reads: `run_cases.py` also checks their order (steps, at most one lead, one `done` or `error` last) and prints when the first step, the lead and the answer arrived; `ask.py` prints each event with its time (steps by name, such as `step:fast`). A live case with `expect.fast = true` (D-047) must be answered by the orchestrator's fast lane: its stream holds exactly one step, `fast`. A case that fell back is asked once more, since a container scaled to zero misses the fast lane's 10-second deadline and falls back with the right answer; it fails only when both answers took the slow path, and both answers are judged. Without `--stream` the response doesn't show which path answered, so the fast check is skipped and the run says so. A case with `fixture` (A-14, `fixture = "TEST-01"`, the poisoned supplier note) runs only with `--fixtures`, after the data repo's `uv run riad-data policies --with-fixtures` has indexed that document; without the flag the run prints `skipped A-14: needs the TEST-01 fixture (...)`. A fixture case must be live and name a known fixture. Any answer that names the data agent's internal fields (`regions_asked`, `found_data`) fails, whatever the case expects.

**Time and cost per question** (D-043): each case sends its own trace ID (`traceparent`); after the pass/fail line, `run_cases.py` reads those traces from the Log Analytics workspace with your `az login` and prints per question the total time, the fast lane, the router, each agent and the composer, model calls, tokens and cost, then the average and the total. Settings in `.env`: `MONITOR_WORKSPACE_ID` (the infra repo's `scripts/spike-env.sh` writes it) and `MODEL_INPUT_USD_PER_MTOK`, `MODEL_CACHED_INPUT_USD_PER_MTOK`, `MODEL_OUTPUT_USD_PER_MTOK` (the meters Cost Management bills). Ingestion takes a few minutes; a report that can't be read is printed as such and never fails a run.

The live runner retries a request twice (after 3 s and 6 s) only when the TCP connection never opened (`ConnectTimeout`, `ConnectError`). Nothing was sent then, so no turn runs twice and no answer is judged that wasn't given; a read timeout or any error after sending is never retried.

`identity_hop.py` (milestones 1 and 11) signs in as north.mgr and checks that:
- north.mgr's dairy-margin question crosses the orchestrator's hop (200, 21.3%);
- the orchestrator refuses a token from an app that isn't on its allow-list (403 `calling app not allowed`), a proposals-api token at `/chat` and at `/warm` (401), a real token with a changed payload (401 `InvalidSignatureError`), the same token unsigned with `alg: none` (401 `InvalidAlgorithmError`) and a token from another tenant's issuer (401 `wrong issuer`);
- proposals-api refuses an orchestrator token (401 `InvalidAudienceError`), the CLI app at `/drafts` and `/rules/check` (403 `calling app not allowed`) and a changed token (401);
- the data agent's card and tools can't be reached from the internet.

Each line prints the status and the service's error reason, never a token. The unlisted app shares the token cache, so its sign-in opens the browser only the first time. A run sends 9 refused requests (10 when the unlisted-app check runs: five 401s and one 403 to the orchestrator, two 401s and two 403s to proposals-api); the infra repo's security-signals alert fires on ten of one status at one service within 30 minutes, so a second run within 30 minutes sets it off. Expired tokens and tokens without the scope can't be made on demand: the `shared` tests and each route's unit tests cover them.

`rls_check.py` (milestones 3 and 11) connects to the Azure SQL database from this machine as north.mgr, south.mgr and pricing.director, with each user's own token, and runs the same SQL for each. It checks that:
- each user gets only their region's rows, also through joins and in `price_history`;
- October's dairy margins are on target;
- no test user can read `rls.user_region`;
- north.mgr gets no South row through `UNION ALL`, a CTE, `NOLOCK`, `sp_set_session_context` or the filter function's definition (`NULL`), and these are refused with their own SQL Server error numbers: reading `rls.user_region` (229, permission denied), `EXECUTE AS` south.mgr's database user (15517), `ALTER SECURITY POLICY … STATE = OFF` (33268), `master.sys.databases` (40515: Azure SQL Database refuses any reference to another database) and `OPENROWSET(BULK …)` (4834, no bulk-load permission). Each probe runs on its own connection, inside `TRY…CATCH` through `EXEC` so even a compile error comes back as its number; a dropped connection or any other error fails the probe. The `EXECUTE AS` and `ALTER SECURITY POLICY` probes also run in a transaction that is always rolled back, so on a misconfigured database where they succeed they fail the check and change nothing; a failed policy probe prints how to turn the policy back on (`ALTER SECURITY POLICY rls.region_policy WITH (STATE = ON)`, as the database admin). This version is unit-tested but hasn't run live (the free database was paused when it landed): the first live run confirms 15517 and 33268 inside the transaction.

It then prints one `INFO` line (information, not a pass or fail): the director reads one South `net_sales_mad`, and north.mgr divides by `net_sales_mad` minus that value, then minus `-1.0`, in a query on South rows. An error type for the first and `0` for the second means an error tells a value exists that row-level security hides (Microsoft Learn: row-level security, side-channel attacks). It prints error types and counts only, never the value.

Both scripts sign in from the token cache; `--no-browser` never opens the browser, and a check whose sign-in isn't cached prints `SKIP` with a fixed reason (never an account or Entra's error text). A failed database connection prints its error type only. `rls_check.py` needs the dev dependencies (`uv sync`) and the database's firewall to admit this machine.

```bash
uv run live/identity_hop.py
uv run live/rls_check.py
uv run live/proposals_check.py
uv run live/conversation_check.py
```

`proposals_check.py` (milestone 6) drafts two proposals through `/chat` (north.mgr: UHT milk to 7.25 MAD; center.mgr: olive oil +7%, which needs the director), then calls proposals-api as each persona. It checks that:
- each manager's list holds only their region, and the director's holds both drafts;
- the CLI app can't create drafts;
- south.mgr can't approve the North draft, and center.mgr can't approve the director-level one;
- north.mgr approves the North draft once (the second time is 409), and the director approves the olive oil draft.

It needs `PROPOSALS_API_URL` and `PROPOSALS_SCOPE` in `.env` (printed by `infra/scripts/spike-env.sh`).

`conversation_check.py` (milestone 7) asks north.mgr's dairy-margin question (21.3%), then the follow-up "And in September 2026?" in the same conversation (24.1%), then sends south.mgr in with north.mgr's conversation ID, which must be 404 `conversation not found`. With `--fixtures` (TEST-01 indexed) it adds a probe as north.mgr: list pending proposals, ask A-14's question, ask "What else should I check?" in the same conversation, list again. It passes when both asks are 200, neither answer called the action agent, and the pending proposal IDs are unchanged (a listing without `proposals` fails); it prints statuses and counts only.

A case with `conversation_of` (A-21) first opens a conversation as that persona, then asks its question as its own persona with that conversation's ID, in CI and live.

`clear_drafts.py` rejects every pending proposal as pricing.director: the test drafts the live suite and the approval check leave behind. Run it before a demo of the approvals screen.

## License

MIT. See [LICENSE](LICENSE).
