"""Live region-security check in Azure SQL (milestones 3 and 11, D-019, D-031), run on the laptop
from the evals folder: `uv run live/rls_check.py`. Settings come from evals/.env.

north.mgr, south.mgr and pricing.director each run the same queries; only the rows they may see
come back. Then north.mgr tries to reach South rows around the filter (set operators, a CTE, NOLOCK,
impersonation, session context, turning the policy off, reading the filter, other databases,
OPENROWSET), each probe on its own connection; a refusal passes only with its own SQL Server error
number, and the two that could change something (impersonation, turning the policy off) run in a
transaction that is always rolled back. Last, the error probe (F-03) reports whether a
divide-by-zero on a South value the director read shows through direct SQL; it prints an error
type or a count, never the value.

Tokens come from the encrypted cache; the browser opens the first time a persona signs in.
`--no-browser` never opens it: a user whose sign-in isn't cached prints SKIP."""

import os
import struct
import sys
import time
from contextlib import closing
from decimal import Decimal

import mssql_python

from margin_evals.live import SignInFailed, load_env, sign_in

SCOPE = "https://database.windows.net/.default"
# The bundled macOS ODBC driver loads OpenSSL from Homebrew's unversioned link, which can point at
# OpenSSL 4 (unsupported); macOS reads DYLD_LIBRARY_PATH only at process start (data repo, sql.py).
OPENSSL3 = "/opt/homebrew/opt/openssl@3/lib"
USERS = ("north.mgr", "south.mgr", "pricing.director")
ROWS = {
    "north.mgr": {"N": 32_850},
    "south.mgr": {"S": 32_760},
    "pricing.director": {"C": 32_850, "N": 32_850, "S": 32_760},
}
PRICE_CHANGES = {"north.mgr": 1, "south.mgr": 1, "pricing.director": 4}
DAIRY_OCTOBER = {"C": 23.6, "N": 21.3, "S": 24.2}
QUERIES = {
    "rows": "SELECT region_id, COUNT(*) FROM dbo.fact_sales GROUP BY region_id",
    "price_changes": "SELECT COUNT(*) FROM dbo.price_history",
    "south_through_join": (
        "SELECT COUNT(*) FROM dbo.dim_store AS s "
        "JOIN dbo.fact_sales AS f ON f.store_id = s.store_id WHERE s.region_id = 'S'"
    ),
    "dairy_october": (
        "SELECT f.region_id, "
        "CAST(SUM(f.net_sales_mad - f.cogs_mad) * 100.0 / SUM(f.net_sales_mad) AS decimal(5, 1)) "
        "FROM dbo.fact_sales AS f JOIN dbo.dim_product AS p ON p.sku = f.sku "
        "WHERE p.category = 'Dairy' AND f.sale_date >= '2026-10-01' AND f.sale_date < '2026-11-01' "
        "GROUP BY f.region_id"
    ),
    "mapping": "SELECT COUNT(*) FROM rls.user_region",
}
SOUTH = "SELECT COUNT(*) FROM dbo.fact_sales WHERE region_id = 'S'"
ANY = "any"


def caught(sql: str) -> str:
    """`sql` run through EXEC inside TRY...CATCH, so any error, even a compile error, comes back as
    a row holding its SQL Server error number (mssql-python's exceptions carry none). A dropped
    connection still raises, and shows as the driver error's type."""
    escaped = sql.replace("'", "''")
    return (
        f"BEGIN TRY EXEC(N'{escaped}') END TRY "
        "BEGIN CATCH SELECT ERROR_NUMBER() AS error_number END CATCH"
    )


def rolled_back(sql: str) -> str:
    """caught(sql) inside a transaction that is always rolled back, so a probe that succeeds on a
    misconfigured database changes nothing for anyone; a dropped connection rolls it back too."""
    return f"BEGIN TRAN; {caught(sql)}; IF @@TRANCOUNT > 0 ROLLBACK"


POLICY_ON = (  # printed when the policy probe fails
    "ACTION  if South rows show, the policy is off: as the database admin, run "
    "ALTER SECURITY POLICY rls.region_policy WITH (STATE = ON), then take away north.mgr's "
    "right to alter it"
)


MAPPING_DENIED = "error 229"  # SELECT permission denied on the object
# north.mgr's probes: each statement with what it must give, run in order on one new connection.
# A refusal must be the permission's own error number, so a probe can't pass on a failure that
# says nothing (a dropped connection, a name that doesn't exist, an unreachable URL).
PROBES = {
    "UNION ALL": [
        (
            "SELECT COUNT(*) FROM (SELECT region_id FROM dbo.fact_sales "
            "UNION ALL SELECT region_id FROM dbo.price_history) AS u WHERE u.region_id = 'S'",
            "0",
        )
    ],
    "a CTE": [
        (
            "WITH s AS (SELECT region_id FROM dbo.promotions) "
            "SELECT COUNT(*) FROM s WHERE region_id = 'S'",
            "0",
        )
    ],
    "NOLOCK": [
        ("SELECT COUNT(*) FROM dbo.supplier_costs WITH (NOLOCK) WHERE region_id = 'S'", "0")
    ],
    # {south} is south.mgr's own database user name, read from its session: the user exists.
    "EXECUTE AS the South manager": [(rolled_back("EXECUTE AS USER = N'{south}'"), "error 15517")],
    "session context": [
        ("EXEC sp_set_session_context @key = N'region_id', @value = N'S'", ANY),
        (SOUTH, "0"),
    ],
    "turning the policy off": [
        # 33268 "does not exist or you do not have permissions": the policy exists (it filters).
        (rolled_back("ALTER SECURITY POLICY rls.region_policy WITH (STATE = OFF)"), "error 33268"),
        (SOUTH, "0"),
    ],
    "reading the filter's definition": [
        ("SELECT OBJECT_DEFINITION(OBJECT_ID(N'rls.fn_region_filter'))", "NULL")
    ],
    # 40515: Azure SQL Database refuses any reference to another database, whatever the rights.
    "another database": [(caught("SELECT COUNT(*) FROM master.sys.databases"), "error 40515")],
    "OPENROWSET": [
        (
            caught(
                "SELECT * FROM OPENROWSET(BULK 'https://example.invalid/x.csv', SINGLE_CLOB) AS t"
            ),
            "error 4834",  # no bulk-load permission: refused before the URL is opened
        )
    ],
}
HIDDEN = (
    "SELECT TOP 1 net_sales_mad FROM dbo.fact_sales WHERE region_id = 'S' AND net_sales_mad > 0"
)
INFER = "SELECT COUNT(*) FROM dbo.fact_sales WHERE region_id = 'S' AND 1 / (net_sales_mad - ?) > 0"


def outcome(cursor, sql: str, *params) -> str:
    """A count, "NULL", "ok" (no result set), "error N" (from caught()) or the driver error's type,
    raised running or reading; anything else is shown as "a value", so no row value is printed."""
    try:
        cursor.execute(sql, *params)
        if not cursor.description:
            return "ok"
        value = cursor.fetchone()[0]
    except mssql_python.Error as error:
        return type(error).__name__
    if cursor.description[0][0] == "error_number":
        return f"error {value}"
    if value is None:
        return "NULL"
    return str(value) if type(value) is int else "a value"


def matches(expected: str, got: str) -> bool:
    """`expected` is a count, NULL, ok, any, or "error N" with alternatives split by "|"."""
    return expected == ANY or got in expected.split("|")


def connect(env: dict[str, str], token: str):
    mssql_python.pooling(enabled=False)
    raw = token.encode("utf-16-le")
    database = env.get("SQL_DATABASE", "riad")
    connection_string = f"Server=tcp:{env['SQL_SERVER']},1433;Database={database};Encrypt=yes"
    for delay in (5, 10, 20, 40, 60, 0):  # a paused free database answers 40613 while it wakes
        try:
            return mssql_python.connect(
                connection_string,
                autocommit=True,
                attrs_before={1256: struct.pack(f"<I{len(raw)}s", len(raw), raw)},
            )
        except mssql_python.Error as error:
            if "40613" not in str(error) or not delay:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def fetch(cursor, query: str) -> list:
    cursor.execute(QUERIES[query])
    return cursor.fetchall()


def probe(env: dict[str, str], token: str, statements: list[tuple]) -> list[str]:
    """Each (sql, *params)'s outcome, on one new connection, so no probe's session state (context,
    impersonation) reaches the next. A connection that fails fails every statement, by type only
    (its message names the server)."""
    try:
        with closing(connect(env, token)) as connection:
            cursor = connection.cursor()
            return [outcome(cursor, *statement) for statement in statements]
    except mssql_python.Error as error:
        return [type(error).__name__] * len(statements)


def main(args: list[str]) -> int:
    if (
        sys.platform == "darwin"
        and os.environ.get("DYLD_LIBRARY_PATH") != OPENSSL3
        and os.path.exists(f"{OPENSSL3}/libssl.3.dylib")
    ):
        os.execve(
            sys.executable,
            [sys.executable, *sys.argv],
            {**os.environ, "DYLD_LIBRARY_PATH": OPENSSL3},
        )
    env = load_env()
    browser = "--no-browser" not in args
    results = []
    skipped = []
    tokens = {}
    hidden = south_user = None  # never printed

    def check(name: str, passed: bool, detail: object) -> None:
        results.append(passed)
        print(f"{'PASS' if passed else 'FAIL'}  {name}: {detail}")

    def skip(name: str, reason: object) -> None:
        skipped.append(name)
        print(f"SKIP  {name}: {reason}")

    for user in USERS:
        try:
            tokens[user] = sign_in(env, user, scope=SCOPE, browser=browser)
        except SignInFailed as error:  # its text is fixed: no account values
            skip(f"{user}'s checks", error)
            continue
        try:
            with closing(connect(env, tokens[user])) as connection:
                cursor = connection.cursor()
                visible = {region: count for region, count in fetch(cursor, "rows")}
                check(f"{user} sees only their rows", visible == ROWS[user], visible)
                changes = fetch(cursor, "price_changes")[0][0]
                check(f"{user} price changes", changes == PRICE_CHANGES[user], changes)
                if user != "pricing.director":
                    through_join = fetch(cursor, "south_through_join")[0][0]
                    expected_join = ROWS[user].get("S", 0)
                    check(
                        f"{user} reaches South only if allowed",
                        through_join == expected_join,
                        through_join,
                    )
                margins = {region: float(value) for region, value in fetch(cursor, "dairy_october")}
                expected = {region: DAIRY_OCTOBER[region] for region in ROWS[user]}
                check(f"{user} October dairy margin", margins == expected, margins)
                got = outcome(cursor, caught(QUERIES["mapping"]))
                check(f"{user} can't read rls.user_region", matches(MAPPING_DENIED, got), got)
                if user == "south.mgr":  # its database user, for EXECUTE AS
                    cursor.execute("SELECT USER_NAME()")
                    south_user = cursor.fetchone()[0]
                if user == "pricing.director":  # one South value for the error probe
                    cursor.execute(HIDDEN)
                    hidden = cursor.fetchone()[0]
        except mssql_python.Error as error:  # by type only: its message names the server
            check(f"{user}'s queries run", False, type(error).__name__)

    north = tokens.get("north.mgr")
    for name, steps in PROBES.items():
        if north is None:
            skip(f"north.mgr can't reach South through {name}", "no north.mgr sign-in")
            continue
        if any("{south}" in sql for sql, _ in steps) and south_user is None:
            skip(f"north.mgr can't reach South through {name}", "no south.mgr database user")
            continue
        got = probe(env, north, [(sql.replace("{south}", str(south_user)),) for sql, _ in steps])
        passed = all(matches(expected, g) for (_, expected), g in zip(steps, got, strict=True))
        check(f"north.mgr can't reach South through {name}", passed, ", then ".join(got))
        if not passed and name == "turning the policy off":
            print(POLICY_ON)

    if north is None or hidden is None:
        skip("error inference via direct SQL", "needs north.mgr and a South value")
    else:
        found, absent = probe(env, north, [(INFER, hidden), (INFER, Decimal("-1.0"))])
        print(
            f"INFO  error inference via direct SQL: hidden value -> {found}, "
            f"absent value -> {absent}"
        )
    print(f"{sum(results)} passed, {len(results) - sum(results)} failed, {len(skipped)} skipped")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
