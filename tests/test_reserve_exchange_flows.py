"""With reserve_exchange_flows, the dynamic reserve margin counts actual line flows."""

import contextlib
import sqlite3
from pathlib import Path

import pytest
from pyomo.environ import SolverFactory, check_optimal_termination, value

from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig
from tests.conftest import TEST_DATA_PATH, _build_test_db

gurobipy = pytest.importorskip('gurobipy')


def _config(tmp_path: Path, reserve_margin: str, flows: bool) -> TemoaConfig:
    db = tmp_path / 'reserve_exchange_flows.sqlite'
    if not db.exists():
        _build_test_db(db, [TEST_DATA_PATH / 'reserve_exchange_flows.sql'])
    return TemoaConfig(
        scenario='reserve_exchange_flows',
        scenario_mode='build_only',
        input_database=db,
        output_database=db,
        output_path=tmp_path,
        solver={'name': 'gurobi_direct', 'options': {'Threads': 1, 'Method': 1}},
        time_sequencing='seasonal_timeslices',
        reserve_margin=reserve_margin,
        reserve_exchange_flows=flows,
        silent=True,
    )


@pytest.mark.parametrize(
    'flows,efficiency,capacity_a,capacity_b',
    [
        # Line capacity counts at both ends and cancels: each region holds 100 * 1.12 = 112 of
        # its own, and A builds 130 to generate what it sends.
        (False, 1.0, 130, 112),
        # B counts the 30 it receives and needs 82; A must also cover what it sends, 142.
        (True, 1.0, 142, 82),
        # With losses A sends 30 / 0.9 to deliver 30, and only A counts the loss.
        (True, 0.9, 112 + 30 / 0.9, 82),
    ],
)
def test_line_flows_count_toward_reserves(
    tmp_path: Path, flows: bool, efficiency: float, capacity_a: float, capacity_b: float
) -> None:
    config = _config(tmp_path, 'dynamic', flows)
    with contextlib.closing(sqlite3.connect(config.input_database)) as con:
        con.execute("UPDATE efficiency SET efficiency = ? WHERE tech = 'line'", (efficiency,))
        con.commit()
    model = TemoaSequencer(config).build_model()
    solver = SolverFactory('gurobi_direct')
    solver.options.update({'Threads': 1, 'Method': 1})
    assert check_optimal_termination(solver.solve(model))
    sent = model.v_flow_out['A-B', 2025, 'year', 'hour', 'elc', 'line', 2020, 'elc']
    assert value(sent) == pytest.approx(30, rel=1e-5)
    assert value(model.v_capacity['A', 2025, 'plant', 2025]) == pytest.approx(capacity_a, rel=1e-5)
    assert value(model.v_capacity['B', 2025, 'plant', 2025]) == pytest.approx(capacity_b, rel=1e-5)


def test_option_requires_dynamic_reserves(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='dynamic'):
        _config(tmp_path, 'static', True)
