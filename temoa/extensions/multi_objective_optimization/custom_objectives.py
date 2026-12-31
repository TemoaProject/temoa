"""
User-defined MOO objective functions, built as weighted sums of activity, built capacity and
net capacity.  The weights are read from optional tables of the input database.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from logging import getLogger
from typing import TYPE_CHECKING, Any, cast

from pyomo.environ import quicksum, value

if TYPE_CHECKING:
    from collections.abc import Container, Iterable
    from sqlite3 import Connection

    from pyomo.core import Expression

    from temoa.core.model import TemoaModel
    from temoa.types.index_types import RegionPeriodTechVintage, RegionTechVintage

logger = getLogger(__name__)

ACTIVITY_TABLE = 'moo_activity_weight'
BUILT_CAPACITY_TABLE = 'moo_built_capacity_weight'
NET_CAPACITY_TABLE = 'moo_net_capacity_weight'

WEIGHT_TABLES: dict[str, tuple[str, ...]] = {
    ACTIVITY_TABLE: ('region', 'period', 'tech', 'vintage'),
    BUILT_CAPACITY_TABLE: ('region', 'tech', 'vintage'),
    NET_CAPACITY_TABLE: ('region', 'period', 'tech', 'vintage'),
}


@dataclass
class CustomObjectiveWeights:
    """A user-defined objective function: its name and its weights"""

    name: str
    activity: dict[RegionPeriodTechVintage, float] = field(default_factory=dict)
    built_capacity: dict[RegionTechVintage, float] = field(default_factory=dict)
    net_capacity: dict[RegionPeriodTechVintage, float] = field(default_factory=dict)


def _table_exists(con: Connection, table: str) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone()
    )


def load_custom_objective_weights(con: Connection, name: str) -> CustomObjectiveWeights:
    """Read the weights of a user-defined objective function from the database"""
    existing_tables = [table for table in WEIGHT_TABLES if _table_exists(con, table)]
    if not existing_tables:
        msg = (
            f"MOO objective '{name}' is not a built-in objective and none of the tables defining "
            f'custom objectives exists in the database: {", ".join(WEIGHT_TABLES)}.'
        )
        logger.error(msg)
        raise ValueError(msg)

    rows: dict[str, dict[tuple[Any, ...], float]] = {}
    for table in existing_tables:
        columns = ', '.join(WEIGHT_TABLES[table])
        query = f'SELECT {columns}, weight FROM main.{table} WHERE objective = ?'
        raw = {tuple(row[:-1]): row[-1] for row in con.execute(query, (name,))}
        missing = [idx for idx in raw if any(item is None for item in idx)]
        if missing:
            msg = f'Table {table} has incomplete indices for MOO objective {name!r}: {missing}'
            logger.error(msg)
            raise ValueError(msg)
        rows[table] = {}
        for idx, weight in raw.items():
            try:
                rows[table][idx] = float(weight)
            except (TypeError, ValueError):
                rows[table][idx] = math.nan
            if not math.isfinite(rows[table][idx]):
                msg = (
                    f'Table {table} has a weight that is not a finite number for MOO objective '
                    f'{name!r} at index {idx}: {weight!r}'
                )
                logger.error(msg)
                raise ValueError(msg)

    if not any(rows.values()):
        msg = (
            f"MOO objective '{name}' is not a built-in objective and no weights are defined for "
            f'it in the table(s): {", ".join(existing_tables)}.'
        )
        logger.error(msg)
        raise ValueError(msg)

    return CustomObjectiveWeights(
        name=name,
        activity=cast('dict[RegionPeriodTechVintage, float]', rows.get(ACTIVITY_TABLE, {})),
        built_capacity=cast('dict[RegionTechVintage, float]', rows.get(BUILT_CAPACITY_TABLE, {})),
        net_capacity=cast('dict[RegionPeriodTechVintage, float]', rows.get(NET_CAPACITY_TABLE, {})),
    )


def _check_indices(
    name: str, table: str, indices: Iterable[tuple[Any, ...]], valid: Container[Any]
) -> None:
    invalid = sorted(idx for idx in indices if idx not in valid)
    if invalid:
        msg = (
            f"Table {table} has indices for MOO objective '{name}' that do not exist in the "
            f'model: {invalid}'
        )
        logger.error(msg)
        raise ValueError(msg)


def custom_objective_expression(
    model: TemoaModel, weights: CustomObjectiveWeights
) -> float | Expression:
    """
    Weighted sum of the total activity over the time horizon, the built capacity and the net
    capacity in each period
    """
    activity: Any = 0
    if weights.activity:
        flows: dict[RegionPeriodTechVintage, list[Any]] = defaultdict(list)
        valid: set[RegionPeriodTechVintage] = set()
        for r, p, s, d, i, t, v, o in model.v_flow_out:
            valid.add((r, p, t, v))
            if (r, p, t, v) in weights.activity:
                flows[r, p, t, v].append(model.v_flow_out[r, p, s, d, i, t, v, o])
        for r, p, i, t, v, o in model.v_flow_out_annual:
            if t in model.tech_annual:
                valid.add((r, p, t, v))
                if (r, p, t, v) in weights.activity:
                    flows[r, p, t, v].append(model.v_flow_out_annual[r, p, i, t, v, o])
        _check_indices(weights.name, ACTIVITY_TABLE, weights.activity, valid)
        activity = quicksum(
            weight * value(model.period_length[p]) * flow
            for (r, p, t, v), weight in weights.activity.items()
            for flow in flows[r, p, t, v]
        )

    _check_indices(weights.name, BUILT_CAPACITY_TABLE, weights.built_capacity, model.v_new_capacity)
    built_capacity = quicksum(
        weight * model.v_new_capacity[idx] for idx, weight in weights.built_capacity.items()
    )

    _check_indices(weights.name, NET_CAPACITY_TABLE, weights.net_capacity, model.v_capacity)
    net_capacity = quicksum(
        weight * model.v_capacity[idx] for idx, weight in weights.net_capacity.items()
    )

    return activity + built_capacity + net_capacity
