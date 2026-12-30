"""
This module provides the MyopicSequencer class, which orchestrates the
process of solving a sequence of myopic optimization problems.
"""

import logging
import sqlite3
import sys
from collections import deque
from importlib import resources, util
from pathlib import Path
from sqlite3 import Connection
from typing import Any, cast

from pyomo.environ import value

from temoa._internal import run_actions
from temoa._internal.table_writer import TableWriter
from temoa.core.config import TemoaConfig
from temoa.core.model import TemoaModel
from temoa.core.solver_spec import resolve_solver_options
from temoa.data_io.hybrid_loader import HybridLoader
from temoa.data_processing.db_to_excel import make_excel
from temoa.extensions.myopic.myopic_index import MyopicIndex
from temoa.extensions.myopic.myopic_progress_mapper import MyopicProgressMapper
from temoa.model_checking.pricing_check import price_checker
from temoa.utilities.sqlite_utils import tune_sqlite_connection

logger = logging.getLogger(__name__)

table_script_file = resources.files('temoa.extensions.myopic') / 'make_myopic_tables.sql'


class MyopicSequencer:
    """
    A sequencer for solving myopic problems
    """

    # Tables that are cleaned of (scenario) data before run
    tables_with_scenario_reference = [
        'output_built_capacity',
        'output_cost',
        'output_curtailment',
        'output_curtailment_annual',
        'output_dual_variable',
        'output_emission',
        'output_flow_in',
        'output_flow_in_annual',
        'output_flow_out',
        'output_flow_out_annual',
        'output_net_capacity',
        'output_objective',
        'output_retired_capacity',
        'output_storage_level',
        'output_unit_commitment',
    ]
    # Tables a database may not have yet: the writer makes them when it first writes to them
    tables_that_may_be_missing = (
        'output_curtailment_annual',
        'output_flow_in_annual',
        'output_flow_out_annual',
        'output_unit_commitment',
    )
    tables_without_scenario_reference = [
        'myopic_efficiency',
    ]

    # Tables that may be cleaned by period during myopic run
    # note:  below excludes myopic_efficiency, which is managed separately

    tables_with_period = [
        'output_cost',
        'output_curtailment',
        'output_curtailment_annual',
        'output_emission',
        'output_flow_in',
        'output_flow_in_annual',
        'output_flow_out',
        'output_flow_out_annual',
        'output_net_capacity',
        'output_retired_capacity',
        'output_storage_level',
        'output_unit_commitment',
    ]

    capacity_epsilon: float
    debugging: bool
    optimization_periods: list[int] | None
    instance_queue: deque[MyopicIndex]
    progress_mapper: MyopicProgressMapper | None
    config: TemoaConfig | None
    # these are initialized during characterize_run()
    output_con: sqlite3.Connection | None = None
    cursor: sqlite3.Cursor | None = None
    table_writer: TableWriter | None = None
    view_depth: int | None = None
    step_size: int | None = None
    run_status: bool | None = None
    evolving: bool
    evolution_script: str

    def __init__(self, config: TemoaConfig | None) -> None:
        # Minimum capacity (MW) to carry forward between myopic periods.
        # Configurable via [myopic] capacity_threshold in TOML.
        default_cap_threshold = 1e-3
        if config and config.myopic_inputs:
            self.capacity_epsilon = float(
                cast('Any', config.myopic_inputs.get('capacity_threshold', default_cap_threshold))
            )
        else:
            self.capacity_epsilon = default_cap_threshold
        self.debugging = False
        self.optimization_periods = None
        self.instance_queue = deque()  # a LIFO queue
        self.period_costs: dict[int, tuple[float, float, bool]] = {}
        self.progress_mapper = None
        self.config = config
        # allow a "shunt" (None) here so we can test parts of this by passing a None config
        if self.config:
            self.output_con = self.get_connection()
            self.cursor = self.output_con.cursor()
            self.table_writer = TableWriter(self.config)
            # break out what is needed from the config
            myopic_options = config.myopic_inputs if config else None
            if not myopic_options:
                logger.error(
                    'The myopic mode was selected, but no options were received.\n %s',
                    config.myopic_inputs if config else None,
                )
                raise RuntimeError('No myopic options received.  See log file.')
            else:
                self.view_depth = int(cast('Any', myopic_options.get('view_depth')))
                if not isinstance(self.view_depth, int) or self.view_depth < 1:
                    raise ValueError(f'view_depth is not a positive integer {self.view_depth}')
                self.step_size = int(cast('Any', myopic_options.get('step_size')))
                if not isinstance(self.step_size, int) or self.step_size < 1:
                    raise ValueError(f'step_size is not a positive integer {self.step_size}')
                if self.step_size > self.view_depth:
                    raise ValueError(
                        f'the Myopic step size({self.step_size}) '
                        f'is larger than the view depth ({self.view_depth}).  '
                        f'Check config'
                    )
                self.evolving = bool(myopic_options.get('evolving'))
                self.evolution_script = str(myopic_options.get('evolution_script') or '')
        else:
            # A None was passed for config and the caller is responsible for setting instance vars
            pass

    def get_connection(self) -> Connection:
        """
        Get a connection to the output database
        :return: a database connection
        """
        if self.config is None:
            raise RuntimeError('Config is not initialized')
        input_file = self.config.input_database
        output_db = self.config.output_database

        if input_file.suffix not in {'.db', '.sqlite'}:
            logger.error(
                'The myopic mode processing only currently supports sourcing from a '
                'sqlite database.  Input file specified: %s',
                input_file,
            )
            raise RuntimeError('Received improper input file type.  See log file.')

        # check to see if the output_db IS the input_db, if so go forward with it.
        if input_file == output_db:
            con = sqlite3.connect(input_file)
            logger.info('Connected to database: %s', input_file)
        else:
            msg = (
                'Myopic Mode processing only supports a single database (i.e. input_file = '
                'output_db).\n'
                'This is due to the linkage between input and output and the use of Myopic tables\n'
                'in the database to orchestrate the run.  Either reset both input and output to '
                'point\n'
                'to the same db or make a copy to preserve the original and point both '
                'input/output\n'
                'to the copy.'
            )
            sys.stderr.write(msg)
            logger.error('Run aborted.  I/O database pointers are different')
            sys.exit(-1)

        tune_sqlite_connection(con, self.config)

        return con

    def start(self) -> None:
        if self.config is None:
            raise RuntimeError('Config is not initialized')

        # load up the instance queue
        self.characterize_run()

        # create the Myopic Output tables, if they don't already exist.
        with resources.as_file(table_script_file) as script_path:
            self.execute_script(script_path)

        # clear out the old riff-raff
        self.clear_old_results()
        self.period_costs.clear()

        # start building the myopic_efficiency table.
        self.initialize_myopic_efficiency_table()

        last_instance_status = None  # solve status
        last_base_year = None
        idx: MyopicIndex | None = None  # just a type-hint

        logger.info('Starting Myopic Sequence')
        # 1, 2, 3...
        while len(self.instance_queue) > 0:
            if last_instance_status is None:
                idx = self.instance_queue.pop()
                last_base_year = idx.base_year  # starting here
            elif last_instance_status == 'optimal':
                idx = self.instance_queue.pop()
            elif last_instance_status == 'roll_back':
                if self.optimization_periods is None:
                    raise RuntimeError('optimization_periods not initialized')
                if idx is None:
                    raise RuntimeError('idx is None')
                curr_start_idx = self.optimization_periods.index(idx.base_year)
                new_start_idx = curr_start_idx - 1  # back up 1 increment, expanding the window
                if new_start_idx < 0:
                    logger.error('Failed myopic iteration.  Cannot back up any further.')
                    raise RuntimeError(
                        'Myopic iteration failed during attempt to back up recursively before '
                        'start of optimization period.'
                    )
                # roll back the start year by making a new index, increase the depth, keep the
                # same last year
                base_year = self.optimization_periods[new_start_idx]
                idx = MyopicIndex(
                    base_year=base_year,
                    step_year=idx.step_year,  # no change
                    last_demand_year=idx.last_demand_year,  # no change
                    last_year=idx.last_year,  # no change
                )
            else:
                raise RuntimeError('Illegal state in myopic iteration.')
            logger.info('Processing Myopic Index: %s', idx)

            # 4. If evolving, call the evolution script and pass it the myopic index
            # and last instance status, unless is first iteration (pointless)
            if self.evolving and last_instance_status is not None:
                self.run_evolution_script(
                    idx=idx,
                    last_base_year=last_base_year,
                    last_instance_status=last_instance_status,
                    con=self.output_con,
                )

            # 5. update the myopic_efficiency table so it is ready for the upcoming data pull.
            if not self.config.silent and self.progress_mapper and idx:
                self.progress_mapper.report(idx, 'load')
            self.update_myopic_efficiency_table(myopic_index=idx, prev_base=last_base_year)

            # 6. pull the data
            assert self.output_con is not None
            # make a data loader
            data_loader = HybridLoader(self.output_con, self.config)
            data_portal = data_loader.load_data_portal(myopic_index=idx)

            # 7. build
            instance = run_actions.build_instance(
                loaded_portal=data_portal,
                model_name=self.config.scenario,
                silent=True,  # override this, we do our own reporting...
                keep_lp_file=self.config.save_lp_file,
                lp_path=self.config.output_path
                / ''.join(('LP', str(idx.base_year))),  # base year folder
                extensions=self.config.extensions,
            )

            # 8.  Run checks...
            if not self.config.silent and self.progress_mapper and idx:
                self.progress_mapper.report(idx, 'check')
            if self.config.price_check:
                good_prices = price_checker(instance)
                if not good_prices and not self.config.silent:
                    print('\nWarning:  Cost anomalies discovered.  Check log file for details.')

            # 9.  Run the model and assess solve status
            if not self.config.silent and self.progress_mapper and idx:
                self.progress_mapper.report(idx, 'solve')
            model, results = run_actions.solve_instance(
                instance=instance,
                solver_name=self.config.solver_name,
                silent=True,
                solver_suffixes=['dual'] if self.config.save_duals else None,
                solver_options=resolve_solver_options(self.config.solver),
            )

            optimal, status = run_actions.check_solve_status(results)
            if not optimal:
                logger.warning('FAILED myopic iteration on %s', idx)
                logger.warning('Status: %s', status)
                last_instance_status = 'roll_back'
                # restart loop
                continue
            else:
                last_instance_status = 'optimal'

            logger.info('Completed myopic iteration on %s', idx)

            # 10, 11.  Update the output tables...
            # first, clear any possible previous results that overlap, we might have been
            # backtracking...
            if idx:
                self.clear_results_after(idx.base_year)
            self.record_period_costs(model)
            # add the new results...
            if not self.config.silent and self.progress_mapper and idx:
                self.progress_mapper.report(idx, 'report')
            # write results by appending.  We have already cleared necessary items
            assert self.table_writer is not None
            self.table_writer.write_results(model=model, append=True)
            # handle side-case for writing duals
            if self.config.save_duals:
                self.table_writer.write_dual_variables(results=results, iteration=idx.base_year)

            # prep next loop
            last_base_year = idx.base_year if idx else last_base_year  # update

            # delete anything in the output_objective table, it is nonsensical...
            assert self.output_con is not None
            self.output_con.execute(
                f'DELETE FROM output_objective WHERE scenario == "{self.config.scenario}"'
            )
            self.output_con.commit()

        # Preserve the total of discounted costs retained in the output table.
        total_cost = self.get_current_total_cost(
            last_base_year if last_base_year is not None else 0
        )

        assert self.output_con is not None
        totals = [('total_cost', total_cost)]
        if any(has_hurdle for _, _, has_hurdle in self.period_costs.values()):
            totals.append(
                ('choice_score', sum(score for _, score, _ in self.period_costs.values()))
            )
        self.output_con.executemany(
            'INSERT INTO output_objective(scenario, objective_name, total_system_cost) '
            'VALUES (?, ?, ?)',
            [(self.config.scenario, name, amount) for name, amount in totals],
        )
        self.output_con.commit()

        if self.config.save_excel:
            temp_scenario = set()
            temp_scenario.add(self.config.scenario)
            excel_filename = self.config.output_path / self.config.scenario
            make_excel(str(self.config.output_database), excel_filename, temp_scenario)

    def get_current_total_cost(self, base_year: int) -> float:
        """Return the discounted cost total from the retained output rows."""
        assert self.output_con is not None
        assert self.config is not None
        total_cost = self.output_con.execute(
            'SELECT SUM(d_invest)+SUM(d_fixed)+SUM(d_var)+SUM(d_emiss) FROM output_cost '
            'WHERE scenario == ?',
            (self.config.scenario,),
        ).fetchone()[0]
        return float(total_cost) if total_cost is not None else 0.0

    def record_period_costs(self, model: TemoaModel) -> None:
        """Retain solved period costs; later windows replace forecasts and rollbacks."""
        for p in model.time_optimize:
            has_hurdle = any(
                value(model.hurdle_rate[r, t, v]) != 0
                for r, t, v in model.hurdle_rate.sparse_keys()
                if v == p
            )
            self.period_costs[p] = (
                float(value(model.period_real_cost[p])),
                float(value(model.period_choice_score[p])),
                has_hurdle,
            )

    def initialize_myopic_efficiency_table(self) -> None:
        """
        create a new myopic_efficiency table and pre-load it with all existing_capacity
        :return:
        """
        # clear out everything from previous runs
        assert self.cursor is not None
        assert self.output_con is not None
        self.cursor.execute('DELETE FROM myopic_efficiency WHERE 1')
        self.output_con.commit()

        # the -1 for base year is used to indicate "existing" for flag purposes
        # we will just use the "existing" flag in the orig db to set this up and capture
        # all values in those vintages as "existing"
        # the "coalesce" is an if-else structure to pluck out the correct lifetime value,
        # precedence left->right
        default_lifetime = TemoaModel.default_lifetime_tech
        query = (
            'INSERT INTO myopic_efficiency '
            '  SELECT -1, main.efficiency.region, input_comm, efficiency.tech, '
            'efficiency.vintage, output_comm, efficiency, '
            f'  coalesce(main.lifetime_process.lifetime, main.lifetime_tech.lifetime, '
            f'{default_lifetime}) AS lifetime '
            '   FROM main.efficiency '
            '    LEFT JOIN main.lifetime_process '
            '       ON main.efficiency.tech = lifetime_process.tech '
            '       AND main.efficiency.vintage = lifetime_process.vintage '
            '       AND main.efficiency.region = lifetime_process.region '
            '    LEFT JOIN main.lifetime_tech '
            '       ON main.efficiency.tech = main.lifetime_tech.tech '
            '     AND main.efficiency.region = main.lifetime_tech.region '
            '   JOIN time_period '
            '   ON efficiency.vintage = main.time_period.period '
            "   WHERE flag = 'e'"
        )

        if self.debugging:
            print(query)
        self.cursor.execute(query)
        self.output_con.commit()

        if self.debugging:
            q2 = (
                "SELECT '-1', region, input_comm, tech, vintage, output_comm, efficiency "
                'FROM efficiency '
                '   JOIN time_period '
                '   ON efficiency.vintage = time_period.period '
                "   WHERE flag = 'e'"
            )
            res = self.cursor.execute(q2).fetchall()
            print(list(res))

    def run_evolution_script(
        self,
        idx: MyopicIndex | None,
        last_base_year: int | None,
        last_instance_status: str | None,
        con: sqlite3.Connection | None,
    ) -> None:
        """
        Run the evolution script to update the myopic database before the next iteration.
        """

        if not self.evolution_script:
            logger.warning('Evolving myopic mode selected, but no evolution script provided.')
            return

        # import the script as a module and call the iterate function
        script_path = Path(self.evolution_script).expanduser()
        if not script_path.is_file():
            msg = f'Myopic evolution script not found: {script_path}'
            logger.error(msg)
            raise FileNotFoundError(msg)

        spec = util.spec_from_file_location('evolution_script', script_path)
        if spec is None or spec.loader is None:
            msg = f'Could not load evolution script module spec from: {script_path}'
            logger.error(msg)
            raise RuntimeError(msg)

        evolution_module = util.module_from_spec(spec)
        spec.loader.exec_module(evolution_module)
        iterate = getattr(evolution_module, 'iterate', None)
        if not callable(iterate):
            msg = f'Evolution script must define callable iterate(...): {script_path}'
            logger.error(msg)
            raise AttributeError(msg)

        if self.config and not self.config.silent:
            if self.progress_mapper and idx:
                self.progress_mapper.report(idx, 'evolve')

        iterate(
            idx=idx,
            prev_base_year=last_base_year,
            last_instance_status=last_instance_status,
            db_con=con,
        )

    def update_myopic_efficiency_table(
        self, myopic_index: 'MyopicIndex', prev_base: int | None
    ) -> None:
        """
        This function adds to the myopic_efficiency table in the db with data specific
        to the current MyopicIndex timeframe.  Basically:  prep it for the current iteration.
        :return:
        """
        # Dev Note:  The efficiency table drives the show for the model and is also used
        # internally to validate commodities, techs, etc.  So by making a period-accurate
        # efficiency table, we can bounce our other queries off of it to get accurate
        # data out of the DB, instead of dealing with it model-side

        # We already captured the existing_capacity efficiency values when the table
        # was initialized, so now we need to incrementally:
        # 0.  Clear from base year forward:
        #         REMOVE anything past the current base year that may have been added previously
        # 1.  Correct history from the last iteration:
        #         REMOVE things that were either:
        #           (a) NOT built at all or
        #           (b) were fully retired by the last period prior to this iteration
        #     We will use the NetCapacity to determine this
        #     NOTE:  For techs that retire, this means they won't be seen in the table at all after
        #            this iteration
        # 2.  Add the new stuff that is visible in the current myopic period

        base = myopic_index.base_year
        last_demand_year = myopic_index.last_demand_year
        logger.info(
            'Starting update of myopic_efficiency Table retaining [%s, %s)', prev_base, base
        )

        # 0.  Clear any future things past the base year for housekeeping
        #     ease with steps, depth, etc.  These may have been added if we are stepping less
        #     than the previous solve depth or if backtracking.
        assert self.cursor is not None
        assert self.output_con is not None
        self.cursor.execute(
            'DELETE FROM myopic_efficiency WHERE myopic_efficiency.vintage >= ?', (base,)
        )
        self.output_con.commit()

        # 1.  Clean up stuff not implemented or retired by the last time period in previous step,
        #     exempting unlim_cap techs (of course...who would forget that?)
        last_interval_end, flag = self.cursor.execute(
            'SELECT MAX(period), flag FROM main.time_period WHERE period < ?',
            (myopic_index.base_year,),
        ).fetchone()
        if flag == 'f':  # the prior period should have an output_net_capacity entry
            # Delete anything that doesn't have capacity remaining at the end of last interval
            delete_qry = (
                'DELETE FROM myopic_efficiency '
                'WHERE (SELECT region, tech, vintage) '
                '  NOT IN (SELECT region, tech, vintage FROM output_net_capacity '
                '    WHERE period = ? AND scenario = ? AND ABS(capacity) >= ?) '
                'AND tech not in (SELECT tech FROM main.technology where unlim_cap > 0)'
            )

            scenario_name = self.config.scenario if self.config else None
            if self.debugging:
                debug_query = (
                    'SELECT * FROM myopic_efficiency '
                    'WHERE (SELECT region, tech, vintage) '
                    '  NOT IN (SELECT region, tech, vintage FROM output_net_capacity '
                    '    WHERE period = ? AND scenario = ? AND ABS(capacity) >= ?) '
                    'AND tech not in (SELECT tech FROM Technology where unlim_cap > 0)'
                )
                print('\n\n **** Removing these unused region-tech-vintage combos ****')
                removals = self.cursor.execute(
                    debug_query,
                    (last_interval_end, scenario_name, self.capacity_epsilon),
                ).fetchall()
                for i, removal in enumerate(removals):
                    print(f'{i}. Removing:  {removal}')

            self.cursor.execute(
                delete_qry,
                (last_interval_end, scenario_name, self.capacity_epsilon),
            )
            self.output_con.commit()

        # 2.  Add the new stuff now visible
        # dev note:  the `coalesce()` command is a nested if-else.  The first hit wins, so it is
        default_lifetime = TemoaModel.default_lifetime_tech
        query = (
            'INSERT INTO myopic_efficiency '
            f'SELECT {base}, efficiency.region, input_comm, '
            '      efficiency.tech, efficiency.vintage, output_comm, efficiency, '
            f'     coalesce(main.lifetime_process.lifetime, main.lifetime_tech.lifetime, '
            f'{default_lifetime}) AS lifetime '
            ' FROM main.efficiency '
            '    LEFT JOIN main.lifetime_process '
            '       ON main.efficiency.tech = lifetime_process.tech '
            '       AND main.efficiency.vintage = lifetime_process.vintage '
            '       AND main.efficiency.region = lifetime_process.region '
            '    LEFT JOIN main.lifetime_tech '
            '       ON main.efficiency.tech = main.lifetime_tech.tech '
            '     AND main.efficiency.region = main.lifetime_tech.region '
            f'  WHERE efficiency.vintage >= {base}'
            f'  AND efficiency.vintage <= {last_demand_year}'
        )
        if self.debugging:
            # note:  the debug query below omits the lifetime computation for brevity, but is very
            # useful without...
            raw = self.cursor.execute(
                f'SELECT {base}, region, input_comm, tech, vintage, output_comm, efficiency '
                'FROM efficiency '
                f'  WHERE efficiency.vintage >= {base}'
                f'  AND efficiency.vintage <= {last_demand_year}'
            ).fetchall()
            print('\n\n **** adding to myopic_efficiency table from newly visible techs ****')
            for idx, t in enumerate(raw):
                print(idx, t)
            print()
        self.cursor.execute(query)
        self.output_con.commit()  # MUST commit here to push the INSERTs

    def characterize_run(self, future_periods: list[int] | None = None) -> None:
        """
        inspect the db and create the MyopicIndex items
        :param future_periods: list of future period labels (years), normally None. (for test)
        :return:
        """
        if not future_periods:
            assert self.cursor is not None
            rows = self.cursor.execute(
                "SELECT period FROM main.time_period WHERE flag = 'f'"
            ).fetchall()
            future_periods = sorted(row[0] for row in rows)

        # set up the progress mapper
        self.progress_mapper = MyopicProgressMapper(future_periods)
        if self.config and not self.config.silent:
            self.progress_mapper.draw_header()

        # check that we have enough periods to do myopic run
        if self.view_depth is None:
            raise RuntimeError('view_depth not initialized')
        if len(future_periods) < self.view_depth + 1:
            msg = (
                'Not enough future periods for view depth. '
                f'Need {self.view_depth + 1} including end period. Got {len(future_periods)}.'
            )
            logger.error(msg)
            raise RuntimeError(msg)
        self.optimization_periods = future_periods.copy()
        if self.step_size is None:
            raise RuntimeError('step_size not initialized')
        last_base_year = ((len(future_periods) - 2) // self.step_size) * self.step_size
        base_years = list(range(0, last_base_year + 1, self.step_size))
        if not self.evolving:
            # Remove redundant iterations near end of horizon if not evolving
            catch_pe = [i for i in base_years if i + self.view_depth >= len(future_periods) - 1]
            if len(catch_pe) > 1:
                # keep only one iteration that captures the end of the horizon
                base_years = base_years[: -len(catch_pe) + 1]
        for n, idx in enumerate(base_years):
            depth = min(self.view_depth, len(future_periods) - idx - 1)
            if idx == base_years[-1]:
                # last period, record the rest
                step = depth
            else:
                # record to next base year
                step = base_years[n + 1] - idx
            if depth < 1:
                msg = (
                    'Calculated MyopicIndex with non-positive depth. '
                    'This should never happen. Code error likely. '
                    f'idx: {idx}, step: {step}, depth: {depth}, future_periods: {future_periods}'
                )
                logger.error(msg)
                raise RuntimeError(msg)
            myopic_idx = MyopicIndex(
                base_year=future_periods[idx],
                step_year=future_periods[idx + step],
                last_demand_year=future_periods[idx + depth - 1],
                last_year=future_periods[idx + depth],
            )
            self.instance_queue.appendleft(
                myopic_idx
            )  # Add to left, we will pop right, so FIFO for these
            logger.debug('Added myopic index %s', myopic_idx)
        logger.info('myopic run is divided into %d instances', len(self.instance_queue))

    def execute_script(self, script_file: Path) -> None:
        """
        A utility to execute a sql script on the current db connection
        :return:
        """
        with open(script_file) as table_script:
            sql_commands = table_script.read()
        logger.debug('Executing sql from file: %s on connection: %s', script_file, self.output_con)
        assert self.cursor is not None
        assert self.output_con is not None
        self.cursor.executescript(sql_commands)
        self.output_con.commit()

    def clear_old_results(self) -> None:
        """
        Clear old results from tables
        :return:
        """
        assert self.cursor is not None
        assert self.output_con is not None
        scenario_name = self.config.scenario if self.config else None
        logger.debug('Deleting old results for scenario name %s', scenario_name)
        for table in self.tables_with_scenario_reference:
            try:
                self.cursor.execute(
                    f'DELETE FROM {table} WHERE scenario = ? OR scenario like ?',
                    (scenario_name, f'{scenario_name}-%'),
                )
            except sqlite3.OperationalError as e:
                if table in self.tables_that_may_be_missing and str(e) == f'no such table: {table}':
                    continue
                sys.stderr.write(f'Could not clear scenario from table {table}.\n')
                raise sqlite3.OperationalError from e
        for table in self.tables_without_scenario_reference:
            try:
                self.cursor.execute(f'DELETE FROM {table} WHERE 1')
            except sqlite3.OperationalError as e:
                sys.stderr.write(f'Failed to clear table {table}.\n')
                raise sqlite3.OperationalError from e
        self.output_con.commit()

    def cleanup_outputs_by_period(self, base_year: int) -> None:
        assert self.output_con is not None
        assert self.cursor is not None
        assert self.progress_mapper is not None
        assert self.config is not None
        self.progress_mapper.report(
            MyopicIndex(base_year, 0, 0, 0), 'check'
        )  # reusing 'check' for lack of a better 'cleanup' status
        self.output_con.execute(
            f'DELETE FROM output_objective WHERE scenario == "{self.config.scenario}"'
        )
        self.output_con.commit()

    def clear_results_after(self, period: int) -> None:
        """
        clear the results tables for the periods on/after the period specified
        :param period: the starting period to clear
        :return:
        """
        if self.optimization_periods is None:
            raise RuntimeError('Optimization periods not initialized')
        if period not in self.optimization_periods:
            logger.error(
                'Tried to clear period results for %s that is not in %s',
                period,
                self.optimization_periods,
            )
            raise ValueError(f'Trying to clear a year {period} that is not in the optimize periods')
        logger.debug('Clearing periods %s+ from output tables', period)
        self.period_costs = {p: costs for p, costs in self.period_costs.items() if p < period}

        assert self.cursor is not None
        assert self.output_con is not None
        for table in self.tables_with_period:
            scenario_name = self.config.scenario if self.config else None
            try:
                self.cursor.execute(
                    f'DELETE FROM {table} WHERE period >= (?) and scenario = (?)',
                    (period, scenario_name),
                )
            except sqlite3.OperationalError as e:
                if table in self.tables_that_may_be_missing and str(e) == f'no such table: {table}':
                    continue
                sys.stderr.write(f'Failed to clear periods from table {table}.\n')
                raise sqlite3.OperationalError from e

        # special case... new capacity has vintage only...
        scenario_name = self.config.scenario if self.config else None
        self.cursor.execute(
            'DELETE FROM main.output_built_capacity WHERE '
            'main.output_built_capacity.vintage >= (?) AND scenario = (?)',
            (period, scenario_name),
        )
        self.output_con.commit()

    def report_total_demand(self, mi: MyopicIndex) -> None:
        assert self.output_con is not None
        assert self.cursor is not None
        self.cursor.execute("SELECT SUM(demand) FROM output_demand WHERE scenario='original'")
        self.output_con.commit()

    def write_myopic_efficiency(self, mi: MyopicIndex, status: str) -> None:
        assert self.output_con is not None
        assert self.cursor is not None
        self.cursor.execute(
            'SELECT COUNT(*) FROM myopic_efficiency WHERE base_year=? AND step_year=?',
            (mi.base_year, mi.step_year),
        )
        if self.cursor.fetchone()[0] == 0:
            self.cursor.execute(
                'INSERT INTO myopic_efficiency '
                '(base_year, step_year, last_demand_year, last_year, status) '
                'VALUES (?, ?, ?, ?, ?)',
                (mi.base_year, mi.step_year, mi.last_demand_year, mi.last_year, status),
            )
        else:
            self.cursor.execute(
                'UPDATE myopic_efficiency SET status=? WHERE base_year=? AND step_year=?',
                (status, mi.base_year, mi.step_year),
            )
        self.output_con.commit()

    def report_cumulative_capacity(self, mi: MyopicIndex) -> None:
        assert self.output_con is not None
        assert self.cursor is not None
        self.cursor.execute("SELECT SUM(capacity) FROM output_capacity WHERE scenario='original'")
        self.output_con.commit()

    def __del__(self) -> None:
        """ensure the connection is closed when destructor is called."""
        if (
            hasattr(self, 'output_con') and self.output_con is not None
        ):  # it may not be constructed yet...
            self.output_con.close()
