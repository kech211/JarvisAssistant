"""The status notes (table wa_status): several notes given together are
saved together or not at all. The spending counter depends on it: the
overall total and the totals per business must never disagree after a crash."""

import sqlite3

import pytest

from jarvis.whatsapp.state import State


def test_notes_are_kept_as_they_were_given(tmp_path):
    state = State(tmp_path / "j.db")
    state.set_status(spent_usd=1.5, business_spend={"alpha": {"spent": 1.5, "limit": None}}, last_event=None)
    state.set_status(spent_usd=2.0)
    assert State(tmp_path / "j.db").status() == {"spent_usd": 2.0, "last_event": None,
                                                 "business_spend": {"alpha": {"spent": 1.5, "limit": None}}}
    state.set_status()  # nothing to write is not an error
    assert state.status()["spent_usd"] == 2.0


def test_all_the_notes_of_one_call_are_written_in_one_transaction(tmp_path):
    state = State(tmp_path / "j.db")
    state.status()  # opens the file
    seen = []
    state._conn.set_trace_callback(seen.append)
    state.set_status(spent_usd=3.0, business_spend={"alpha": {"spent": 3.0, "limit": 5.0}})
    state._conn.set_trace_callback(None)
    words = [statement.split()[0] for statement in seen]
    assert words == ["BEGIN", "INSERT", "INSERT", "COMMIT"] and seen[0] == "BEGIN IMMEDIATE"


def test_another_program_never_sees_half_of_the_notes(tmp_path):
    """Read from a second connection between the two writes: the old values, both of them."""
    path = tmp_path / "j.db"
    state, other = State(path), sqlite3.connect(path)
    state.set_status(spent_usd=1.0, business_spend={"alpha": {"spent": 1.0, "limit": None}})
    between = []

    def look(statement):
        if statement.startswith("INSERT"):
            between.append(dict(other.execute("SELECT key, value FROM wa_status").fetchall()))

    state._conn.set_trace_callback(look)
    state.set_status(spent_usd=2.0, business_spend={"alpha": {"spent": 2.0, "limit": None}})
    state._conn.set_trace_callback(None)
    assert len(between) == 2
    assert all(seen == {"spent_usd": "1.0", "business_spend": '{"alpha": {"spent": 1.0, "limit": null}}'} for seen in between)
    assert State(path).status()["spent_usd"] == 2.0 and State(path).status()["business_spend"]["alpha"]["spent"] == 2.0
    other.close()


def test_a_note_that_cannot_be_written_takes_the_others_of_the_same_call_with_it(tmp_path):
    state = State(tmp_path / "j.db")
    state.set_status(spent_usd=1.0, business_spend={"alpha": {"spent": 1.0, "limit": None}})
    with pytest.raises(TypeError):
        state.set_status(spent_usd=9.0, business_spend={"alpha": object()})  # cannot be stored as text
    assert state.status()["spent_usd"] == 1.0

    # And a fault of the database in the middle undoes the first write.
    class Failing:
        """The real connection, failing on the second note."""

        def __init__(self, conn):
            self._conn, self.inserts = conn, 0

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO wa_status"):
                self.inserts += 1
                if self.inserts == 2:
                    raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *args)

    state._opened = Failing(state._conn)
    with pytest.raises(sqlite3.OperationalError):
        state.set_status(spent_usd=9.0, business_spend={"alpha": {"spent": 9.0, "limit": None}})
    state._opened = state._opened._conn
    assert state.status() == {"spent_usd": 1.0, "business_spend": {"alpha": {"spent": 1.0, "limit": None}}}
    state.set_status(spent_usd=2.0)  # no transaction was left open
    assert state.status()["spent_usd"] == 2.0


def test_the_spending_counter_writes_the_total_and_the_business_total_together(tmp_path):
    from jarvis.settings import Settings
    from jarvis.whatsapp.budget import Budget

    state = State(tmp_path / "j.db")
    budget = Budget(state, 5.0, settings=Settings(), businesses=["alpha"])
    seen = []
    state._conn.set_trace_callback(seen.append)
    budget.add(0.25, "model call (assistant)", "alpha")
    state._conn.set_trace_callback(None)
    writes = [statement.split()[0] for statement in seen if not statement.startswith("SELECT")]
    assert writes == ["BEGIN", "INSERT", "INSERT", "COMMIT"]
    assert budget.spent() == 0.25 and budget.spent("alpha") == 0.25
