"""
Performs top-level control over an MGA model run
"""

from __future__ import annotations

import dataclasses
import logging
import pickle
import queue
import sqlite3
import time
from datetime import datetime
from importlib import resources
from logging import getLogger
from queue import Empty
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from multiprocessing import Queue
    from multiprocessing.process import BaseProcess

    from pyomo.contrib.solver.common.results import Results
    from pyomo.dataportal import DataPortal

    from temoa.core.config import TemoaConfig
    from temoa.core.model import TemoaModel
    from temoa.extensions.modeling_to_generate_alternatives.vector_manager import VectorManager


import pyomo.environ as pyo
from pyomo.opt import check_optimal_termination

from temoa._internal.result_poller import PolledResults, ResultPoller
from temoa._internal.run_actions import build_instance
from temoa._internal.table_writer import TableWriter
from temoa.components.costs import total_cost_rule
from temoa.core.solver_spec import (
    mode_solver_options,
    read_options_file,
    redact_solver_options,
    resolve_num_workers,
    resolve_solver_options,
)
from temoa.data_io.hybrid_loader import HybridLoader
from temoa.extensions.modeling_to_generate_alternatives.manager_factory import get_manager
from temoa.extensions.modeling_to_generate_alternatives.mga_constants import MgaAxis, MgaWeighting
from temoa.extensions.modeling_to_generate_alternatives.tech_activity_vector_manager import (
    hull_point,
)
from temoa.extensions.modeling_to_generate_alternatives.worker import (
    SOLVE_FAILED,
    WORKER_CONTEXT,
    ObjectiveJob,
    Worker,
)
from temoa.model_checking.pricing_check import price_checker

logger = getLogger(__name__)

solver_options_path = (
    resources.files('temoa.extensions.modeling_to_generate_alternatives')
    / 'MGA_solver_options.toml'
)


@dataclasses.dataclass(frozen=True)
class MgaResult:
    """What a worker sends back for a solved alternative, instead of the model"""

    name: str
    hull_point: list[float]
    results: PolledResults


class MgaResultExtractor:
    """Takes the hull point and the results out of a solved alternative, in the worker"""

    def __init__(
        self, poller: ResultPoller, hull_terms: list[list[tuple[str, Any, float]]]
    ) -> None:
        self.poller = poller
        self.hull_terms = hull_terms

    def extract(self, model: TemoaModel) -> MgaResult:
        return MgaResult(
            name=model.name,
            hull_point=hull_point(model, self.hull_terms),
            results=self.poller.poll(model),
        )


class MgaSequencer:
    con: sqlite3.Connection
    config: TemoaConfig
    opt: Any
    worker_solver_options: dict[str, Any]
    internal_stop: bool
    mga_axis: MgaAxis
    mga_weighting: MgaWeighting
    num_workers: int
    iteration_limit: int
    time_limit_hrs: float
    cost_epsilon: float
    solve_count: int
    alternatives_recorded: int
    seen_instance_indices: set[int]
    orig_label: str
    writer: TableWriter
    verbose: bool

    def __init__(self, config: TemoaConfig):
        # PRELIMINARIES...
        # let's start with the assumption that input db = output db...  this may change?
        if not config.input_database == config.output_database:
            raise NotImplementedError('MGA assumes input and output databases are same')
        self.con = sqlite3.connect(config.input_database)
        if not config.source_trace:
            logger.warning(
                'Performing MGA runs without source trace.  '
                'Recommend selecting source trace in config file.'
            )
        if config.save_lp_file:
            logger.warning('Saving LP file is disabled during MGA runs.')
            config.save_lp_file = False
        if config.save_duals:
            logger.warning('Saving duals is disabled during MGA runs.')
            config.save_duals = False
        if config.save_excel:
            logger.warning('Saving excel is disabled during MGA runs.')
            config.save_excel = False
        self.config = config

        # read in the options
        all_options = read_options_file(solver_options_path)
        s_options = all_options.get(self.config.solver_name, {})
        mga_inputs = self.config.mga_inputs or {}

        # get handle on solver instance.  The base solve only receives the user's
        # [solver.options] (no Temoa defaults, no worker options) to get a more precise base cost
        self.opt = pyo.SolverFactory(self.config.solver_name)
        for option, option_value in resolve_solver_options(
            self.config.solver, include_defaults=False
        ).items():
            self.opt.options[option] = option_value
        self.worker_solver_options = resolve_solver_options(
            self.config.solver,
            mode_solver_options(mga_inputs, 'MGA'),
            fallback_options=s_options,
        )
        logger.info(
            'Using worker solver options: %s', redact_solver_options(self.worker_solver_options)
        )

        # some defaults, etc.
        self.internal_stop = False
        axis_label = str(mga_inputs.get('axis', '')).upper()
        try:
            self.mga_axis = MgaAxis[axis_label]
            logger.info('MGA axis is set to %s.', self.mga_axis.name)
        except KeyError:
            logger.warning('No/bad MGA Axis specified.  Using default: Activity by Tech Category')
            self.mga_axis = MgaAxis.TECH_CATEGORY_ACTIVITY
        weighting_label = str(mga_inputs.get('weighting', '')).upper()
        try:
            self.mga_weighting = MgaWeighting[weighting_label]
            logger.info('MGA weighting set to %s', self.mga_weighting.name)
        except KeyError:
            logger.warning('No/bad MGA Weighting specified.  Using default: Hull Expansion')
            self.mga_weighting = MgaWeighting.HULL_EXPANSION
        self.num_workers = resolve_num_workers(mga_inputs, all_options, 'MGA')
        logger.info('MGA workers are set to %s', self.num_workers)
        self.iteration_limit = int(cast('str | int', mga_inputs.get('iteration_limit', 20)))
        if self.iteration_limit < 0:
            raise ValueError('MGA iteration_limit must be non-negative')
        logger.info('Set MGA iteration limit to: %d', self.iteration_limit)
        self.time_limit_hrs = float(cast('str | float', mga_inputs.get('time_limit_hrs', 12)))
        logger.info('Set MGA time limit hours to: %0.1f', self.time_limit_hrs)
        self.cost_epsilon = float(cast('str | float', mga_inputs.get('cost_epsilon', 0.05)))
        logger.info('Set MGA cost (relaxation) epsilon to: %0.3f', self.cost_epsilon)

        # internal records
        self.solve_count = 0
        self.alternatives_recorded = 0
        self.seen_instance_indices = set()
        self.orig_label = self.config.scenario

        # output handling
        self.writer = TableWriter(self.config)
        self.writer.clear_scenario()
        self.verbose = False  # for troubleshooting

        logger.info(
            'Initialized MGA sequencer with MGA Axis %s and weighting %s',
            self.mga_axis.name,
            self.mga_weighting.name,
        )

    def start(self) -> None:
        """Run the sequencer"""
        # ==== basic sequence ====
        # 1. Load the model data, which may involve filtering it down if source tracing
        # 2. Solve the base model (using persistent solver...maybe)
        # 3. Adjust the model
        # 4. Instantiate a Manager to pull in more instances
        # 5. Start the re-solve loop

        start_time = datetime.now()

        # 1. Load data
        hybrid_loader = HybridLoader(db_connection=self.con, config=self.config)
        data_portal: DataPortal = hybrid_loader.load_data_portal(myopic_index=None)
        instance: TemoaModel = build_instance(
            loaded_portal=data_portal,
            model_name=self.config.scenario,
            silent=self.config.silent,
            extensions=self.config.extensions,
        )
        if self.config.price_check:
            good_prices = price_checker(instance)
            if not good_prices and not self.config.silent:
                print('Warning:  Cost anomalies discovered.  Check log file for details.')
        # tag the instance by name, so we can sort out the multiple results...
        instance.name = '-'.join((self.config.scenario, '0'))

        # 2. Base solve
        tic = datetime.now()
        #   ============ First Solve ============
        #  Note:  We *exclude* the worker_solver_options here to get a more precise base cost
        res: Results = self.opt.solve(instance)
        toc = datetime.now()
        elapsed = toc - tic
        self.solve_count += 1
        logger.info('Initial solve time: %0.4f', elapsed.total_seconds())
        status = res.solver.termination_condition
        logger.debug('Termination condition: %s', status.name)
        if not check_optimal_termination(res):
            logger.error('The baseline MGA solve failed.  Terminating run.')
            raise RuntimeError('Baseline MGA solve failed.  Terminating run.')

        # record the 0-solve in all tables
        self.writer.write_results(
            instance, save_storage_levels=self.config.save_storage_levels, iteration=0
        )
        self.writer.make_summary_flow_table()  # make the flow summary table, if it doesn't exist
        self.writer.write_summary_flow(instance, iteration=0)

        # 3a. Capture cost and make it a constraint
        tot_cost = pyo.value(instance.total_cost)
        logger.info('Completed initial solve with choice score:  %0.2f', tot_cost)
        logger.info('Relaxing choice score by fraction:  %0.3f', self.cost_epsilon)
        # Retain the choice-score cap, including the hurdle and extension costs.
        cost_expression = total_cost_rule(instance)
        instance.cost_cap = pyo.Constraint(
            expr=cost_expression <= (1 + self.cost_epsilon) * tot_cost
        )

        # 3b. remove the old objective and prep for iterative solving
        instance.del_component(instance.total_cost)

        # 4.  Instantiate the vector manager
        vector_manager: VectorManager = get_manager(
            axis=self.mga_axis,
            model=instance,
            weighting=self.mga_weighting,
            con=self.con,
            optimal_cost=tot_cost,
            cost_relaxation=self.cost_epsilon,
            config=self.config,
        )

        # 5.  Set up the Workers
        num_workers = self.num_workers
        work_queue: Queue[Any] = WORKER_CONTEXT.Queue(
            1
        )  # restrict the queue to hold just 1 models in it max
        result_queue: Queue[Any] = WORKER_CONTEXT.Queue(
            num_workers + 1
        )  # must be able to hold a shutdown signal from all workers at once!
        log_queue: Queue[Any] = WORKER_CONTEXT.Queue(50)
        # make workers
        workers: list[BaseProcess] = []
        # construct path for the solver logs
        s_path = self.config.output_path / 'solver_logs'
        if not s_path.exists():
            s_path.mkdir()
        result_extractor = self.result_extractor(vector_manager)
        base_model = pickle.dumps(vector_manager.base_model)
        objective_terms = vector_manager.objective_terms()
        for _ in range(num_workers):
            w = Worker(
                model_queue=work_queue,
                results_queue=result_queue,
                log_root_name=__name__,
                log_queue=log_queue,
                log_level=logging.INFO,
                solver_name=self.config.solver_name,
                solver_options=self.worker_solver_options,
                solver_log_path=s_path,
                result_extractor=result_extractor,
                base_model=base_model,
                objective_terms=objective_terms,
            )
            w.start()
            workers.append(w)
        # workers now running and waiting for jobs...

        # 6.  Start the iterative solve process and let the manager run the show
        instance_generator = vector_manager.model_generator()
        outstanding = 0
        next_instance: ObjectiveJob | None = None
        if self.iteration_limit == 0:
            self.internal_stop = True
        while not vector_manager.expired and not self.internal_stop:
            if self.alternatives_recorded + outstanding < self.iteration_limit:
                if next_instance is None:
                    next_instance = next(instance_generator)
                if next_instance is None:
                    if outstanding == 0:
                        logger.info('Starting shutdown process: no new search direction left')
                        self.internal_stop = True
                else:
                    try:
                        work_queue.put(next_instance, block=False)  # put a log on the fire, if room
                        logger.info('Putting an instance in the work queue')
                        outstanding += 1
                        next_instance = None
                    except queue.Full:
                        # print('work queue is full')
                        pass
            # see if there is a result ready to pick up, if not, pass
            try:
                next_result = result_queue.get_nowait()
            except Empty:
                next_result = None
                # print('no result')
            if next_result is not None:
                outstanding -= 1
                self.handle_worker_result(next_result, vector_manager)
                if self.alternatives_recorded >= self.iteration_limit:
                    logger.info('Starting shutdown process based on MGA iteration limit')
                    self.internal_stop = True
            # pull anything from the logging queue and log it...
            while True:
                try:
                    record = log_queue.get_nowait()
                    process_logger = getLogger(record.name)
                    process_logger.handle(record)
                except Empty:
                    break
            time.sleep(0.1)  # prevent hyperactivity...

            # test for over time limit
            elapsed = datetime.now() - start_time
            if elapsed.total_seconds() / 3600 > self.time_limit_hrs:
                logger.info('Starting shutdown process based on MGA time limit')
                self.internal_stop = True

        # 7. Shut down the workers and then the logging queue
        if self.verbose:
            print('shutting it down')
        shutdown_signals = len(workers)

        # 7b.  Keep pulling results from the queue to empty it out
        empty = 0
        while True:
            if shutdown_signals:
                try:
                    work_queue.put_nowait('ZEBRA')  # shutdown signal
                    shutdown_signals -= 1
                    if self.verbose:
                        print('shutdown sent')
                except queue.Full:
                    pass
            try:
                next_result = result_queue.get_nowait()
                if next_result == 'COYOTE':  # shutdown signal
                    empty += 1
            except Empty:
                next_result = None
            if next_result is not None and next_result != 'COYOTE':
                logger.debug('bagged a result post-shutdown')
                self.handle_worker_result(next_result, vector_manager)
            while True:
                try:
                    record = log_queue.get_nowait()
                    process_logger = getLogger(record.name)
                    process_logger.handle(record)
                except Empty:
                    break
            if empty == num_workers:
                break

        logger.info(
            'MGA recorded %d alternative solutions (iteration limit: %d)',
            self.alternatives_recorded,
            self.iteration_limit,
        )

        for proc_join in workers:
            proc_join.join()
            logger.debug('worker wrapped up...')

        log_queue.close()
        log_queue.join_thread()
        if self.verbose:
            print('log queue closed')
        work_queue.close()
        work_queue.join_thread()
        if self.verbose:
            print('work queue joined')
        result_queue.close()
        result_queue.join_thread()
        if self.verbose:
            print('result queue joined')

        # 8. Wrap it up
        vector_manager.finalize_tracker()

    def solve_instance(self, instance: TemoaModel) -> bool:
        tic = datetime.now()
        res = self.opt.solve(instance)
        toc = datetime.now()
        elapsed = toc - tic
        status = res['Solver'].termination_condition
        logger.info(
            'Solve #%d time: %0.4f.  Status: %s',
            self.solve_count,
            elapsed.total_seconds(),
            status.name,
        )
        return (
            status == pyo.TerminationCondition.optimal
            or str(status) == 'convergenceCriteriaSatisfied'
        )

    def result_extractor(self, vector_manager: VectorManager) -> MgaResultExtractor:
        return MgaResultExtractor(
            ResultPoller(self.config, costs_and_emissions=False),
            vector_manager.hull_point_terms(),
        )

    def handle_worker_result(self, result: MgaResult | str, vector_manager: VectorManager) -> None:
        if isinstance(result, str):
            if result == SOLVE_FAILED:
                logger.warning('A worker reported a failed solve.  No results recorded for it.')
            else:
                logger.error('Unrecognized signal in the MGA results queue: %s', result)
            return
        vector_manager.add_hull_point(result.hull_point)
        self.process_solve_results(result)
        self.alternatives_recorded += 1
        self.solve_count += 1
        logger.info('Solve count: %d', self.solve_count)
        if self.verbose or not self.config.silent:
            print(f'MGA Solve count: {self.solve_count}')

    def process_solve_results(self, result: MgaResult) -> None:
        """write the results as required"""
        # get the instance number from the model name, if provided
        if '-' not in result.name:
            raise ValueError(
                'Instance name does not appear to contain a -idx value.  The manager should be '
                'tagging/updating this'
            )
        idx = int(result.name.split('-')[-1])
        if idx in self.seen_instance_indices:
            raise ValueError('Instance index already seen.  Likely coding error')
        self.seen_instance_indices.add(idx)
        self.writer.write_polled_capacity(result.results, iteration=idx)
        self.writer._insert_summary_flow_results(result.results.flows, iteration=idx)
        self.writer.write_polled_optional(result.results, iteration=idx)

    def __del__(self) -> None:
        if hasattr(self, 'con') and self.con is not None:
            try:
                self.con.close()
            except Exception:
                pass
