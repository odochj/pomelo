"""The expiry rules as one decision table. No database here.

stock.py gathers the facts about an event, takes the first matching row and does
what it says. The README shows this same table; a test keeps the two identical.
"""

from dataclasses import dataclass

# fresh meat, fish and dairy: the estimate stands only until a person checks it
MUST_CONFIRM = frozenset(
    "poultry minced_meat meat_cuts sausages cooked_meat fish"
    " milk yogurt hard_cheese butter".split()
)


def needs_date(category: str | None) -> bool:
    """Whether stock without a date must not be waved through."""
    return category is None or category in MUST_CONFIRM


# results
KEEP = "the date it has"
ENTERED = "the typed date (printed)"
FIGURE = "the figure (default or learned)"
SOONER = "the figure, or the date it has if sooner"
UNDATED = "no date"
REFUSE = "refused"


@dataclass(frozen=True)
class Facts:
    # add, thaw (a move out of a freezer), move (any other), recategorise,
    # correct, confirm
    event: str
    dated: bool = False
    past: bool = False  # the date is before today
    bought_frozen: bool = False
    frozen_undated: bool = False
    thawed: bool = False
    # meat, fish, dairy or no category (for recategorise: before or after)
    perishable: bool = False
    # recategorise only: the category being given is meat, fish or dairy
    new_must_confirm: bool = False
    into: str = "shelf"  # freezer, shelf (pantry or fridge), same (kind of place)
    # for thaw, and bought frozen food put outside a freezer: the thawed figure
    figure: str = "yes"  # yes, no, not recommended
    estimate: bool = False  # the date is a default or learned one
    confirmed: bool = False


@dataclass(frozen=True)
class Rule:
    id: str
    event: str
    when: dict
    result: str
    queued: str
    why: str

    def matches(self, facts: Facts) -> bool:
        if facts.event != self.event:
            return False
        for name, wanted in self.when.items():
            allowed = wanted if isinstance(wanted, tuple) else (wanted,)
            if getattr(facts, name) not in allowed:
                return False
        return True


NO_FIGURE = ("no", "not recommended")
BY_DATE = "by date only"
CHECK = "until confirmed, if meat, fish or dairy"
CHECK_IF = "until confirmed, if an estimate for meat, fish or dairy never frozen"
UNTIL_DATED = "until dated if perishable, else until confirmed"
AS_BEFORE = "as before"
BY_STATE = f"dated: {BY_DATE}; undated: {UNTIL_DATED}"

SHELF = {"into": "shelf"}
FREEZER = {"into": "freezer"}
FRESH = SHELF | {"bought_frozen": False}
FROZEN_OUT = SHELF | {"bought_frozen": True}
YES = {"figure": "yes"}
NONE = {"figure": NO_FIGURE}
UNDATED_LOT = {"dated": False}
DATED_LOT = {"dated": True}


PREFIXES = {
    "add": "A",
    "thaw": "T",
    "move": "M",
    "recategorise": "R",
    "correct": "C",
    "confirm": "F",
}


def _rules(event, rows):
    prefix = PREFIXES[event]
    return [Rule(f"{prefix}{n}", event, *row) for n, row in enumerate(rows, 1)]


RULES = (
    _rules(
        "add",
        [
            (FRESH | DATED_LOT, ENTERED, BY_DATE, "a typed date wins"),
            (FRESH | YES, FIGURE, CHECK, "no date typed"),
            (FRESH, UNDATED, UNTIL_DATED, "nothing to go on"),
            (FROZEN_OUT | {"past": True}, ENTERED, BY_DATE, "already past"),
            (FROZEN_OUT | YES, SOONER, BY_DATE, "bought frozen, so thawing now"),
            (
                FROZEN_OUT | {"perishable": True},
                UNDATED,
                UNTIL_DATED,
                "thawing, with no thawed figure",
            ),
            (FROZEN_OUT | DATED_LOT, ENTERED, BY_DATE, "no thawed figure: keep it"),
            (FROZEN_OUT, UNDATED, UNTIL_DATED, "nothing to go on"),
            (
                FREEZER | DATED_LOT | {"bought_frozen": True},
                ENTERED,
                BY_DATE,
                "the pack date is a freezer date",
            ),
            (FREEZER | {"past": True}, ENTERED, BY_DATE, "freezing rescues nothing"),
            (FREEZER | YES, FIGURE, BY_DATE, "the frozen time starts"),
            (FREEZER | DATED_LOT, ENTERED, BY_DATE, "no figure: keep what was typed"),
            (
                FREEZER,
                UNDATED,
                UNTIL_DATED,
                "no figure; perishable food is marked frozen undated",
            ),
        ],
    )
    + _rules(
        "thaw",
        [
            ({"past": True}, KEEP, BY_DATE, "already past"),
            (
                UNDATED_LOT | {"perishable": True},
                KEEP,
                UNTIL_DATED,
                "age unknown: only a person dates it",
            ),
            (
                UNDATED_LOT | {"frozen_undated": True},
                KEEP,
                UNTIL_DATED,
                "was of unknown age when frozen",
            ),
            (YES, SOONER, BY_DATE, "thawed time, never past the date it had"),
            ({"perishable": True}, UNDATED, UNTIL_DATED, "no thawed figure"),
            ({}, KEEP, BY_STATE, "no thawed figure: keep it"),
        ],
    )
    + _rules(
        "move",
        [
            ({"into": "same"}, KEEP, AS_BEFORE, "same kind of place"),
            ({"past": True}, KEEP, CHECK_IF, "a move rescues nothing"),
            (UNDATED_LOT | {"perishable": True}, KEEP, UNTIL_DATED, "age unknown"),
            (UNDATED_LOT | {"frozen_undated": True}, KEEP, UNTIL_DATED, "age unknown"),
            (FREEZER | {"thawed": True}, KEEP, BY_STATE, "no refreezing for longer"),
            (FREEZER | YES, FIGURE, BY_DATE, "freezing: the only move that extends"),
            (FREEZER, KEEP, BY_STATE, "no freezer figure"),
            (SHELF | YES, SOONER, CHECK_IF, "pantry and fridge: the sooner date"),
            (SHELF | DATED_LOT, KEEP, AS_BEFORE, "no figure there"),
            (SHELF, UNDATED, UNTIL_DATED, "nothing to go on"),
        ],
    )
    + _rules(
        "recategorise",
        [
            ({"confirmed": True}, KEEP, BY_STATE, "a person has checked it"),
            (DATED_LOT | {"estimate": False}, KEEP, BY_DATE, "a person's date"),
            ({"past": True}, KEEP, CHECK_IF, "past: keeps"),
            (
                UNDATED_LOT | {"new_must_confirm": True},
                KEEP,
                UNTIL_DATED,
                "a category does not tell how old it is",
            ),
            (UNDATED_LOT | {"frozen_undated": True}, KEEP, UNTIL_DATED, "age unknown"),
            (UNDATED_LOT | {"thawed": True}, KEEP, UNTIL_DATED, "age unknown"),
            (UNDATED_LOT | YES, FIGURE, BY_DATE, "counted from when it arrived"),
            (UNDATED_LOT, KEEP, UNTIL_DATED, "no figure"),
            (YES, SOONER, CHECK_IF, "an estimate only gets shorter"),
            ({"perishable": True}, UNDATED, UNTIL_DATED, "the estimate was not for it"),
            ({}, KEEP, BY_DATE, "no figure"),
        ],
    )
    + _rules("correct", [({}, ENTERED, BY_DATE, "the person knows best")])
    + _rules(
        "confirm",
        [
            (
                UNDATED_LOT | {"perishable": True},
                REFUSE,
                UNTIL_DATED,
                "needs a date or a category",
            ),
            ({}, KEEP, BY_STATE, "checked"),
        ],
    )
)


def decide(facts: Facts) -> Rule:
    """The first row that matches."""
    return next(rule for rule in RULES if rule.matches(facts))


LABELS = {"new_must_confirm": "new category is meat, fish or dairy"}
COLUMNS = ("dated", "bought_frozen", "frozen_undated", "thawed")


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, tuple):
        return " / ".join(value)
    return {True: "yes", False: "no"}.get(value, value)


def render_table() -> str:
    """The table as the README shows it."""
    head = "# | Event | Dated | Bought frozen | Frozen undated | Thawed | Also"
    head += " | Figure | Resulting date | Queued for review | Why"
    lines = [f"| {head} |", "|" + " --- |" * (head.count("|") + 1)]
    for rule in RULES:
        also = []
        for name, value in rule.when.items():
            if name == "into":
                also.append({"shelf": "to pantry or fridge"}.get(value, f"to {value}"))
            elif name not in (*COLUMNS, "figure"):
                label = LABELS.get(name, name)
                also.append(label if value else f"not {label}")
        cells = [rule.id, rule.event]
        cells += [_cell(rule.when.get(name)) for name in COLUMNS]
        cells += [", ".join(also) or "-", _cell(rule.when.get("figure"))]
        cells += [rule.result, rule.queued, rule.why]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)
