"""The edges of the expenses feature: the switch in business.json, the cost
report, the simulator's print-out and the amount formatter. Invented data."""

import pytest

from jarvis import costs, sim
from jarvis.context import Registry, RegistryError
from jarvis.money import rupiah
from jarvis.settings import Settings
from jarvis.store import Store
from jarvis.types import Expense
from tests.conftest import ALPHA, FIXTURES, NOW, REPO, TEKNIK, make_teknik, new_expense, reply, teknik_msg, \
    write_business


# --- the switch --------------------------------------------------------------
def test_no_tracked_business_but_the_expense_fixture_has_a_feature_on(root):
    assert Registry.load(root).get("alpha").features == ()
    for folder in (FIXTURES, REPO / "businesses"):
        assert all(b.features == () for b in Registry.load(REPO, folder).all())
    assert Registry.load(REPO, TEKNIK).get("demo-teknik").features == ("expenses",)


def test_features_are_read_from_business_json(root):
    write_business(root, dict(ALPHA, key="gamma", name="Gamma", groups=[{"id": "sim:g", "name": "G"}],
                              features=["expenses", "expenses"]), "g")
    assert Registry.load(root).get("gamma").features == ("expenses",)


@pytest.mark.parametrize("bad", [["expense"], ["expenses", "payroll"], "expenses", {"expenses": True}, [1]])
def test_an_unknown_feature_stops_loading(root, bad):
    write_business(root, dict(ALPHA, key="gamma", name="Gamma", groups=[{"id": "sim:g", "name": "G"}], features=bad),
                   "g")
    with pytest.raises(RegistryError, match="features"):
        Registry.load(root)


# --- the cost report -----------------------------------------------------------
def _report(with_expense):
    """One Assistant call for one message; with or without an expense written because of it."""
    store = Store(":memory:")
    bs = store.for_business("demo-teknik")
    bs.save_message(teknik_msg("beli kabel 250rb"), sender="Rini")
    at = NOW.isoformat(timespec="seconds")
    bs.log_model_call(message_id="m1", role="assistant", model="big", input_tokens=100_000, output_tokens=0,
                      cached_tokens=0, at=at)
    if with_expense:
        bs.create_expense(Expense(id="", spent_on="2027-01-05", amount=250000, what="kabel"), by="Rini", at=at,
                          source_message_id="m1")
        bs.add_outbox(group_id="sim:demo-teknik", kind="reaction", text="🧾", in_reply_to="m1", at=at)
    return costs.detail(store, Settings(prices={"big": {"input": 2.0, "output": 10.0}}))


def test_a_call_that_recorded_an_expense_counts_as_an_outcome_not_as_nothing():
    cells = _report(True)["outcomes"]["by_role"]["assistant"]
    assert (cells["task change"]["calls"], cells["neither"]["calls"], cells["reply only"]["calls"]) == (1, 0, 0)
    cells = _report(False)["outcomes"]["by_role"]["assistant"]
    assert (cells["task change"]["calls"], cells["neither"]["calls"]) == (0, 1)


# --- the simulator ---------------------------------------------------------------
def test_the_simulator_prints_an_expense_action(root, capsys):
    j, _ = make_teknik(root, [reply([new_expense(701000, "tiket kapal")], "ack", "Dicatat ya Kak")])
    sim.play(j, teknik_msg("@Jarvis tiket kapal 701.000", mentions_jarvis=True))
    out = capsys.readouterr().out
    assert '+ new_expense E1 "tiket kapal" Rp701.000 on 2027-01-05 paid_by=Rini status=ok' in out


# --- money as people read it ---------------------------------------------------
@pytest.mark.parametrize("amount, text", [(0, "Rp0"), (500, "Rp500"), (45000, "Rp45.000"), (1250000, "Rp1.250.000"),
                                          (10_000_000_000, "Rp10.000.000.000")])
def test_rupiah_is_written_with_dots(amount, text):
    assert rupiah(amount) == text
