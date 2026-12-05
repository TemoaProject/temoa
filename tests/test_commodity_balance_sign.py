"""A commodity balance's dual is the commodity's price, whatever expressions its two sides hold."""

import contextlib
import sqlite3
from pathlib import Path

import pytest

from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig
from tests.conftest import TEST_DATA_PATH, _build_test_db

gurobipy = pytest.importorskip('gurobipy')

# The purchase's variable cost. The period is one year long and nothing is discounted, so this is
# also what one more unit of electricity costs in the objective.
PRICE = 20


@pytest.mark.parametrize('annual_makers', [0, 1, 2])
@pytest.mark.parametrize(
    'flag,constraint,balances',
    [
        ('p', 'commodity_balance_constraint', 2),
        ('wp', 'commodity_balance_constraint', 2),
        ('a', 'annual_commodity_balance_constraint', 1),
        ('wa', 'annual_commodity_balance_constraint', 1),
    ],
)
def test_balance_dual_is_the_set_price(
    tmp_path: Path, flag: str, constraint: str, balances: int, annual_makers: int
) -> None:
    """
    Electricity is bought only at a set price; the annual makers cost more and stay idle. Every
    balance of electricity (one per time slice, or one for the year) has that price as its dual.
    With two annual makers, the balance by time slice used to be stored the other way round, and
    its dual came back negative.
    """
    db = tmp_path / 'balance_sign.sqlite'
    _build_test_db(db, [TEST_DATA_PATH / 'balance_sign.sql'])
    makers = ['annual_a', 'annual_b'][:annual_makers]
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE commodity SET flag = ? WHERE name = 'elc'", (flag,))
        for n, tech in enumerate(makers, start=1):
            con.execute(
                'INSERT INTO technology(tech, flag, sector, annual) '
                "VALUES (?, 'p', 'electricity', 1)",
                (tech,),
            )
            con.execute(
                'INSERT INTO efficiency'
                '(region, input_comm, tech, vintage, output_comm, efficiency) '
                "VALUES ('region', 'source', ?, 2020, 'elc', 1)",
                (tech,),
            )
            con.execute(
                'INSERT INTO cost_variable(region, period, tech, vintage, cost) '
                "VALUES ('region', 2020, ?, 2020, ?)",
                (tech, PRICE + 10 * n),
            )
        con.commit()
    config = TemoaConfig(
        scenario='balance_sign',
        scenario_mode='perfect_foresight',
        input_database=db,
        output_database=db,
        output_path=tmp_path,
        solver={'name': 'gurobi_direct', 'options': {'Threads': 1, 'Method': 1}},
        time_sequencing='seasonal_timeslices',
        reserve_margin='static',
        silent=True,
        save_duals=True,
    )
    TemoaSequencer(config).start()

    with contextlib.closing(sqlite3.connect(db)) as con:
        duals = [
            dual
            for (dual,) in con.execute(
                'SELECT dual FROM output_dual_variable WHERE constraint_name LIKE ?',
                (f'{constraint}[%',),
            )
        ]
        made_annually = con.execute(
            'SELECT COALESCE(SUM(flow), 0) FROM output_flow_out WHERE tech IN (?, ?)',
            ('annual_a', 'annual_b'),
        ).fetchone()[0]
    assert made_annually == pytest.approx(0, abs=1e-5)
    assert duals == [pytest.approx(PRICE, rel=1e-5)] * balances
