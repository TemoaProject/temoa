from enum import Enum, unique


@unique
class MooObjective(Enum):
    """The types of built-in objective functions that can be explored in a MOO run"""

    COST = 'cost'
    CHOICE_SCORE = 'choice_score'
    EMISSION = 'emission'
    CONSTRUCTION_INPUT = 'construction_input'
