from datetime import date

import pytest

from dashsmith.filters import MAX_TEXT, PRESETS, Option, OptionList, preset_range, resolve
from dashsmith.registry import FilterDecl

TODAY = date(2026, 12, 9)
NO_OPTIONS = lambda *a: None  # noqa: E731


def test_last_12_months_is_inclusive():
    assert preset_range("last_12_months", TODAY) == (date(2025, 12, 10), date(2026, 12, 9))


@pytest.mark.parametrize(
    "name, expected",
    [
        ("last_7_days", (date(2026, 12, 3), TODAY)),
        ("last_30_days", (date(2026, 11, 10), TODAY)),
        ("last_90_days", (date(2026, 9, 11), TODAY)),
        ("this_month", (date(2026, 12, 1), date(2026, 12, 31))),
        ("last_month", (date(2026, 11, 1), date(2026, 11, 30))),
        ("this_year", (date(2026, 1, 1), date(2026, 12, 31))),
        ("last_year", (date(2025, 1, 1), date(2025, 12, 31))),
        ("year_to_date", (date(2026, 1, 1), TODAY)),
    ],
)
def test_presets(name, expected):
    assert preset_range(name, TODAY) == expected


def test_every_preset_is_computed():
    assert all(preset_range(p, TODAY)[0] <= preset_range(p, TODAY)[1] for p in PRESETS)


def test_month_arithmetic_clamps_the_day():
    assert preset_range("last_12_months", date(2028, 2, 29)) == (date(2027, 3, 1), date(2028, 2, 29))
    assert preset_range("last_month", date(2026, 3, 31)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert preset_range("last_month", date(2026, 1, 15)) == (date(2025, 12, 1), date(2025, 12, 31))


@pytest.mark.parametrize("raw", [[("year", "1999")], [("year", "abc")], [("year", "2025"), ("year", "2026")]])
def test_invalid_select_value_falls_back_to_latest(raw):
    decls = {"year": FilterDecl("year", "select", options_view="years", default="latest")}
    opts = lambda name, so_far: [Option(2024, "2024"), Option(2025, "2025"), Option(2026, "2026")]  # noqa: E731
    assert resolve(decls, raw, opts, TODAY).values == {"year": 2026}


def test_valid_select_value_is_converted_to_the_option_type():
    decls = {"year": FilterDecl("year", "select", options_view="years", default="latest")}
    opts = lambda name, so_far: [Option(2024, "2024"), Option(2025, "2025")]  # noqa: E731
    v = resolve(decls, [("year", "2024")], opts, TODAY)
    assert v.values == {"year": 2024} and v.types["year"] == ("int", False)


def test_first_default_takes_the_first_option():
    decls = {"s": FilterDecl("s", "select", options_view="v", default="first")}
    opts = lambda n, s: [Option("b", "b"), Option("a", "a")]  # noqa: E731
    assert resolve(decls, [], opts, TODAY).values == {"s": "b"}


def test_multi_select_keeps_only_allowed_values_and_caps_the_count():
    decls = {"state": FilterDecl("state", "select", multiple=True, options_view="states")}
    opts = lambda n, s: [Option("A", "A"), Option("B", "B")]  # noqa: E731
    query = [("state", "A"), ("state", "Z")] + [("state", "B")] * 5000
    assert resolve(decls, query, opts, TODAY).values == {"state": []}
    assert resolve(decls, [("state", "A"), ("state", "Z")], opts, TODAY).values == {"state": ["A"]}


def test_dependent_options_see_earlier_values():
    seen = []

    def opts(name, so_far):
        seen.append((name, dict(so_far)))
        return [Option("x", "x")]

    decls = {
        "state": FilterDecl("state", "select", multiple=True, values=("N", "S")),
        "unit": FilterDecl("unit", "select", multiple=True, options_view="units"),
    }
    resolve(decls, [("state", "N")], opts, TODAY)
    assert seen == [("unit", {"state": ["N"]})]


def test_date_range_binds_two_dates():
    decls = {"period": FilterDecl("period", "date-range", default="last_30_days")}
    v = resolve(decls, [("period", "2026-01-01..2026-03-31")], NO_OPTIONS, TODAY)
    assert v.binds == {"period_from": date(2026, 1, 1), "period_to": date(2026, 3, 31)}
    assert v.types == {"period_from": ("date", False), "period_to": ("date", False)}
    assert resolve(decls, [("period", "garbage")], NO_OPTIONS, TODAY).binds["period_from"] == date(2026, 11, 10)


def test_date_range_accepts_a_preset_and_rejects_a_reversed_range():
    decls = {"period": FilterDecl("period", "date-range", default="last_7_days")}
    assert resolve(decls, [("period", "this_year")], NO_OPTIONS, TODAY).binds["period_to"] == date(2026, 12, 31)
    assert resolve(decls, [("period", "2026-03-01..2026-01-01")], NO_OPTIONS, TODAY).binds["period_from"] == date(
        2026, 12, 3
    )


def test_text_over_200_characters_falls_back():
    decls = {"q": FilterDecl("q", "text", default="dflt")}
    assert resolve(decls, [("q", "x" * MAX_TEXT)], NO_OPTIONS, TODAY).values == {"q": "x" * MAX_TEXT}
    assert resolve(decls, [("q", "x" * (MAX_TEXT + 1))], NO_OPTIONS, TODAY).values == {"q": "dflt"}


def test_unknown_query_keys_are_ignored():
    decls = {"q": FilterDecl("q", "text")}
    v = resolve(decls, [("zzz", "1"), ("q", "a")], NO_OPTIONS, TODAY)
    assert v.values == {"q": "a"} and v.binds == {"q": "a"}


def test_number_and_date_have_types():
    decls = {
        "n": FilterDecl("n", "number"),
        "i": FilterDecl("i", "number", value="int"),
        "d": FilterDecl("d", "date"),
    }
    v = resolve(decls, [("n", "2.5"), ("i", "7"), ("d", "2026-02-03")], NO_OPTIONS, TODAY)
    assert v.values == {"n": 2.5, "i": 7, "d": date(2026, 2, 3)}
    assert v.types == {"n": ("float", False), "i": ("int", False), "d": ("date", False)}
    bad = resolve(decls, [("n", "nan"), ("i", "7.5"), ("d", "2026-13-01")], NO_OPTIONS, TODAY)
    assert bad.values == {"n": None, "i": None, "d": None}


def test_failed_options_use_static_default():
    decls = {"s": FilterDecl("s", "select", options_view="v", default="fallback")}
    v = resolve(decls, [("s", "anything")], NO_OPTIONS, TODAY)
    assert v.values == {"s": "fallback"} and v.public()[0]["options"] is None


def test_default_outside_the_options_is_unset():
    decls = {"s": FilterDecl("s", "select", options_view="v", default="gone")}
    assert resolve(decls, [], lambda n, s: [Option("a", "a")], TODAY).values == {"s": None}


def test_static_values_default_to_string():
    decls = {"s": FilterDecl("s", "select", multiple=True, values=(1, 2, 3))}
    v = resolve(decls, [("s", "2")], NO_OPTIONS, TODAY)
    assert v.values == {"s": ["2"]} and v.types["s"] == ("string", True)


def test_static_values_take_the_declared_type():
    decls = {"s": FilterDecl("s", "select", values=(1, 2), value="int")}
    assert resolve(decls, [("s", "2")], NO_OPTIONS, TODAY).values == {"s": 2}


def test_options_type_comes_from_the_first_option_then_the_declared_value():
    decls = {"s": FilterDecl("s", "select", options_view="v")}
    assert resolve(decls, [], lambda n, s: [Option(3, "3")], TODAY).types["s"] == ("int", False)
    assert resolve(decls, [], lambda n, s: [Option(3.5, "3.5")], TODAY).types["s"] == ("float", False)
    assert resolve(decls, [], lambda n, s: [Option("2026-01-02", "x")], TODAY).types["s"] == ("date", False)
    declared = {"s": FilterDecl("s", "select", options_view="v", value="string")}
    assert resolve(declared, [], lambda n, s: [Option(3, "3")], TODAY).types["s"] == ("string", False)


def test_an_empty_options_list_keeps_the_result_column_type():
    decls = {"s": FilterDecl("s", "select", multiple=True, options_view="v")}
    empty = OptionList(value_type="int")
    v = resolve(decls, [("s", "1")], lambda n, s: empty, TODAY)
    assert v.types["s"] == ("int", True) and v.values == {"s": []}
    assert resolve(decls, [], lambda n, s: [], TODAY).types["s"] == ("string", True)


def test_key_is_stable_across_value_order():
    decls = {"s": FilterDecl("s", "select", multiple=True, values=("a", "b", "c"))}
    one = resolve(decls, [("s", "c"), ("s", "a")], NO_OPTIONS, TODAY)
    two = resolve(decls, [("s", "a"), ("s", "c")], NO_OPTIONS, TODAY)
    assert one.values != two.values and one.key() == two.key()
    assert one.key() != resolve(decls, [("s", "a")], NO_OPTIONS, TODAY).key()


def test_key_uses_resolved_dates():
    decls = {"p": FilterDecl("p", "date-range", default="last_7_days")}
    assert resolve(decls, [], NO_OPTIONS, TODAY).key() != resolve(decls, [], NO_OPTIONS, date(2026, 12, 10)).key()


def test_public_lists_each_filter_with_its_value_and_options():
    decls = {
        "s": FilterDecl("s", "select", values=("a", "b"), label="Letter", default="b"),
        "p": FilterDecl("p", "date-range", default="last_7_days"),
        "d": FilterDecl("d", "date"),
    }
    out = resolve(decls, [("d", "2026-01-02")], NO_OPTIONS, TODAY).public()
    assert out[0] == {
        "name": "s",
        "type": "select",
        "multiple": False,
        "label": "Letter",
        "value": "b",
        "options": [{"value": "a", "label": "a"}, {"value": "b", "label": "b"}],
    }
    assert out[1]["value"] == "last_7_days" and out[1]["label"] == "p" and out[1]["options"] is None
    assert out[2]["value"] == "2026-01-02"


def test_options_see_the_binds_of_an_earlier_date_range():
    seen = []

    def opts(name, so_far):
        seen.append((name, dict(so_far)))
        return [Option("x", "x")]

    decls = {
        "period": FilterDecl("period", "date-range", default="last_7_days"),
        "unit": FilterDecl("unit", "select", options_view="units"),
    }
    resolve(decls, [("period", "2026-01-01..2026-03-31")], opts, TODAY)
    assert seen == [
        (
            "unit",
            {
                "period": "2026-01-01..2026-03-31",
                "period_from": date(2026, 1, 1),
                "period_to": date(2026, 3, 31),
            },
        )
    ]


def test_many_repeats_with_no_valid_value_fall_back_to_the_default():
    decls = {"s": FilterDecl("s", "select", multiple=True, values=("a",), default=["a"])}
    assert resolve(decls, [("s", "zzz")] * 5000, NO_OPTIONS, TODAY).values == {"s": ["a"]}


@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "Infinity"])
def test_non_finite_numbers_fall_back(text):
    decls = {"n": FilterDecl("n", "number", default=1)}
    assert resolve(decls, [("n", text)], NO_OPTIONS, TODAY).values == {"n": 1.0}


def test_an_impossible_date_falls_back():
    decls = {"d": FilterDecl("d", "date", default="2026-01-01")}
    assert resolve(decls, [("d", "2026-02-30")], NO_OPTIONS, TODAY).values == {"d": date(2026, 1, 1)}


def test_a_repeated_date_range_key_falls_back():
    decls = {"p": FilterDecl("p", "date-range", default="last_7_days")}
    v = resolve(decls, [("p", "this_year"), ("p", "last_year")], NO_OPTIONS, TODAY)
    assert v.values == {"p": "last_7_days"}


def test_unicode_text_is_accepted_as_given():
    decls = {"q": FilterDecl("q", "text")}
    assert resolve(decls, [("q", "Zürich ñ 東京 \U0001f600")], NO_OPTIONS, TODAY).values == {
        "q": "Zürich ñ 東京 \U0001f600"
    }


def test_a_multi_select_with_only_invalid_values_falls_back():
    decls = {"s": FilterDecl("s", "select", multiple=True, values=("a", "b"), default=["b"])}
    assert resolve(decls, [("s", "x"), ("s", "y")], NO_OPTIONS, TODAY).values == {"s": ["b"]}


def test_options_get_the_types_of_the_earlier_binds():
    seen = []

    def opts(name, so_far):
        seen.append(so_far.types)
        return OptionList([], "int")

    decls = {
        "period": FilterDecl("period", "date-range", default="last_7_days"),
        "year": FilterDecl("year", "select", options_view="years"),
        "unit": FilterDecl("unit", "select", multiple=True, options_view="units"),
    }
    resolve(decls, [], opts, TODAY)
    assert seen[1] == {"period_from": ("date", False), "period_to": ("date", False), "year": ("int", False)}


def test_public_gives_option_and_filter_values_as_text():
    big = 2**53 + 1
    decls = {
        "id": FilterDecl("id", "select", multiple=True, options_view="ids"),
        "one": FilterDecl("one", "select", options_view="ids", default="latest"),
        "n": FilterDecl("n", "number", value="int"),
    }
    ids = lambda name, so_far: OptionList(  # noqa: E731
        [Option(big, "big"), Option(2**63 - 1, None), Option(None, "nothing"), Option(7, "seven")], "int"
    )
    out = resolve(decls, [("id", str(big)), ("n", str(big))], ids, TODAY).public()
    assert out[0]["value"] == [str(big)]
    assert out[0]["options"] == [
        {"value": str(big), "label": "big"},
        {"value": str(2**63 - 1), "label": None},
        {"value": "7", "label": "seven"},
    ]
    assert out[1]["value"] == str(2**63 - 1)
    assert out[2]["value"] == str(big)


def test_an_empty_multi_select_key_means_everything_even_with_a_default():
    decls = {"s": FilterDecl("s", "select", multiple=True, values=("a", "b"), default=["a"])}
    assert resolve(decls, [("s", "")], NO_OPTIONS, TODAY).values == {"s": []}
    assert resolve(decls, [], NO_OPTIONS, TODAY).values == {"s": ["a"]}
    assert resolve(decls, [("s", ""), ("s", "b")], NO_OPTIONS, TODAY).values == {"s": ["b"]}
    assert resolve(decls, [("s", "zzz")], NO_OPTIONS, TODAY).values == {"s": ["a"]}
