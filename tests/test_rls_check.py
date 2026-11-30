"""live/rls_check.py's probe plumbing: an outcome is a count, NULL, "ok" or an error's type, never a
row value, and a probe that expects an error passes only on an error."""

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
    def __init__(self, row=None, on_execute=None, on_fetch=None, result_set=True):
        self.row, self.on_execute, self.on_fetch = row, on_execute, on_fetch
        self.description = [("x",)] if result_set else None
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
        (Cursor(result_set=False), "ok"),
        (Cursor((0,)), "0"),
        (Cursor((None,)), "NULL"),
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
        ("error", "ProgrammingError", True),
        ("error", "0", False),
        ("error", "ok", False),
        ("error", "a value", False),
        ("0", "0", True),
        ("0", "32760", False),
        ("0", "ProgrammingError", False),
        ("NULL", "a value", False),
        ("any", "ok", True),
        ("any", "ProgrammingError", True),
    ],
)
def test_a_probe_that_expects_an_error_passes_only_on_one(expected, got, passed):
    assert load().matches(expected, got) is passed
