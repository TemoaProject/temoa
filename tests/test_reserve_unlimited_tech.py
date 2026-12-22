"""A technology with unlimited capacity can be in the planning reserve set."""

from pathlib import Path

import pytest
from pyomo.environ import SolverFactory, check_optimal_termination, value

from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig
from tests.conftest import TEST_DATA_PATH, _build_test_db

gurobipy = pytest.importorskip('gurobipy')


@pytest.mark.parametrize('reserve_margin', ['static', 'dynamic'])
def test_unserved_load_counts_toward_the_requirement(tmp_path: Path, reserve_margin: str) -> None:
    """
    Unserved load is an unlimited technology in the reserve set. Its output of 10 counts toward
    the load, so the requirement is 100 * 1.12 = 112, not 90 * 1.12. It adds no capacity, so
    112 - 90 = 22 of peaking capacity is built.
    """
    db = tmp_path / 'reserve_unlimited_tech.sqlite'
    _build_test_db(db, [TEST_DATA_PATH / 'reserve_unlimited_tech.sql'])
    config = TemoaConfig(
        scenario='reserve_unlimited_tech',
        scenario_mode='build_only',
        input_database=db,
        output_database=db,
        output_path=tmp_path,
        solver={'name': 'gurobi_direct', 'options': {'Threads': 1, 'Method': 1}},
        time_sequencing='seasonal_timeslices',
        reserve_margin=reserve_margin,
        silent=True,
    )
    model = TemoaSequencer(config).build_model()
    solver = SolverFactory('gurobi_direct')
    solver.options.update({'Threads': 1, 'Method': 1})
    assert check_optimal_termination(solver.solve(model))
    unserved = model.v_flow_out['region', 2025, 'year', 'hour', 'gas', 'unserved', 2025, 'elc']
    assert value(unserved) == pytest.approx(10, rel=1e-5)
    assert value(model.v_capacity['region', 2025, 'peaker', 2025]) == pytest.approx(22, rel=1e-5)
