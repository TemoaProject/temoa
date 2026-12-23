"""The planning reserve margin nets storage charging from the load, but not other storage inputs."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from pyomo.environ import SolverFactory, check_optimal_termination, value
from pyomo.repn import generate_standard_repn

from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig
from temoa.core.model import TemoaModel
from tests.conftest import TEST_DATA_PATH, _build_test_db

if TYPE_CHECKING:
    from pyomo.core.base.constraint import ConstraintData

gurobipy = pytest.importorskip('gurobipy')


def _build(tmp_path: Path, reserve_margin: str) -> TemoaModel:
    db = tmp_path / 'reserve_storage_input.sqlite'
    _build_test_db(db, [TEST_DATA_PATH / 'reserve_storage_input.sql'])
    config = TemoaConfig(
        scenario='reserve_storage_input',
        scenario_mode='build_only',
        input_database=db,
        output_database=db,
        output_path=tmp_path,
        solver={'name': 'gurobi_direct', 'options': {'Threads': 1, 'Method': 1}},
        time_sequencing='seasonal_timeslices',
        reserve_margin=reserve_margin,
        silent=True,
    )
    return TemoaSequencer(config).build_model()


@pytest.mark.parametrize('reserve_margin', ['static', 'dynamic'])
def test_reservoir_inflow_is_not_load(tmp_path: Path, reserve_margin: str) -> None:
    """
    The reservoir meets the whole load of 100 from 100 of inflow and is credited with 80. The
    requirement is 100 * 1.15 = 115, so 35 of gas capacity is built. When the inflow was netted
    from the load as if it were charging, the requirement was zero and no gas was built.
    """
    model = _build(tmp_path, reserve_margin)
    solver = SolverFactory('gurobi_direct')
    solver.options.update({'Threads': 1, 'Method': 1})
    assert check_optimal_termination(solver.solve(model))
    reservoir = model.v_flow_out['region', 2025, 'year', 'hour', 'water', 'reservoir', 2020, 'elc']
    assert value(reservoir) == pytest.approx(100, rel=1e-5)
    assert value(model.v_capacity['region', 2025, 'gas_plant', 2025]) == pytest.approx(35, rel=1e-5)


@pytest.mark.parametrize('reserve_margin', ['static', 'dynamic'])
def test_battery_charging_is_still_netted(tmp_path: Path, reserve_margin: str) -> None:
    """The battery's charging stays in the reserve constraint; the reservoir's inflow does not."""
    model = _build(tmp_path, reserve_margin)
    row = cast('ConstraintData', model.reserve_margin_constraint['region', 2025, 'year', 'hour'])
    names = {var.name for var in generate_standard_repn(row.body).linear_vars}
    flow_in = 'v_flow_in[region,2025,year,hour,{0},{1},2020,elc]'
    assert flow_in.format('elc', 'battery') in names
    assert flow_in.format('water', 'reservoir') not in names
