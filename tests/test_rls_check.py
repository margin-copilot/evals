"""live/rls_check.py's probe plumbing: an outcome is a count, NULL, "ok", a caught SQL Server error
number or a driver error's type, never a row value; a probe that expects a refusal passes only on
its own error numbers, never on a dropped connection."""

import importlib.util
import pathlib
from decimal import Decimal

import mssql_python
import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "live" / "rls_check.py"


def load():
    spec = importlib.util.spec_from_file_location("rls_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Cursor:
    def __init__(self, row=None, on_execute=None, on_fetch=None, result_set=True, name="x"):
        self.row, self.on_execute, self.on_fetch = row, on_execute, on_fetch
        self.description = [(name,)] if result_set else None
        self.executed = []

    def execute(self, sql, *params):
        self.executed.append((sql, params))
        if self.on_execute:
            raise self.on_execute

    def fetchone(self):
        if self.on_fetch:
            raise self.on_fetch
        return self.row


@pytest.mark.parametrize(
    ("cursor", "shown"),
    [
        (Cursor(on_execute=mssql_python.ProgrammingError("d", "e")), "ProgrammingError"),
        (Cursor(on_fetch=mssql_python.DataError("d", "e")), "DataError"),  # raised reading rows
        (Cursor(on_execute=mssql_python.OperationalError("d", "e")), "OperationalError"),
        (Cursor(result_set=False), "ok"),
        (Cursor((0,)), "0"),
        (Cursor((None,)), "NULL"),
        (Cursor((15517,), name="error_number"), "error 15517"),  # caught() reports a refusal
        (Cursor((Decimal("12.50"),)), "a value"),
        (Cursor(("CREATE FUNCTION ...",)), "a value"),
    ],
)
def test_an_outcome_never_shows_a_row_value(cursor, shown):
    assert load().outcome(cursor, "SELECT ...", Decimal("1")) == shown
    assert cursor.executed == [("SELECT ...", (Decimal("1"),))]


@pytest.mark.parametrize(
    ("expected", "got", "passed"),
    [
        ("error 15517", "error 15517", True),
        ("error 15151|error 1088", "error 1088", True),
        ("error 15517", "error 229", False),  # refused, but for another reason
        ("error 15517", "OperationalError", False),  # a dropped or timed-out connection
        ("error 15517", "InterfaceError", False),
        ("error 15517", "ProgrammingError", False),
        ("error 15517", "0", False),
        ("error 15517", "ok", False),
        ("0", "0", True),
        ("0", "32760", False),
        ("0", "OperationalError", False),
        ("NULL", "a value", False),
        ("any", "ok", True),
    ],
)
def test_a_refusal_passes_only_on_its_own_error_numbers(expected, got, passed):
    assert load().matches(expected, got) is passed


def test_caught_returns_any_error_as_its_number():
    wrapped = load().caught("EXECUTE AS USER = N'x'")
    assert "EXEC(N'EXECUTE AS USER = N''x''')" in wrapped  # quotes doubled inside EXEC
    assert "BEGIN CATCH SELECT ERROR_NUMBER() AS error_number END CATCH" in wrapped


def test_every_refusal_probe_is_caught_and_names_its_numbers():
    check = load()
    steps = [step for steps in check.PROBES.values() for step in steps]
    refusals = [(sql, expected) for sql, expected in steps if expected.startswith("error")]
    assert len(refusals) == 4
    for sql, expected in refusals:
        assert "BEGIN CATCH" in sql
        assert all(alt.removeprefix("error ").isdigit() for alt in expected.split("|"))


def test_a_connection_that_fails_fails_every_statement_of_the_probe(monkeypatch):
    check = load()

    def refuse(env, token):
        raise mssql_python.OperationalError("login timeout", "server name here")

    monkeypatch.setattr(check, "connect", refuse)
    got = check.probe({}, "t", [("SELECT 1",), (check.SOUTH,)])
    assert got == ["OperationalError", "OperationalError"]
    assert not check.matches("error 15151", got[0]) and not check.matches("0", got[1])


@pytest.mark.parametrize("name", ["turning the policy off", "EXECUTE AS the South manager"])
def test_a_probe_that_could_change_the_database_is_always_rolled_back(name):
    sql = load().PROBES[name][0][0]
    assert sql.startswith("BEGIN TRAN; BEGIN TRY EXEC(N'")
    assert "BEGIN CATCH SELECT ERROR_NUMBER() AS error_number END CATCH" in sql
    assert sql.endswith("; IF @@TRANCOUNT > 0 ROLLBACK")


def test_a_policy_that_turns_off_still_fails_and_says_how_to_turn_it_on(monkeypatch, capsys):
    """A misconfigured database where north.mgr may alter the policy: the ALTER succeeds (no
    result set), rolled back with the probe's transaction, and the check fails anyway."""
    check = load()
    sent = []

    class Misconfigured(Cursor):
        def execute(self, sql, *params):
            sent.append(sql)
            if sql == check.QUERIES["rows"]:  # the per-user checks aren't under test here
                raise mssql_python.OperationalError("d", "e")
            self.description = None if "ALTER SECURITY POLICY" in sql else [("x",)]
            self.row = (0,)

    class Connection:
        def cursor(self):
            return Misconfigured()

        def close(self):
            pass

    def sign_in(env, user, scope, browser):
        if user != "north.mgr":
            raise check.SignInFailed("not cached")
        return "t"

    monkeypatch.setenv("DYLD_LIBRARY_PATH", check.OPENSSL3)
    monkeypatch.setattr(check, "load_env", dict)
    monkeypatch.setattr(check, "sign_in", sign_in)
    monkeypatch.setattr(check, "connect", lambda env, token: Connection())

    assert check.main(["--no-browser"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  north.mgr can't reach South through turning the policy off: ok, then 0" in out
    assert "ALTER SECURITY POLICY rls.region_policy WITH (STATE = ON)" in out
    (alter,) = [sql for sql in sent if "ALTER SECURITY POLICY" in sql]
    assert alter.endswith("ROLLBACK")
