"""Reading a written ingredient line. Rules only: what is not clearly there stays
empty, and a person fills it in."""

import re

# written form -> the unit stored (the cookable view converts these)
UNITS = {
    "g": "g", "gram": "g", "grams": "g",
    "kg": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg", "kilograms": "kg",
    "mg": "mg",
    "oz": "oz", "ounce": "oz", "ounces": "oz",
    "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb",
    "ml": "ml", "millilitre": "ml", "millilitres": "ml",
    "cl": "cl",
    "l": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l",
    "tsp": "tsp", "teaspoon": "tsp", "teaspoons": "tsp",
    "tbsp": "tbsp", "tablespoon": "tbsp", "tablespoons": "tbsp",
    "each": "each",
}  # fmt: skip
FRACTIONS = {"½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 1 / 3, "⅔": 2 / 3, "⅛": 0.125}
# at most six digits together: a longer run is not a quantity
_N = r"\d{1,6}(?!\d)"
_AMOUNT = re.compile(
    rf"(?:({_N})\s+)?({_N})/({_N})"  # 1/2, 1 1/2
    rf"|({_N}(?:\.{_N})?)(?:\s*([½¼¾⅓⅔⅛]))?"  # 2, 2.5, 2½
    r"|([½¼¾⅓⅔⅛])"
)


def normalise(name: str) -> str:
    """The key a written name is remembered under."""
    return " ".join(re.sub(r"[^\w\s%-]", " ", name.casefold()).split())


def _amount(match) -> float | None:
    whole, top, bottom, number, part, alone = match.groups()
    if top:
        return int(whole or 0) + int(top) / int(bottom) if int(bottom) else None
    if number:
        return float(number) + FRACTIONS.get(part, 0)
    return FRACTIONS[alone]


def parse_line(line: str) -> tuple[float | None, str | None, str]:
    """(quantity, unit, name). A range or anything unclear gives no quantity."""
    text = " ".join(line.split())
    match = _AMOUNT.match(text)
    if not match:
        return None, None, text
    quantity = _amount(match)
    rest = text[match.end() :]
    # "2-3 eggs", "2 to 3", "2 x 400g tins": not one amount
    if not quantity or re.match(r"\s*(-|–|to\b|or\b|x\b|×|[/.,]\d)", rest):
        return None, None, text
    unit = None
    if word := re.match(r"\s*([A-Za-z]+)\.?(?=\s|$)", rest):
        unit = UNITS.get(word[1].casefold())
        if unit:
            rest = rest[word.end() :]
    if unit is None and rest and not rest[0].isspace():
        return None, None, text  # "7up", "3cm piece": the number is not a count
    name = re.sub(r"^\s*of\s+", "", rest).strip()
    return (quantity, unit, name) if name else (None, None, text)
