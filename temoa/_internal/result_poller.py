"""
Polls the results of solved models, so that worker processes can send back only the results
"""

from __future__ import annotations

from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING, Any

from pyomo.core import value
from pyomo.opt import SolverResults

from temoa._internal.exchange_tech_cost_ledger import CostType
from temoa._internal.output_thresholds import resolve_output_threshold
from temoa._internal.table_data_puller import (
    CONSTRUCTION_INPUT,
    EI,
    END_OF_LIFE_OUTPUT,
    FI,
    UC_STARTUP_INPUT,
    CapData,
    FlowType,
    poll_capacity_results,
    poll_cost_results,
    poll_emissions,
    poll_flow_results,
    poll_storage_level_results,
)

if TYPE_CHECKING:
    from collections.abc import Container

    from temoa.core.config import TemoaConfig
    from temoa.core.model import TemoaModel
    from temoa.types.core_types import Period, Region, Technology, Vintage

logger = getLogger(__name__)

CostEntries = dict[tuple['Region', 'Period', 'Technology', 'Vintage'], dict[CostType, float]]


@dataclass(frozen=True)
class PolledResults:
    """The results of a solved model, polled as the TableWriter polls them"""

    capacity: CapData
    emission_costs: CostEntries
    emission_flows: dict[EI, float]
    regular_costs: CostEntries
    exchange_costs: CostEntries
    flows: dict[FI, dict[FlowType, float]]
    unit_commitment: dict[Any, tuple[float, float, float]] | None = None
    storage_levels: dict[Any, float] | None = None
    duals: dict[str, float] | None = None


class ResultPoller:
    """
    Polls the results of solved models with the output thresholds of the config, for
    TableWriter.write_polled_results.  It is sent to the workers, so it keeps only the settings it
    needs and not the config.
    """

    def __init__(
        self,
        config: TemoaConfig,
        check_balance: bool = False,
        costs_and_emissions: bool = True,
    ) -> None:
        """
        Args:
            config: The config of the run.
            check_balance: Whether to log the flows that are not balanced.
            costs_and_emissions: Whether to poll costs and emissions, which are left empty if not.
        """
        self.capacity_threshold = resolve_output_threshold(config, 'capacity')
        self.activity_threshold = resolve_output_threshold(config, 'activity')
        self.emission_threshold = resolve_output_threshold(config, 'emission')
        self.cost_threshold = resolve_output_threshold(config, 'cost')
        self.flows_indexing = config.flows_indexing
        self.save_storage_levels = config.save_storage_levels
        self.save_duals = config.save_duals
        self.check_balance = check_balance
        self.costs_and_emissions = costs_and_emissions

    def poll(self, model: TemoaModel) -> PolledResults:
        """The results of a solved model"""
        emission_costs: CostEntries = {}
        emission_flows: dict[EI, float] = {}
        regular_costs: CostEntries = {}
        exchange_costs: CostEntries = {}
        if self.costs_and_emissions:
            emission_costs, emission_flows = poll_emissions(
                model=model, p_0=None, epsilon=self.emission_threshold
            )
            regular_costs, exchange_costs = poll_cost_results(
                model, value(min(model.time_optimize)), self.cost_threshold
            )
        flows = poll_flow_results(
            model, self.activity_threshold, flows_indexing=self.flows_indexing
        )
        if self.check_balance:
            check_flow_balance(flows, model.tech_storage)
        unit_commitment = None
        if 'unit_commitment' in model.enabled_extensions:
            import temoa.extensions.unit_commitment.core.data_puller as uc_puller

            unit_commitment = uc_puller.poll_commitment_results(model)
        duals = None
        if self.save_duals:
            results = SolverResults()
            model.solutions.store_to(results)
            duals = dual_values(results)
        return PolledResults(
            capacity=poll_capacity_results(model=model, epsilon=self.capacity_threshold),
            emission_costs=emission_costs,
            emission_flows=emission_flows,
            regular_costs=regular_costs,
            exchange_costs=exchange_costs,
            flows=flows,
            unit_commitment=unit_commitment,
            storage_levels=poll_storage_level_results(model=model)
            if self.save_storage_levels
            else None,
            duals=duals,
        )


def dual_values(results: SolverResults) -> dict[str, float]:
    """The duals of the constraints, by constraint name, from solver results that hold them"""
    return {name: data['Dual'] for name, data in results['Solution'].Constraint.items()}


def check_flow_balance(flows: dict[FI, dict[FlowType, float]], storage: Container[Any]) -> bool:
    """Sanity check to ensure that the flow tables are balanced."""
    all_good = True

    for fi, flow_vals in flows.items():
        if fi.t in storage:
            continue
        if fi.i in (None, END_OF_LIFE_OUTPUT) or fi.o in (
            None,
            CONSTRUCTION_INPUT,
            UC_STARTUP_INPUT,
        ):
            continue

        fin = flow_vals.get(FlowType.IN, 0)
        fout = flow_vals.get(FlowType.OUT, 0)
        flost = flow_vals.get(FlowType.LOST, 0)
        fflex = flow_vals.get(FlowType.FLEX, 0)

        delta = fin - fout - flost - fflex

        # Check logic
        if fin != 0:
            if abs(delta / fin) > 0.02:
                all_good = False
                logger.warning('Flow imbalance > 2%% for %s: delta=%.2f', fi, delta)
        elif abs(delta) > 0.02:
            all_good = False
            logger.warning('Flow imbalance (zero input) for %s: delta=%.2f', fi, delta)

    return all_good
