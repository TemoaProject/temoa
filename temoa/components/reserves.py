# temoa/components/reserves.py
"""
Defines the reserve margin components of the Temoa model.

This module is responsible for ensuring the energy system maintains a sufficient
planning reserve margin to ensure reliability. It supports both a 'static'
(based on installed capacity) and a 'dynamic' (based on available generation
in a time slice) formulation for calculating available reserves.
"""

from __future__ import annotations

from logging import getLogger
from typing import TYPE_CHECKING

from pyomo.environ import Constraint, Expression, quicksum, value

from .utils import available_output_base, get_variable_efficiency

if TYPE_CHECKING:
    from temoa.core.model import TemoaModel
    from temoa.types import ExprLike
    from temoa.types.core_types import Period, Region, Season, TimeOfDay

logger = getLogger(__name__)

# ============================================================================
# PYOMO INDEX SET FUNCTIONS
# ============================================================================


def reserve_margin_indices(model: TemoaModel) -> set[tuple[Region, Period, Season, TimeOfDay]]:
    return {
        (r, p, s, d)
        for r in model.planning_reserve_margin.sparse_keys()
        for p in model.time_optimize
        if (r, p) in model.process_reserve_periods
        for s in model.time_season
        for d in model.time_of_day
    }


# ============================================================================
# HELPER FUNCTIONS FOR CONSTRAINT LOGIC
# ============================================================================


def _available_activity_dynamic(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> Expression:

    # Everything but storage and exchange techs
    # Derated available generation
    available = quicksum(
        available_output_base(model, r, p, s, d, t, v)
        * value(model.reserve_capacity_derate[r, s, t, v])
        for (t, v) in model.process_reserve_periods[r, p]
        if t not in model.tech_uncap and t not in model.tech_storage
    )

    # Storage
    # Derated net output flow
    available += quicksum(
        model.v_flow_out[r, p, s, d, i, t, v, o] * value(model.reserve_capacity_derate[r, s, t, v])
        for (t, v) in model.process_reserve_periods[r, p]
        if t in model.tech_storage
        for i in model.process_inputs[r, p, t, v]
        for o in model.process_outputs_by_input[r, p, t, v, i]
    )
    available -= quicksum(
        model.v_flow_in[r, p, s, d, i, t, v, o] * value(model.reserve_capacity_derate[r, s, t, v])
        for (t, v) in model.process_reserve_periods[r, p]
        if t in model.tech_storage
        for i in model.process_inputs[r, p, t, v]
        for o in model.process_outputs_by_input[r, p, t, v, i]
    )

    # The above code does not consider exchange techs, e.g. electricity
    # transmission between two distinct regions.
    # We take exchange takes into account below.
    # Note that a single exchange tech linking regions Ri and Rj is twice
    # defined: once for region "Ri-Rj" and once for region "Rj-Ri".

    # Optionally, count actual exchange flows instead of exchange capacity.
    if value(model.reserve_exchange_flows):
        return available + _net_exchange_flow(model, r, p, s, d)

    # First, determine the amount of firm capacity each exchange tech
    # contributes.
    for r1r2 in model.regional_indices:
        if '-' not in r1r2:
            continue
        if (
            r1r2,
            p,
        ) not in model.process_reserve_periods:  # ensure r1r2 is a valid reserve provider in p
            continue
        r1, r2 = r1r2.split('-')

        output = quicksum(
            available_output_base(model, r1r2, p, s, d, t, v)
            * value(model.reserve_capacity_derate[r1r2, s, t, v])
            for (t, v) in model.process_reserve_periods[r1r2, p]
        )

        # Only consider exchange technologies connecting to this region
        if r2 == r:
            # Add the firm capacity commitment TO this region
            # (this region was guaranteed an import of power)
            available += output
        elif r1 == r:
            # Subtract the firm capacity commitment FROM this region
            # (this region guaranteed an export of power)
            available -= output

    return available


def _net_exchange_flow(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> ExprLike:
    """
    Exchange flow received by region r, less exchange flow sent from it. What is sent is what
    the far end receives divided by the exchange efficiency, so losses are counted once, at the
    sending end. These are the same exchange terms as in the load estimate.
    """
    links = [
        (r1r2, *r1r2.split('-'))
        for r1r2 in model.regional_indices
        if '-' in r1r2 and (r1r2, p) in model.process_reserve_periods
    ]
    received = sum(
        model.v_flow_out[r1r2, p, s, d, i, t, v, o]
        for r1r2, _r1, r2 in links
        if r2 == r
        for (t, v) in model.process_reserve_periods[r1r2, p]
        for i in model.process_inputs[r1r2, p, t, v]
        for o in model.process_outputs_by_input[r1r2, p, t, v, i]
    )
    sent = sum(
        model.v_flow_out[r1r2, p, s, d, i, t, v, o]
        / get_variable_efficiency(model, r1r2, p, s, d, i, t, v, o)
        for r1r2, r1, _r2 in links
        if r1 == r
        for (t, v) in model.process_reserve_periods[r1r2, p]
        for i in model.process_inputs[r1r2, p, t, v]
        for o in model.process_outputs_by_input[r1r2, p, t, v, i]
    )
    return received - sent


def _available_activity_static(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> Expression:

    available = quicksum(
        value(model.capacity_credit[r, p, t, v])
        * model.v_capacity[r, p, t, v]
        * value(model.capacity_to_activity[r, t])
        * value(model.segment_fraction[s, d])
        for (t, v) in model.process_reserve_periods[r, p]
        if t not in model.tech_uncap
    )

    # The above code does not consider exchange techs, e.g. electricity
    # transmission between two distinct regions.
    # We take exchange takes into account below.
    # Note that a single exchange tech linking regions Ri and Rj is twice
    # defined: once for region "Ri-Rj" and once for region "Rj-Ri".

    # First, determine the amount of firm capacity each exchange tech
    # contributes.
    for r1r2 in model.regional_indices:
        if '-' not in r1r2:
            continue
        if (
            r1r2,
            p,
        ) not in model.process_reserve_periods:  # ensure r1r2 is a valid reserve provider in p
            continue
        r1, r2 = r1r2.split('-')

        # Only consider exchange technologies connecting to this region
        if r2 == r:
            # Add the firm capacity commitment TO this region
            # (this region was guaranteed an import of power)
            available += quicksum(
                value(model.capacity_credit[r1r2, p, t, v])
                * model.v_capacity[r1r2, p, t, v]
                * value(model.capacity_to_activity[r1r2, t])
                * value(model.segment_fraction[s, d])
                for (t, v) in model.process_reserve_periods[r1r2, p]
            )
        elif r1 == r:
            # Subtract the firm capacity commitment FROM this region
            # (this region guaranteed an export of power)
            available -= quicksum(
                value(model.capacity_credit[r1r2, p, t, v])
                * model.v_capacity[r1r2, p, t, v]
                * value(model.capacity_to_activity[r1r2, t])
                * value(model.segment_fraction[s, d])
                for (t, v) in model.process_reserve_periods[r1r2, p]
            )

    return available


def _required_available_activity(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> ExprLike:

    # In most Temoa input databases, demand is endogenous, so we use electricity
    # generation instead as a proxy for electricity demand.
    # Non-annual generation
    total_generation = quicksum(
        model.v_flow_out[r, p, s, d, S_i, t, S_v, S_o]
        for (t, S_v) in model.process_reserve_periods[r, p]
        if t not in model.tech_annual
        for S_i in model.process_inputs[r, p, t, S_v]
        for S_o in model.process_outputs_by_input[r, p, t, S_v, S_i]
    )

    # Generators might serve demands directly
    # Annual generation
    total_generation += quicksum(
        (
            value(model.demand_specific_distribution[r, p, s, d, S_o])
            if S_o in model.commodity_demand
            else value(model.segment_fraction[s, d])
        )
        * model.v_flow_out_annual[r, p, S_i, t, S_v, S_o]
        for (t, S_v) in model.process_reserve_periods[r, p]
        if t in model.tech_annual
        for S_i in model.process_inputs[r, p, t, S_v]
        for S_o in model.process_outputs_by_input[r, p, t, S_v, S_i]
    )

    # We must take into account flows into storage technologies.
    # Flows into storage technologies need to be subtracted from the
    # load calculation.
    total_generation -= quicksum(
        model.v_flow_in[r, p, s, d, S_i, t, S_v, S_o]
        for (t, S_v) in model.process_reserve_periods[r, p]
        if t in model.tech_storage
        for S_i in model.process_inputs[r, p, t, S_v]
        for S_o in model.process_outputs_by_input[r, p, t, S_v, S_i]
    )

    # Electricity imports and exports via exchange techs are accounted
    # for below:
    for r1r2 in model.regional_indices:  # ensure the region is of the form r1-r2
        if '-' not in r1r2:
            continue
        if (
            r1r2,
            p,
        ) not in model.process_reserve_periods:  # ensure r1r2 is a valid reserve provider in p
            continue
        r1, r2 = r1r2.split('-')
        # First, determine the exports, and subtract this value from the
        # total generation.
        if r1 == r:
            total_generation -= quicksum(
                model.v_flow_out[r1r2, p, s, d, S_i, t, S_v, S_o]
                / get_variable_efficiency(model, r1r2, p, s, d, S_i, t, S_v, S_o)
                for (t, S_v) in model.process_reserve_periods[r1r2, p]
                for S_i in model.process_inputs[r1r2, p, t, S_v]
                for S_o in model.process_outputs_by_input[r1r2, p, t, S_v, S_i]
            )
        # Second, determine the imports, and add this value from the
        # total generation.
        elif r2 == r:
            total_generation += quicksum(
                model.v_flow_out[r1r2, p, s, d, S_i, t, S_v, S_o]
                for (t, S_v) in model.process_reserve_periods[r1r2, p]
                for S_i in model.process_inputs[r1r2, p, t, S_v]
                for S_o in model.process_outputs_by_input[r1r2, p, t, S_v, S_i]
            )

    requirement = total_generation * (1 + value(model.planning_reserve_margin[r]))
    return requirement


# ============================================================================
# PYOMO CONSTRAINT RULE
# ============================================================================


def reserve_margin_dynamic(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> Constraint:
    r"""
    A dynamic planning reserve margin based on installed capacity, time-slice capacity factors,
    and reserve capacity derates (for example, forced outages due to icing). Unit commitment
    does not change the plant or exchange capacity contributions: offline units still count.
    Storage continues to contribute derated net output flow.

    .. math::
        :label: reserve_margin_dynamic

            &\sum_{t \in T^{res} \setminus T^{x} \setminus T^s,\ V} CFP_{r,s^*,d^*,t,v}\
                \cdot RCD_{r,s^*,t,v}\
                \cdot \mathbf{CAP}_{r,p,t,v} \cdot SEG_{s^*,d^*}\
                \cdot C2A_{r,t} \\
            &+ \sum_{t \in T^{res} \cap T^{x} \setminus T^s,\ V} CFP_{r_i - r, s^*, d^*, t, v}\
                \cdot RCD_{r_i - r, s^*, t, v}\
                \cdot \mathbf{CAP}_{r_i - r,p,t,v} \cdot SEG_{s^*,d^*}\
                \cdot C2A_{r_i - r, t} \\
            &- \sum_{t \in T^{res} \cap T^{x} \setminus T^s,\ V} CFP_{r - r_i, s^*, d^*, t, v}\
                \cdot RCD_{r - r_i, s^*, t, v}\
                \cdot \mathbf{CAP}_{r - r_i,p,t,v}\
                \cdot SEG_{s^*,d^*} \cdot C2A_{r - r_i, t} \\
            &+ \sum_{t \in (T^s \cap T^{res}), V, I, O} \
                \left(\
                \mathbf{FO}_{r,p,s,d,i,t,v,o} - \mathbf{FI}_{r,p,s,d,i,t,v,o}\
                \right)\
                \cdot RCD_{r,s,t,v} \\
            &\geq\
                \left[\
                \sum_{t \in T^{res} \setminus T^{x} \setminus T^a, V, I, O}\
                \mathbf{FO}_{r, p, s, d, i, t, v, o}\
                \right. \\
            &+ \sum_{t \in T^{res} \cap T^a, V, I, O}
                \begin{cases} DSD_{r,s,d,o} & \text{if } o \in C^d \\
                SEG_{s,d} & \text{otherwise} \end{cases}
                \cdot \mathbf{FOA}_{r, p, i, t, v, o} \\
            &+ \sum_{t \in T^{res} \cap T^{x}, V, I, O} \
                \mathbf{FO}_{r_i - r, p, s, d, i, t, v, o} \\
            &- \sum_{t \in T^{res} \cap T^{x}, V, I, O} \
                \mathbf{FI}_{r - r_i, p, s, d, i, t, v, o} \\
            &- \left. \sum_{t \in T^{res} \cap T^{s}, V, I, O} \
                \mathbf{FI}_{r, p, s, d, i, t, v, o} \right] \cdot (1 + PRM_r) \\
            \\
            &\qquad \qquad \forall \{r, p, s, d\} \in \
            \Theta_{\text{ReserveMargin}} \text{ and } \forall r_i \in R

    With :code:`reserve_exchange_flows = true` in the configuration, the two exchange capacity
    terms on the left are replaced by the exchange flows the load estimate uses: what the region
    receives, less what it sends (what the far end receives divided by the exchange
    efficiency, so losses are counted once). An import then counts toward the importer's
    reserve only when power actually flows.

    .. math::

            \sum_{t \in T^{res} \cap T^{x}, V, I, O} \mathbf{FO}_{r_i - r, p, s, d, i, t, v, o}
            - \sum_{t \in T^{res} \cap T^{x}, V, I, O} \mathbf{FI}_{r - r_i, p, s, d, i, t, v, o}
    """
    return _available_activity_dynamic(model, r, p, s, d) >= _required_available_activity(
        model, r, p, s, d
    )


def reserve_margin_static(
    model: TemoaModel, r: Region, p: Period, s: Season, d: TimeOfDay
) -> Constraint:
    r"""
    During each period :math:`p`, the sum of capacity values of all reserve
    technologies :math:`\sum_{t \in T^{res}} \textbf{CAP}_{r,p,t,v}`, which are
    defined in the set :math:`\textbf{T}^{res}`, should exceed the peak load by
    :math:`PRM`, the regional reserve margin. Note that the reserve
    margin is expressed in percentage of the peak load. Generally speaking, in
    a database we may not know the peak demand before running the model, therefore,
    we write this equation for all the time-slices defined in the database in each region.
    Each generator is allowed to contribute its available capacity times a pre-defined
    capacity credit, :math:`CC_{r,p,t,v}`.

    For exchange technologies (i.e., inter-regional transmission), reserve contributions
    are added to the downstream region but *subtracted* from the upstream region. This is
    because, since they are not generating any power, their summed contribution across
    regions should be zero.

    .. math::
        :label: reserve_margin_static

            &\sum_{t \in T^{res} \setminus T^{x}, V} {CC_{r,p,t,v}
            \cdot \textbf{CAP}_{r,p,t,v} \cdot
            SEG_{s^*,d^*} \cdot C2A_{r,t} }\\
            &+ \sum_{t \in T^{res} \cap T^{x}, V} {CC_{r_i-r,p,t,v}
            \cdot \textbf{CAP}_{r_i-r,p,t,v} \cdot
            SEG_{s^*,d^*} \cdot C2A_{r_i-r,t} }\\
            &- \sum_{t \in T^{res} \cap T^{x}, V} {CC_{r-r_i,p,t,v}
            \cdot \textbf{CAP}_{r-r_i,p,t,v} \cdot
            SEG_{s^*,d^*} \cdot C2A_{r-r_i,t} }\\
            &\geq \left [ \sum_{ t \in T^{res} \setminus T^{x} \setminus T^a,V,I,O }
            \textbf{FO}_{r, p, s, d, i, t, v, o}\right.\\
            &+ \sum_{ t \in T^{res} \cap T^a,V,I,O }
            \begin{cases} DSD_{r,s,d,o} & \text{if } o \in C^d \\
            SEG_{s,d} & \text{otherwise} \end{cases}
            \cdot \textbf{FOA}_{r, p, i, t, v, o}\\
            &+ \sum_{ t \in T^{res} \cap T^{x},V,I,O } \textbf{FO}_{r_i-r, p, s, d, i, t, v, o}\\
            &- \sum_{ t \in T^{res} \cap T^{x},V,I,O } \textbf{FI}_{r-r_i, p, s, d, i, t, v, o}\\
            &- \left.\sum_{ t \in T^{res} \cap T^{s},V,I,O } \textbf{FI}_{r, p, s, d, i, t, v, o}
            \right]
            \cdot (1 + PRM_r)\\

            \\
            &\qquad\qquad\forall \{r, p, s, d\} \in \Theta_{\text{ReserveMargin}} \text{and} \forall
            r_i \in R
    """
    return _available_activity_static(model, r, p, s, d) >= _required_available_activity(
        model, r, p, s, d
    )


def reserve_margin_constraint(
    model: TemoaModel,
    r: Region,
    p: Period,
    s: Season,
    d: TimeOfDay,
) -> ExprLike:
    """Returns the appropriate reserve margin constraint rule."""
    if (not model.tech_reserve) or (
        (r, p) not in model.process_reserve_periods
    ):  # If reserve set empty or if r,p not in M.processReservePeriod, skip the constraint
        return Constraint.Skip
    mode = model.reserve_margin_method.first()
    if mode == 'dynamic':
        return reserve_margin_dynamic(model, r, p, s, d)
    elif mode == 'static':
        return reserve_margin_static(model, r, p, s, d)
    else:
        raise ValueError(
            f"Invalid reserve margin method: {mode}. Must be either 'dynamic' or 'static'."
        )
