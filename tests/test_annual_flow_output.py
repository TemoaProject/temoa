"""
Every flow is written once a year to output_flow_in_annual, output_flow_out_annual and
output_curtailment_annual, summed over the time slices of its period. The time_slice_flows setting
chooses which flows are also written by time slice to output_flow_in, output_flow_out and
output_curtailment: none ('none', the default), the flows that vary by time slice ('non_annual'),
or every flow, with the flows that have one value a year spread over the time slices ('all').
"""

import contextlib
import shutil
import sqlite3
from collections import defaultdict
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from temoa._internal.table_writer import OUTPUT_THRESHOLD_DEFAULTS
from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig
from temoa.utilities.database_util import DatabaseUtil

SCENARIO = 'annual_flow_output'
SETTINGS = ('none', 'non_annual', 'all')
CONFIGS = Path(__file__).parent / 'testing_configs'
# time-slice table: (annual table, value column)
TABLES = {
    'output_flow_in': ('output_flow_in_annual', 'flow'),
    'output_flow_out': ('output_flow_out_annual', 'flow'),
    'output_curtailment': ('output_curtailment_annual', 'curtailment'),
}

# (config file, an annual technology that must run, an annual flex technology or None)
cases = [
    ('config_materials.toml', 'MANUFAC_NMC', None),
    ('config_emissions.toml', 'TechAnnual', 'TechAnnualFlex'),
]

FlowKey = tuple[str, int, str | None, str, int, str | None]
Solved = dict[str, sqlite3.Connection]


def _config(config_file: str, tmp_path: Path) -> TemoaConfig:
    config = TemoaConfig.build_config(
        config_file=CONFIGS / config_file, output_path=tmp_path, silent=True
    )
    # a copy, so this scenario's results stay out of the database other tests read
    db = tmp_path / Path(config.input_database).name
    shutil.copyfile(config.input_database, db)
    config.input_database = db
    config.output_database = db
    config.scenario = SCENARIO
    return config


def _solve(config_file: str, tmp_path: Path, time_slice_flows: str) -> Path:
    config = _config(config_file, tmp_path)
    config.time_slice_flows = time_slice_flows
    TemoaSequencer(config=config).start()
    return Path(config.output_database)


@pytest.fixture(scope='module', params=cases, ids=[c[0] for c in cases])
def solved(
    request: Any, tmp_path_factory: Any
) -> Generator[tuple[Solved, str, str | None], None, None]:
    """The same model solved with each setting of time_slice_flows."""
    config_file, annual_tech, flex_tech = request.param
    dbs = {
        setting: _solve(config_file, tmp_path_factory.mktemp(setting), setting)
        for setting in SETTINGS
    }
    with contextlib.ExitStack() as stack:
        cons = {
            setting: stack.enter_context(contextlib.closing(sqlite3.connect(db)))
            for setting, db in dbs.items()
        }
        yield cons, annual_tech, flex_tech


def _annual_techs(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute('SELECT tech FROM technology WHERE annual = 1')}


def _flows(con: sqlite3.Connection, table: str, annual: bool) -> dict[FlowKey, float]:
    """The annual rows, or the time-slice rows summed over the time slices of their period."""
    annual_table, column = TABLES[table]
    totals: dict[FlowKey, float] = defaultdict(float)
    rows = con.execute(
        f'SELECT region, period, input_comm, tech, vintage, output_comm, {column} '
        f'FROM {annual_table if annual else table} WHERE scenario = ?',
        (SCENARIO,),
    ).fetchall()
    for r, p, i, t, v, o, flow in rows:
        totals[r, p, i, t, v, o] += flow
    return totals


def _one_value_a_year(key: FlowKey, annual_techs: set[str]) -> bool:
    """An annual technology's flow, a construction input or an end-of-life output."""
    _r, _p, i, t, _v, o = key
    return t in annual_techs or i is None or o is None


def _count(con: sqlite3.Connection, query: str) -> int:
    return int(con.execute(query, (SCENARIO,)).fetchone()[0])


def _n_slices(con: sqlite3.Connection) -> int:
    return int(
        con.execute('SELECT count(*) FROM time_season').fetchone()[0]
        * con.execute('SELECT count(*) FROM time_of_day').fetchone()[0]
    )


def test_annual_tables_do_not_depend_on_the_setting(
    solved: tuple[Solved, str, str | None],
) -> None:
    cons, annual_tech, _flex_tech = solved
    base = {table: _flows(cons['none'], table, annual=True) for table in TABLES}
    assert sum(f for k, f in base['output_flow_out'].items() if k[3] == annual_tech) > 0, (
        f'{annual_tech} must run for this test to mean anything'
    )
    for setting in SETTINGS[1:]:
        for table, flows in base.items():
            other = _flows(cons[setting], table, annual=True)
            assert set(other) == set(flows), f'{table}: annual rows differ with {setting}'
            for key, flow in flows.items():
                assert other[key] == pytest.approx(flow, rel=1e-5), (setting, table, key)


def test_none_writes_no_time_slice_rows(solved: tuple[Solved, str, str | None]) -> None:
    cons, _annual_tech, _flex_tech = solved
    for table in TABLES:
        n = _count(cons['none'], f'SELECT count(*) FROM {table} WHERE scenario = ?')
        assert n == 0, f'{table} has {n} time-slice rows with time_slice_flows = "none"'


def test_non_annual_writes_the_flows_that_vary_by_time_slice(
    solved: tuple[Solved, str, str | None],
) -> None:
    cons, _annual_tech, _flex_tech = solved
    con = cons['non_annual']
    annual_techs = _annual_techs(con)
    for table in TABLES:
        per_slice = _flows(con, table, annual=False)
        annual = _flows(con, table, annual=True)
        if table != 'output_curtailment':
            assert per_slice, f'{table} has no time-slice rows'
        assert not [k for k in per_slice if _one_value_a_year(k, annual_techs)], (
            f'flows with one value a year have time-slice rows in {table}'
        )
        for key, flow in per_slice.items():
            assert annual[key] == pytest.approx(flow, rel=1e-5), (table, key)
        for key in annual:
            if not _one_value_a_year(key, annual_techs):
                assert key in per_slice, (table, key)


def test_all_writes_every_flow_by_time_slice(solved: tuple[Solved, str, str | None]) -> None:
    """Every flow's time-slice rows sum to its annual row, less the time slices in which a flow
    spread over the year falls below the output threshold, which are not written."""
    cons, annual_tech, _flex_tech = solved
    con = cons['all']
    annual_techs = _annual_techs(con)
    below_threshold = _n_slices(con) * OUTPUT_THRESHOLD_DEFAULTS['activity']
    for table in TABLES:
        per_slice = _flows(con, table, annual=False)
        annual = _flows(con, table, annual=True)
        assert set(per_slice) <= set(annual), table
        for key, flow in annual.items():
            assert per_slice.get(key, 0.0) == pytest.approx(flow, rel=1e-5, abs=below_threshold), (
                table,
                key,
            )
        # the flows that vary by time slice are written as with 'non_annual'
        non_annual = _flows(cons['non_annual'], table, annual=False)
        varying = {k: f for k, f in per_slice.items() if not _one_value_a_year(k, annual_techs)}
        assert varying == pytest.approx(non_annual, rel=1e-5), table
    flow_out = _flows(con, 'output_flow_out', annual=False)
    assert any(k[3] == annual_tech for k in flow_out)


def test_construction_and_end_of_life_by_time_slice(
    solved: tuple[Solved, str, str | None],
) -> None:
    """Construction inputs and end-of-life outputs are written by time slice only with 'all'."""
    cons, _annual_tech, _flex_tech = solved
    con = cons['all']
    construction = _count(
        con,
        'SELECT count(*) FROM output_flow_in_annual WHERE scenario = ? AND output_comm IS NULL',
    )
    end_of_life = _count(
        con,
        'SELECT count(*) FROM output_flow_out_annual WHERE scenario = ? AND input_comm IS NULL',
    )
    if construction == 0 and end_of_life == 0:
        pytest.skip('no construction inputs or end-of-life outputs in this model')
    for table, column, count in (
        ('output_flow_in', 'output_comm', construction),
        ('output_flow_out', 'input_comm', end_of_life),
    ):
        query = f'SELECT count(*) FROM {table} WHERE scenario = ? AND {column} IS NULL'
        assert _count(cons['non_annual'], query) == 0, table
        if count:
            assert _count(cons['all'], query) > 0, table


def test_annual_tech_input(solved: tuple[Solved, str, str | None]) -> None:
    """An annual technology's input is its output over its efficiency."""
    cons, annual_tech, _flex_tech = solved
    con = cons['none']
    efficiency = {
        (r, i, t, v, o): eff
        for r, i, t, v, o, eff in con.execute(
            'SELECT region, input_comm, tech, vintage, output_comm, efficiency FROM efficiency '
            'WHERE tech = ?',
            (annual_tech,),
        )
    }
    flow_in = _flows(con, 'output_flow_in', annual=True)
    flow_out = _flows(con, 'output_flow_out', annual=True)
    checked = 0
    for (r, p, i, t, v, o), out in flow_out.items():
        if t != annual_tech:
            continue
        assert flow_in[r, p, i, t, v, o] == pytest.approx(out / efficiency[r, i, t, v, o], rel=1e-5)
        checked += 1
    assert checked > 0


def test_annual_flex(solved: tuple[Solved, str, str | None]) -> None:
    cons, _annual_tech, flex_tech = solved
    if flex_tech is None:
        pytest.skip('no annual flex technology in this model')
    assert flex_tech in _annual_techs(cons['none'])
    flex = _flows(cons['none'], 'output_curtailment', annual=True)
    assert sum(val for key, val in flex.items() if key[3] == flex_tech) > 0, (
        f'{flex_tech} must flex for this test to mean anything'
    )
    per_slice = _flows(cons['all'], 'output_curtailment', annual=False)
    assert any(key[3] == flex_tech for key in per_slice)


def test_database_util_totals_do_not_depend_on_the_setting(
    solved: tuple[Solved, str, str | None],
) -> None:
    cons, _annual_tech, _flex_tech = solved
    periods = [
        r[0] for r in cons['none'].execute('SELECT DISTINCT period FROM output_flow_out_annual')
    ]
    utils = {
        setting: DatabaseUtil(con.execute('PRAGMA database_list').fetchone()[2], scenario=SCENARIO)
        for setting, con in cons.items()
    }
    try:
        for period in periods:
            for comm_type in ('input', 'output'):
                base = utils['none'].get_output_flow_for_period(period, None, comm_type=comm_type)
                columns = list(base.columns[:-1])
                base = base.set_index(columns).sort_index()
                assert len(base) > 0
                for setting in SETTINGS[1:]:
                    other = utils[setting].get_output_flow_for_period(
                        period, None, comm_type=comm_type
                    )
                    other = other.set_index(columns).sort_index()
                    assert list(other.index) == list(base.index)
                    assert other['flow'].to_list() == pytest.approx(
                        base['flow'].to_list(), rel=1e-5
                    )
    finally:
        for util in utils.values():
            util.close()


def test_database_made_before_the_annual_flow_tables(tmp_path: Path) -> None:
    """A database whose schema predates the annual flow tables gets them when results are
    written, and the scenario's rows in an old output_flow_out_summary are cleared."""
    config = _config('config_emissions.toml', tmp_path)
    with contextlib.closing(sqlite3.connect(config.output_database)) as con:
        con.executescript(
            'DROP TABLE output_curtailment_annual; DROP TABLE output_flow_in_annual; '
            'DROP TABLE output_flow_out_annual; '
            'CREATE TABLE output_flow_out_summary (scenario TEXT, region TEXT, sector TEXT, '
            'period INTEGER, input_comm TEXT, tech TEXT, vintage INTEGER, output_comm TEXT, '
            'flow REAL, PRIMARY KEY (scenario, region, period, input_comm, tech, vintage, '
            'output_comm));'
        )
        con.execute(
            'INSERT INTO output_flow_out_summary VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (SCENARIO, 'A', None, 2000, 'a', 'b', 2000, 'c', 1.0),
        )
        con.commit()
    TemoaSequencer(config=config).start()
    with contextlib.closing(sqlite3.connect(config.output_database)) as con:
        for table in ('output_flow_in_annual', 'output_flow_out_annual'):
            n = _count(con, f'SELECT count(*) FROM {table} WHERE scenario = ?')
            assert n > 0, f'{table} is empty'
        n = _count(con, 'SELECT count(*) FROM output_flow_out_summary WHERE scenario = ?')
        assert n == 0


def test_invalid_setting(tmp_path: Path) -> None:
    config_file = tmp_path / 'config.toml'
    config_file.write_text(
        'time_slice_flows = "hourly"\n' + (CONFIGS / 'config_emissions.toml').read_text()
    )
    with pytest.raises(ValueError, match='time_slice_flows'):
        TemoaConfig.build_config(config_file=config_file, output_path=tmp_path, silent=True)
