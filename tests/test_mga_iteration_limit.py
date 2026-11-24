"""
Test that an MGA run records exactly the number of alternative solutions requested with the
iteration_limit option, regardless of the number of workers solving in parallel, and that it
writes storage levels for each of them only when save_storage_levels is set.
"""

import contextlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from temoa._internal.temoa_sequencer import TemoaSequencer
from temoa.core.config import TemoaConfig

UTOPIA_DB = Path(__file__).parent / 'testing_outputs' / 'utopia.sqlite'

CONFIG_TEMPLATE = """
scenario = "mga_limit"
scenario_mode = "mga"
input_database = "{db}"
output_database = "{db}"
neos = false
solver = "appsi_highs"
time_sequencing = "seasonal_timeslices"
days_per_period = 365
reserve_margin = "static"
save_storage_levels = {save_storage_levels}

[MGA]
cost_epsilon = 0.03
iteration_limit = {iteration_limit}
time_limit_hrs = 1
axis = "tech_category_activity"
weighting = "hull_expansion"
num_workers = {num_workers}
"""


@pytest.mark.parametrize(
    ('iteration_limit', 'save_storage_levels', 'num_workers'),
    [(0, False, 2), (1, True, 6), (4, False, 1), (4, False, 6)],
)
def test_mga_iteration_limit_is_exact(
    iteration_limit: int, save_storage_levels: bool, num_workers: int, tmp_path: Path
) -> None:
    db = tmp_path / 'utopia_mga_limit.sqlite'
    shutil.copy(UTOPIA_DB, db)
    config_file = tmp_path / 'config.toml'
    config_file.write_text(
        CONFIG_TEMPLATE.format(
            db=db.as_posix(),
            iteration_limit=iteration_limit,
            save_storage_levels=str(save_storage_levels).lower(),
            num_workers=num_workers,
        )
    )

    config = TemoaConfig.build_config(config_file=config_file, output_path=tmp_path, silent=True)
    TemoaSequencer(config=config).start()

    with contextlib.closing(sqlite3.connect(db)) as con:
        scenarios = {
            row[0]
            for row in con.execute(
                'SELECT DISTINCT scenario FROM output_net_capacity '
                "WHERE scenario LIKE 'mga_limit-%'"
            ).fetchall()
        }
        storage_scenarios = {
            row[0] for row in con.execute('SELECT DISTINCT scenario FROM output_storage_level')
        }

    assert 'mga_limit-0' in scenarios
    assert len(scenarios) == iteration_limit + 1, (
        f'expected the base solve + {iteration_limit} alternatives, got: {sorted(scenarios)}'
    )
    assert storage_scenarios == (scenarios if save_storage_levels else set())
