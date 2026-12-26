"""The importer: what it may import, what it may fetch, and what it reads. The
pages are made up and served from this machine."""

import ast
import json
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from pomelo import recipe_importer as importer
from pomelo import recipe_parser as parser
from pomelo.units import parse_line

ROOT = Path(importer.__file__).parent
# the tests' own server is on loopback, which the real rule refuses
LOCAL = {"allowed": lambda a: a == "127.0.0.1", "resolver": lambda h, p: ["127.0.0.1"]}

LD = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebPage", "name": "not this"},
        {
            "@type": ["Recipe"],
            "name": "Paper boat bake",
            "author": {"@type": "Person", "name": "user_a"},
            "recipeYield": "4 servings",
            "prepTime": "PT15M",
            "cookTime": "PT1H5M",
            "recipeIngredient": ["200g boat flour", "2 paper sails"],
            "recipeInstructions": [
                {"@type": "HowToStep", "text": "<p>Fold the boat.</p>"},
                {
                    "@type": "HowToSection",
                    "name": "Sea",
                    "itemListElement": [{"text": "Float it &amp; wait."}],
                },
            ],
        },
    ],
}


def ld_page(data) -> str:
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(data)}</script></head><body>x</body></html>"
    )


RECIPE_PAGE = ld_page(LD)

MICRODATA_PAGE = """<html><body>
<div itemscope itemtype="https://schema.org/Recipe">
  <h1 itemprop="name">Tin can <em>chime</em></h1>
  <div itemprop="author" itemscope itemtype="https://schema.org/Person">
    <span itemprop="name">user_b</span></div>
  <meta itemprop="recipeYield" content="2">
  <time itemprop="cookTime" datetime="PT20M">a while</time>
  <ul><li itemprop="recipeIngredient">3 tin cans<br></li>
      <li itemprop="recipeIngredient">1 tbsp string</li></ul>
  <div itemprop="recipeInstructions"><p>Tie them.</p><p>Hang them.</p></div>
</div></body></html>"""


def imported_modules(path: Path, seen: set, outside: set) -> None:
    """Every import of a module, following those within the package."""
    if path in seen:
        return
    seen.add(path)
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in ("__import__", "eval", "exec"), path
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = f"pomelo.{base}".rstrip(".")
            names = [base]
            if base.split(".")[0] == "pomelo":
                names += [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            top, *rest = name.split(".")
            if top != "pomelo":
                outside.add(name)
                continue
            target = ROOT.joinpath(*rest)
            for candidate in (target.with_suffix(".py"), target / "__init__.py"):
                if candidate.exists():
                    imported_modules(candidate, seen, outside)


def test_the_importer_has_no_job_llm_or_model_client():
    seen, outside = set(), set()
    imported_modules(ROOT / "recipe_importer.py", seen, outside)
    imported_modules(ROOT / "__init__.py", seen, outside)
    # run as a process, so no import statement leads to it
    assert importer.PARSER[1:] == ("-m", "pomelo.recipe_parser")
    imported_modules(ROOT / "recipe_parser.py", seen, outside)

    # nothing but the standard library can be a client of anything
    third_party = {n for n in outside if n.split(".")[0] not in sys.stdlib_module_names}
    assert third_party == set()
    assert "importlib" not in {n.split(".")[0] for n in outside}
    # the one process started is the parser
    source = (ROOT / "recipe_importer.py").read_text()
    assert (
        source.count("subprocess.run(") == 1
        and "        done = subprocess.run(\n            PARSER," in source
    )
    assert ROOT / "recipe_importer.py" in seen


def test_the_import_check_follows_the_package(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("from pomelo import b\n")
    (tmp_path / "b.py").write_text("def f():\n    import openai\n")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    outside = set()

    imported_modules(tmp_path / "a.py", set(), outside)

    assert outside == {"openai"}


def test_json_ld():
    assert parser.parse(RECIPE_PAGE) == {
        "title": "Paper boat bake",
        "author": "user_a",
        "servings": 4,
        "prep_minutes": 15,
        "cook_minutes": 65,
        "method": "Fold the boat.\nSea\nFloat it & wait.",
        "ingredients": ["200g boat flour", "2 paper sails"],
    }


def test_microdata():
    assert parser.parse(MICRODATA_PAGE) == {
        "title": "Tin can chime",
        "author": "user_b",
        "servings": 2,
        "prep_minutes": None,
        "cook_minutes": 20,
        "method": "Tie them.\nHang them.",
        "ingredients": ["3 tin cans", "1 tbsp string"],
    }


def test_hostile_values_do_not_break_or_stall():
    data = {
        "@type": "Recipe",
        "name": "<" * 1_000_000,
        "recipeYield": "9" * 10_000,
        "cookTime": "PT" + "9" * 10_000 + "M",
    }
    started = time.monotonic()

    found = parser.parse(ld_page(data))

    assert found["servings"] is None and found["cook_minutes"] is None
    assert time.monotonic() - started < 30


def test_nothing_missing_is_made_up():
    data = {"@type": "Recipe", "recipeYield": "4-6", "cookTime": "soon"}

    assert parser.parse(ld_page(data)) == {
        "title": "",
        "author": "",
        "servings": None,
        "prep_minutes": None,
        "cook_minutes": None,
        "method": "",
        "ingredients": [],
    }


@pytest.mark.parametrize(
    "page",
    [
        "<html>nothing here</html>",
        '<script type="application/ld+json">{not json</script>',
        '<script type="application/ld+json">' + "[" * 100_000 + "</script>",
    ],
)
def test_a_page_without_a_recipe(page):
    with pytest.raises(parser.ParseFailed, match="No recipe"):
        parser.parse(page)


@pytest.mark.parametrize(
    "line,expected",
    [
        ("200g boat flour", (200, "g", "boat flour")),
        ("1.5 kg of sand", (1.5, "kg", "sand")),
        ("2 paper sails", (2, None, "paper sails")),
        ("1 1/2 tbsp. string", (1.5, "tbsp", "string")),
        ("½ tsp glue", (0.5, "tsp", "glue")),
        ("2½ litres rain", (2.5, "l", "rain")),
        ("3 large corks", (3, None, "large corks")),
        ("a handful of pebbles", (None, None, "a handful of pebbles")),
        ("2-3 corks", (None, None, "2-3 corks")),
        ("2 to 3 corks", (None, None, "2 to 3 corks")),
        ("2 x 400g tins", (None, None, "2 x 400g tins")),
        ("1,000 g sand", (None, None, "1,000 g sand")),
        ("1/0 cork", (None, None, "1/0 cork")),
        ("3cm ribbon", (None, None, "3cm ribbon")),
        ("200g", (None, None, "200g")),
    ],
)
def test_parse_line(line, expected):
    assert parse_line(line) == expected


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.8.8.8",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.100",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1%en0",
        "fc00::1",
        "fd12::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:7f00:1::",
        "64:ff9b::7f00:1",
        "ff02::1",
    ],
)
def test_addresses_that_are_not_public(address):
    assert not importer.is_public(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:4700::1111"])
def test_public_addresses(address):
    assert importer.is_public(address)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8000/",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://169.254.169.254/latest/",
        "https://192.168.0.1/",
    ],
)
def test_private_targets_are_refused(url):
    with pytest.raises(importer.ImportFailed, match="not allowed"):
        importer.fetch(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.test/",
        "gopher://example.test/",
        "//example.test/",
        "http://",
        "http://user:pw@example.test/",
        "http://example.test:99999/",
    ],
)
def test_only_plain_web_addresses(url):
    with pytest.raises(importer.ImportFailed):
        importer.fetch(url, resolver=lambda h, p: ["93.184.215.14"])


def test_one_private_answer_refuses_the_name():
    answers = ["93.184.215.14", "10.0.0.1"]
    with pytest.raises(importer.ImportFailed, match="not allowed"):
        importer.fetch("http://mixed.test/", resolver=lambda h, p: answers)


def test_it_connects_to_the_address_it_checked(site):
    site.pages["/"] = "<p>here"
    asked = []

    def resolver(host, port):
        asked.append(host)
        return ["127.0.0.1"]

    port = site.server.server_port
    url, text = importer.fetch(
        f"http://no-such-name.invalid:{port}/",
        allowed=LOCAL["allowed"],
        resolver=resolver,
    )

    assert text == "<p>here" and asked == ["no-such-name.invalid"]
    assert site.requests[0][1]["Host"] == f"no-such-name.invalid:{port}"


def test_every_redirect_is_checked(site):
    site.redirects["/out"] = "http://internal.test/admin"
    seen = {"127.0.0.1": "127.0.0.1", "internal.test": "10.0.0.1"}

    with pytest.raises(importer.ImportFailed, match="not allowed"):
        importer.fetch(
            site.url("/out"),
            allowed=LOCAL["allowed"],
            resolver=lambda h, p: [seen[h]],
        )

    assert [path for path, _ in site.requests] == ["/out"]


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://example.test/"])
def test_a_redirect_cannot_change_scheme(site, target):
    site.redirects["/out"] = target

    with pytest.raises(importer.ImportFailed, match="Only http"):
        importer.fetch(site.url("/out"), **LOCAL)


def test_redirects_are_followed_without_cookies(site):
    site.redirects["/a"] = "/b"
    site.pages["/b"] = "done"

    url, text = importer.fetch(site.url("/a#part"), **LOCAL)

    assert (url, text) == (site.url("/b"), "done")
    assert not any("Cookie" in headers for _, headers in site.requests)


def test_a_redirect_loop_ends(site):
    site.redirects["/loop"] = "/loop"

    with pytest.raises(importer.ImportFailed, match="too many"):
        importer.fetch(site.url("/loop"), **LOCAL)

    assert len(site.requests) == importer.MAX_REDIRECTS + 1


def test_size_limit(site, monkeypatch):
    monkeypatch.setattr(importer, "MAX_BYTES", 1000)
    site.pages["/big"] = "x" * 1001

    with pytest.raises(importer.ImportFailed, match="too big"):
        importer.fetch(site.url("/big"), **LOCAL)


def test_time_limit(site):
    started = time.monotonic()

    with pytest.raises(importer.ImportFailed, match="too long"):
        importer.import_recipe(site.url("/trickle"), seconds=1, **LOCAL)

    assert time.monotonic() - started < 3


def test_errors_do_not_repeat_the_server(site):
    with pytest.raises(importer.ImportFailed) as error:
        importer.fetch(site.url("/nowhere"), **LOCAL)

    assert "secret" not in str(error.value)


def test_only_a_web_page_is_read(site):
    site.kind = "application/json"
    site.pages["/j"] = "{}"

    with pytest.raises(importer.ImportFailed, match="not a web page"):
        importer.fetch(site.url("/j"), **LOCAL)


# shapes that took quadratic time or memory
HOSTILE = {
    "unmatched end tags": lambda n: "<a>" * n + "</b>" * n,
    "nested properties": lambda n: (
        '<div itemscope itemtype="https://schema.org/Recipe">'
        + '<b itemprop="name">x<i></i>' * n
    ),
    "long text in nested properties": lambda n: (
        '<div itemscope itemtype="https://schema.org/Recipe">'
        + '<b itemprop="recipeIngredient">' * 300
        + "<i>word </i>" * n
    ),
    "many properties": lambda n: (
        '<div itemscope itemtype="https://schema.org/Recipe">'
        + '<meta itemprop="name" content="x">' * n
    ),
}


@pytest.mark.parametrize("n", [20_000, 150_000])
@pytest.mark.parametrize("shape", HOSTILE)
def test_hostile_markup_is_quick_and_small(shape, n):
    page = HOSTILE[shape](n)[: importer.MAX_BYTES]
    tracemalloc.start()
    started = time.monotonic()
    try:
        found = parser.parse(page)
        assert len(found["title"]) <= parser.TEXT_MAX
        assert len(found["ingredients"]) <= parser.MAX_ITEMS
    except parser.ParseFailed:
        pass
    took = time.monotonic() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    # tracing itself slows allocation severalfold
    assert took < 8 and peak < 100_000_000, (took, peak)
    started = time.monotonic()
    try:
        importer.read_page(page, time.monotonic() + 15)
    except importer.ImportFailed:
        pass
    assert time.monotonic() - started < 2


# markup the standard library itself takes quadratic time on: only killing works
@pytest.mark.parametrize("unit", ["<a x=y ", "<a b='", "<!--", "<a/"])
def test_a_page_that_stalls_the_parser_is_stopped_at_the_deadline(unit):
    page = unit * (importer.MAX_BYTES // len(unit))
    started = time.monotonic()

    with pytest.raises(importer.ImportFailed, match="too long|could not|No recipe"):
        importer.read_page(page, time.monotonic() + 1)

    assert time.monotonic() - started < 2


def test_the_handlers_keep_the_deadline():
    with pytest.raises(parser.ParseFailed, match="too long"):
        parser.parse("<p>x</p>" * 10, deadline=time.monotonic() - 1)


def test_the_parsing_process_is_given_no_settings(monkeypatch):
    seen = {}

    def run(args, **options):
        seen.update(options)
        raise OSError

    monkeypatch.setattr(importer.subprocess, "run", run)

    with pytest.raises(importer.ImportFailed, match="could not be read"):
        importer.read_page("x", time.monotonic() + 1)

    assert seen["env"] == {}


@pytest.mark.parametrize(
    "data",
    [
        {"author": "[" * 3000},
        {"author": 0, "recipeYield": 0},
    ],
)
def test_deeply_nested_values(data):
    nested = "[" * 3000 + "1" + "]" * 3000
    page = (
        '<script type="application/ld+json">{"@type": "Recipe", "name": "x",'
        f' "author": {nested}, "recipeYield": {nested},'
        f' "recipeInstructions": {nested}, "recipeIngredient": {nested}}}</script>'
    )
    try:
        assert importer.read_page(page, time.monotonic() + 10)["author"] == ""
    except importer.ImportFailed as error:
        assert "No recipe" in str(error)


@pytest.mark.parametrize(
    "line",
    ["9" * 400 + "/1 eggs", "1/" + "9" * 400 + " eggs", "9" * 400 + " eggs"],
)
def test_a_huge_number_is_not_a_quantity(line):
    assert parse_line(line) == (None, None, line)


@pytest.mark.parametrize("charset", ["punycode", "idna", "rot13", "nonsense", "utf-7"])
def test_odd_character_sets_are_refused(site, charset):
    site.kind = f"text/html; charset={charset}"
    site.pages["/c"] = "hello"

    with pytest.raises(importer.ImportFailed, match="character set"):
        importer.fetch(site.url("/c"), **LOCAL)


@pytest.mark.parametrize("charset", ["UTF-8", "latin1", "windows-1252", "us-ascii"])
def test_ordinary_character_sets_are_read(site, charset):
    site.kind = f"text/html; charset={charset}"
    site.pages["/c"] = "hello"

    assert importer.fetch(site.url("/c"), **LOCAL)[1] == "hello"


def test_a_redirect_to_nonsense(site):
    site.redirects["/out"] = "http://["

    with pytest.raises(importer.ImportFailed, match="bad redirect"):
        importer.fetch(site.url("/out"), **LOCAL)


def test_a_slow_name_lookup_is_given_up():
    started = time.monotonic()

    with pytest.raises(importer.ImportFailed, match="too long"):
        importer.fetch(
            "http://slow.test/",
            resolver=lambda h, p: time.sleep(10),
            deadline=time.monotonic() + 0.5,
        )

    assert time.monotonic() - started < 2


def test_every_checked_address_is_tried(site):
    site.pages["/"] = "here"
    port = site.server.server_port

    # nothing listens on ::1 for this server
    _, text = importer.fetch(
        f"http://two.test:{port}/",
        allowed=lambda a: True,
        resolver=lambda h, p: ["::1", "127.0.0.1"],
    )

    assert text == "here"


def test_one_import_at_a_time(site):
    with importer._one_at_a_time:
        with pytest.raises(importer.ImportFailed, match="Another import"):
            importer.import_recipe(site.url("/x"), seconds=0.2, **LOCAL)


def test_a_second_import_is_turned_away_at_once(site):
    started = time.monotonic()
    with importer._one_at_a_time:
        with pytest.raises(importer.ImportFailed, match="try again"):
            importer.import_recipe(site.url("/x"), **LOCAL)

    assert time.monotonic() - started < 1 and site.requests == []


def test_lone_surrogates_are_replaced():
    data = {
        "@type": "Recipe",
        "name": "a\ud800b",
        "author": "\udfff",
        "recipeIngredient": ["1 \ud800"],
        "recipeInstructions": "\ud800",
    }

    found = importer.read_page(ld_page(data), time.monotonic() + 10)

    assert found["title"] == "a?b" and found["ingredients"] == ["1 ?"]
    str(found).encode("utf-8")
