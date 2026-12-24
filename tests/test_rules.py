from dataclasses import fields
from itertools import product
from pathlib import Path

from home_api.rules import RULES, Facts, decide, render_table

README = Path(__file__).parents[1] / "README.md"

VALUES = {
    "event": ["add", "thaw", "move", "recategorise", "correct", "confirm"],
    "into": ["freezer", "shelf", "same"],
    "figure": ["yes", "no", "not recommended"],
}


def test_the_table_covers_every_case_and_has_no_dead_row():
    names = [f.name for f in fields(Facts)]
    reached = {
        decide(facts).id
        for values in product(*(VALUES.get(name, [False, True]) for name in names))
        for facts in [Facts(**dict(zip(names, values)))]
        # stock arrives from nowhere, so it has no "same kind of place"
        if not (facts.event == "add" and facts.into == "same")
    }

    assert reached == {rule.id for rule in RULES}
    assert len(reached) == len(RULES)


def test_the_readme_shows_the_table_the_code_uses():
    assert render_table() in README.read_text()
