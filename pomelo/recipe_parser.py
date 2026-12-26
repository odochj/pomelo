"""Find the schema.org Recipe in a page. Standard library only.

Run as a process (`python -m pomelo.recipe_parser`, page on stdin, JSON on
stdout), so that a hostile page can be stopped: the standard library's parser
takes quadratic time on some malformed markup, and nothing inside this process
could interrupt that. What can be bounded here is: depth, elements, open
properties and collected text.
"""

import html
import json
import re
import sys
import time
from html.parser import HTMLParser

MAX_DEPTH = 256  # open elements followed
MAX_EVENTS = 100_000  # tags and pieces of text
MAX_COLLECTING = 8  # properties open at once
MAX_VALUES = 200  # of one property
TEXT_MAX = 30_000  # characters kept of any one field
TOTAL_MAX = 200_000  # characters collected from microdata in all
MAX_ITEMS = 500  # ingredients, steps or authors
WANTED = frozenset(
    "name author recipeIngredient ingredients recipeInstructions recipeYield"
    " prepTime cookTime".split()
)
MEMORY = 384 * 1024 * 1024  # of the parsing process, where the system can limit it


class ParseFailed(Exception):
    """The message is safe to show."""


VOID = set("area base br col embed hr img input link meta source track wbr".split())
BREAKS = set("p li br div h1 h2 h3 h4 ol ul".split())


class _Page(HTMLParser):
    """JSON-LD blocks, and the properties of a microdata Recipe."""

    def __init__(self, deadline: float | None = None):
        super().__init__()
        self.blocks, self.found = [], {}
        self.deadline, self.events, self.total = deadline, 0, 0
        self._script = None
        self._open = []  # (tag, starts a scope, property being collected)
        self._names = {}  # tag -> how many are open
        self._collecting = []  # [property, pieces, length]
        self._scopes = []  # itemtype of each open itemscope

    def _count(self):
        self.events += 1
        if self.events > MAX_EVENTS:
            raise ParseFailed("The page is too complicated to read.")
        if self.deadline and time.monotonic() > self.deadline:
            raise ParseFailed("The page took too long to read.")

    def _keep(self, name: str, value: str):
        values = self.found.setdefault(name, [])
        if len(values) < MAX_VALUES:
            values.append(value[:TEXT_MAX])

    def _pop(self):
        name, scope, prop = self._open.pop()
        self._names[name] -= 1
        if scope:
            self._scopes.pop()
        if prop:
            self._collecting.remove(prop)
            self._keep(prop[0], "".join(prop[1]))
        return name

    def handle_starttag(self, tag, attrs):
        self._count()
        attrs = dict(attrs)
        if tag == "script":
            if (attrs.get("type") or "").strip().lower() == "application/ld+json":
                self._script = []
            return
        if tag in BREAKS:
            self._text("\n")
        # a paragraph or list item ends where the next one starts
        if tag in ("p", "li") and self._open and self._open[-1][0] == tag:
            self._pop()
        prop = None
        names = (attrs.get("itemprop") or "").split()
        in_recipe = self._scopes and self._scopes[-1].endswith("/Recipe")
        if in_recipe and names and names[0] in WANTED:
            value = attrs.get("content") or attrs.get("datetime")
            if value:
                self._keep(names[0], value)
            elif len(self._collecting) < MAX_COLLECTING:
                prop = [names[0], [], 0]
        if tag in VOID or len(self._open) >= MAX_DEPTH:
            return
        scope = "itemscope" in attrs
        if scope:
            self._scopes.append(attrs.get("itemtype") or "")
        if prop:
            self._collecting.append(prop)
        self._open.append((tag, scope, prop))
        self._names[tag] = self._names.get(tag, 0) + 1

    def handle_endtag(self, tag):
        self._count()
        if tag == "script":
            if self._script is not None:
                self.blocks.append("".join(self._script))
                self._script = None
            return
        # counted, so that an unmatched end tag does not walk the whole stack
        if not self._names.get(tag):
            return
        while self._pop() != tag:
            pass

    def _text(self, data):
        for prop in self._collecting:
            room = min(TEXT_MAX - prop[2], TOTAL_MAX - self.total)
            if room > 0:
                piece = data[:room]
                prop[1].append(piece)
                prop[2] += len(piece)
                self.total += len(piece)

    def handle_data(self, data):
        self._count()
        if self._script is not None:
            self._script.append(data)
        else:
            self._text(data)


def _clean(value) -> str:
    if not isinstance(value, str):
        return ""
    # JSON can spell half a surrogate pair, which no page or database can hold
    value = value.encode("utf-8", "replace").decode("utf-8")
    value = value[:TEXT_MAX]  # the tag patterns are slow on megabytes of "<"
    value = re.sub(r"<(br|/p|/li)\b[^>]*>", "\n", value, flags=re.I)
    value = html.unescape(re.sub(r"<[^>]*>", "", value)).replace("\x00", "")
    lines = (" ".join(line.split()) for line in value.split("\n"))
    return "\n".join(line for line in lines if line)


def _steps(value, depth=0) -> list[str]:
    if depth > 6:
        return []
    if isinstance(value, str):
        return [_clean(value)]
    if isinstance(value, list):
        found = []
        for item in value[:MAX_ITEMS]:
            found += _steps(item, depth + 1)
            if len(found) >= MAX_ITEMS:
                break
        return found[:MAX_ITEMS]
    if isinstance(value, dict):
        if "itemListElement" in value:
            heading = [_clean(value.get("name"))]
            return heading + _steps(value["itemListElement"], depth + 1)
        return [_clean(value.get("text") or value.get("name"))]
    return []


def _minutes(value) -> int | None:
    """An ISO 8601 duration such as PT1H30M."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", value)
    if not match or not any(match.groups()):
        return None
    days, hours, minutes = (int(g or 0) for g in match.groups())
    total = days * 1440 + hours * 60 + minutes
    return total if total < 100_000 else None


def _servings(value) -> int | None:
    """Only when the page gives one number: "4-6" or "12 cookies or 2 trays" not."""
    values = value[:MAX_ITEMS] if isinstance(value, list) else [value]
    numbers = set()
    for item in values:
        # nothing nested: writing that out as text could itself overflow
        text = str(item)[:100] if isinstance(item, str | int) else ""
        found = re.findall(r"\d+", text)
        if len(found) > 1:
            return None
        numbers.update(int(n) for n in found)
    number = numbers.pop() if len(numbers) == 1 else 0
    return number if 0 < number < 1000 else None


def _author(value, depth=0) -> str:
    if depth > 4:
        return ""
    if isinstance(value, list):
        found = (_author(item, depth + 1) for item in value[:MAX_ITEMS])
        return ", ".join(filter(None, found))[:TEXT_MAX]
    if isinstance(value, dict):
        value = value.get("name")
    return _clean(value)


def _find(node, depth=0):
    """The first object typed Recipe, however it is nested."""
    if depth > 8:
        return None
    if isinstance(node, dict):
        kind = node.get("@type")
        if "Recipe" in (kind if isinstance(kind, list) else [kind]):
            return node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            if found := _find(item, depth + 1):
                return found
    return None


def _from_json_ld(blocks: list[str]) -> dict | None:
    for block in blocks:
        try:
            found = _find(json.loads(block, strict=False))
        except (ValueError, RecursionError):
            continue
        if found:
            return found
    return None


def _from_microdata(found: dict) -> dict | None:
    if not found:
        return None
    first = {key: values[0] for key, values in found.items()}
    lines = found.get("recipeIngredient") or found.get("ingredients")
    return first | {
        "recipeIngredient": lines,
        "recipeInstructions": found.get("recipeInstructions"),
    }


def parse(text: str, deadline: float | None = None) -> dict:
    page = _Page(deadline)
    page.feed(text)
    page.close()
    node = _from_json_ld(page.blocks) or _from_microdata(page.found)
    if node is None:
        raise ParseFailed("No recipe was found on that page.")
    lines = node.get("recipeIngredient") or node.get("ingredients") or []
    lines = lines[:MAX_ITEMS] if isinstance(lines, list) else [lines]
    return {
        "title": _clean(node.get("name")).replace("\n", " "),
        "author": _author(node.get("author")),
        "servings": _servings(node.get("recipeYield")),
        "prep_minutes": _minutes(node.get("prepTime")),
        "cook_minutes": _minutes(node.get("cookTime")),
        "method": "\n".join(filter(None, _steps(node.get("recipeInstructions"))))[
            :TEXT_MAX
        ],
        "ingredients": [c for c in (_clean(x).replace("\n", " ") for x in lines) if c],
    }


def _limit_memory():
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    except (ImportError, OSError, ValueError):
        pass  # macOS refuses; the caps above still hold


def main():
    _limit_memory()
    text = sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        result = {"recipe": parse(text)}
    except ParseFailed as error:
        result = {"error": str(error)}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
