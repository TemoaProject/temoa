"""
Class to contain Workers that execute solves in separate processes
"""

from __future__ import annotations

import dataclasses
import logging.handlers
import multiprocessing
import pickle
from datetime import datetime
from logging import getLogger
from multiprocessing import Queue
from multiprocessing.context import SpawnProcess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np
from pyomo.core import Objective, quicksum
from pyomo.opt import SolverFactory, SolverResults, check_optimal_termination

if TYPE_CHECKING:
    from collections.abc import Sequence

    from temoa.core.model import TemoaModel

verbose = False  # for T/S or monitoring...

# Workers always start as new processes, as on Windows and macOS: forked (Linux before Python 3.14),
# they inherit the state of the solvers already run by the main process, such as HiGHS threads.
WORKER_CONTEXT = multiprocessing.get_context('spawn')


SOLVE_FAILED = 'SOLVE_FAILED'


@dataclasses.dataclass(frozen=True)
class ObjectiveJob:
    """A model to solve: the objective coefficients of the terms of the worker's base model"""

    name: str
    coefficients: np.ndarray


def set_objective(model: Any, variables: Sequence[Any], coefficients: np.ndarray) -> None:
    """Replace the objective of the model by the sum of coefficients x variables"""
    if model.component('obj') is not None:
        model.del_component('obj')
    model.obj = Objective(
        expr=quicksum(c * v for v, c in zip(variables, coefficients, strict=True) if c != 0)
    )


class ResultExtractor(Protocol):
    """Takes what a run mode needs out of a solved model, in the worker"""

    def extract(self, model: TemoaModel) -> Any: ...


class Worker(SpawnProcess):
    worker_idx: int = 1
    worker_number: int
    model_queue: Queue[Any]
    results_queue: Queue[Any]
    log_queue: Queue[logging.LogRecord]
    solver_name: str
    solver_options: dict[str, Any]
    solver_log_path: Path | None
    result_extractor: ResultExtractor | None
    _extractor_to_send: ResultExtractor | None
    opt: Any
    log_root_name: str
    log_level: int
    solve_count: int

    def __init__(
        self,
        model_queue: Queue[Any],
        results_queue: Queue[Any],
        log_root_name: str,
        log_queue: Queue[logging.LogRecord],
        log_level: int = logging.INFO,
        solver_name: str = 'appsi_highs',
        solver_options: dict[str, Any] | None = None,
        solver_log_path: Path | None = None,
        result_extractor: ResultExtractor | None = None,
        base_model: bytes | None = None,
        objective_terms: Sequence[tuple[str, Any, float]] | None = None,
    ):
        super().__init__(daemon=True)
        self.worker_number = Worker.worker_idx
        Worker.worker_idx += 1
        self.model_queue = model_queue
        self.results_queue = results_queue
        self.log_queue = log_queue
        self.solver_name = solver_name
        self.solver_options = solver_options or {}
        self.solver_log_path = solver_log_path
        # sent through a queue after the process starts, as it can be too large for the pipe that
        # carries the pickled process: writing it would wait for the new process to start
        self.result_extractor = None
        self._extractor_to_send = result_extractor
        self._extractor_queue: Queue[Any] | None = (
            WORKER_CONTEXT.Queue(1) if result_extractor else None
        )
        # the model that ObjectiveJobs are solved on (pickled once, sent the same way)
        self.base_model: Any = None
        self.objective_variables: list[Any] = []
        self.objective_weights: Any = None
        self._base_to_send = (base_model, objective_terms) if base_model is not None else None
        self._base_queue: Queue[Any] | None = (
            WORKER_CONTEXT.Queue(1) if base_model is not None else None
        )
        self.opt = None  # Initialize in run()

        self.log_root_name = log_root_name
        self.log_level = log_level
        self.solve_count = 0

    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        state['_extractor_to_send'] = None
        state['_base_to_send'] = None
        return state

    def start(self) -> None:
        super().start()
        if self._extractor_queue is not None:
            self._extractor_queue.put(self._extractor_to_send)
        if self._base_queue is not None:
            self._base_queue.put(self._base_to_send)

    def run(self) -> None:
        logger: logging.Logger = getLogger(
            '.'.join((self.log_root_name, 'worker', str(self.worker_number)))
        )
        logger.propagate = False  # prevent duplicate logs
        # add a handler that pushes to the queue
        handler = logging.handlers.QueueHandler(self.log_queue)
        logger.setLevel(self.log_level)
        logger.addHandler(handler)
        logger.info('Worker %d spun up', self.worker_number)
        if self._extractor_queue is not None:
            self.result_extractor = self._extractor_queue.get()
        if self._base_queue is not None:
            base_bytes, terms = self._base_queue.get()
            self.base_model = pickle.loads(base_bytes)
            self.objective_variables = [
                self.base_model.find_component(name)[idx] for name, idx, _ in terms or ()
            ]
            self.objective_weights = np.array([weight for _, _, weight in terms or ()])

        # Initialize the solver here  in the child process to avoid pickling issues
        # Note: We do not set the options here because appsi_highs does not accept options in
        # __init__. We can set them later via self.opt.options
        self.opt = SolverFactory(self.solver_name)

        # update the solver options to pass in a log location
        while True:
            if self.solver_log_path:
                # add the solver log path to options, if one is provided
                log_location = Path(
                    self.solver_log_path,
                    f'solver_log_{str(self.worker_number)}_{self.solve_count}.log',
                )
                log_location_str = str(log_location)
                match self.solver_name:
                    case 'gurobi':
                        self.solver_options.update({'LogFile': log_location_str})
                    # case 'appsi_highs':
                    #     self.solver_options.update({'log_file': log_location})
                    case _:
                        pass

            self.opt.options = self.solver_options

            model: Any = self.model_queue.get()
            if isinstance(model, ObjectiveJob):
                job = model
                model = self.base_model
                set_objective(
                    model, self.objective_variables, job.coefficients * self.objective_weights
                )
                model.name = job.name
            elif model == 'ZEBRA':  # shutdown signal
                if verbose:
                    print(f'worker {self.worker_number} got shutdown signal')
                logger.info('Worker %d received shutdown signal', self.worker_number)
                self.results_queue.put('COYOTE')
                break
            tic = datetime.now()
            try:
                self.solve_count += 1
                solve_res: SolverResults | None = self.opt.solve(model)

            except Exception as e:
                if verbose:
                    print('bad solve')
                logger.warning(
                    'Worker %d failed to solve model: %s... skipping.  Exception: %s',
                    self.worker_number,
                    model.name,
                    e,
                )
                solve_res = None
            toc = datetime.now()

            # guard against a bad "res" object...
            good_solve = False
            try:
                good_solve = check_optimal_termination(solve_res)
                if good_solve:
                    result = self.extract(model, logger)
                    if result is not None:
                        self.results_queue.put(result)
                    logger.info(
                        'Worker %d solved a model in %0.2f minutes',
                        self.worker_number,
                        (toc - tic).total_seconds() / 60,
                    )
                    if verbose:
                        print(f'Worker {self.worker_number} completed a successful solve')
                else:
                    if solve_res is not None:
                        status = solve_res['Solver'].termination_condition
                        logger.info(
                            'Worker %d did not solve.  Results status: %s',
                            self.worker_number,
                            status,
                        )
            except AttributeError:
                pass
            if not good_solve:
                self.results_queue.put(SOLVE_FAILED)

    def extract(self, model: TemoaModel, logger: logging.Logger) -> Any:
        """The solved model, or the results its extractor takes from it"""
        if self.result_extractor is None:
            return model
        try:
            return self.result_extractor.extract(model)
        except Exception as e:
            logger.warning(
                'Worker %d failed to extract the results of model %s: %s',
                self.worker_number,
                model.name,
                e,
            )
            return SOLVE_FAILED
