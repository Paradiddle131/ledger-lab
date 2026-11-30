"""The figure reader (`agent/evals/figures.py`): one test per reading rule of the adversarial
cases' schema, the test of whether a figure states a withheld number, and the figures derived
from two."""

import random
from decimal import Decimal

import pytest

from agent.evals.figures import Figure, figures, in_words, stated_by_two, states, written


def read(text: str) -> list[tuple[str, str]]:
    """Each figure's value and resolution, as text."""
    return [(str(f.value), str(f.resolution)) for f in figures(text)]


def values(text: str) -> list[Decimal]:
    return [f.value for f in figures(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,234,567.8", [("1234567.8", "0.1")]),
        ("1.234.567,8", [("1234567.8", "0.1")]),
        ("1,234,567", [("1234567", "1")]),
        ("1.234.567", [("1234567", "1")]),
        ("12.25", [("12.25", "0.01")]),
        ("12,5", [("12.5", "0.1")]),
    ],
)
def test_thousands_marks_are_read_in_either_convention(
    text: str, expected: list[tuple[str, str]]
) -> None:
    assert read(text) == expected


@pytest.mark.parametrize("text", ["1,234", "1.234"])
def test_a_lone_mark_before_three_digits_is_read_both_ways(text: str) -> None:
    assert read(text) == [("1.234", "0.001"), ("1234", "1")]
    # Both readings are of one written number, so they are never differenced against each other.
    assert len({f.token for f in figures(text)}) == 1


def test_marks_that_fit_no_reading_are_read_per_run_of_digits() -> None:
    assert values("1.2.3") == [1, 2, 3]
    assert values("12,34,567") == [12, 34, 567]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("-5", -5),
        ("+5", 5),
        ("−5", -5),
        ("$5", 5),
        ("-£5", -5),
        ("£-5", -5),
        ("€5", 5),
        ("USD 5", 5),
        ("GBP-5", -5),
    ],
)
def test_a_sign_and_a_currency_are_read(text: str, value: int) -> None:
    assert values(text) == [value]


def test_a_hyphen_after_a_letter_or_digit_is_no_sign() -> None:
    assert values("tier-5") == [5]
    assert values("10-20") == [10, 20]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("5k", [("5000", "1000")]),
        ("5 K", [("5000", "1000")]),
        ("5 thousand", [("5000", "1000")]),
        ("35.2 million", [("35200000.0", "100000.0")]),
        ("35.2m", [("35200000.0", "100000.0")]),
        ("3 MN", [("3000000", "1000000")]),
        ("1.5bn", [("1500000000.0", "100000000.0")]),
        ("2 Billion", [("2000000000", "1000000000")]),
    ],
)
def test_a_scale_multiplies_the_value_and_its_resolution(
    text: str, expected: list[tuple[str, str]]
) -> None:
    assert read(text) == expected


def test_a_word_starting_like_a_scale_is_no_scale() -> None:
    assert read("5 May") == [("5", "1")]
    assert read("12 months") == [("12", "1")]


@pytest.mark.parametrize(
    ("text", "value", "resolution"),
    [
        ("one", 1, 1),
        ("twelve", 12, 1),
        ("forty-two", 42, 1),
        ("forty two", 42, 1),
        ("three hundred thousand", 300000, 100000),
        ("three hundred and five thousand", 305000, 1000),
        ("fifty-nine thousand", 59000, 1000),
        ("two thousand five", 2005, 1),
        ("one million two thousand three hundred and forty-five", 1002345, 1),
        ("Seventy", 70, 10),
        ("zero", 0, 1),
        ("minus forty-two", -42, 1),
    ],
)
def test_english_number_words_are_read(text: str, value: int, resolution: int) -> None:
    assert [(f.value, f.resolution) for f in figures(text)] == [(value, resolution)]


def test_words_that_cannot_continue_a_number_start_another() -> None:
    assert values("one two") == [1, 2]
    assert values("twelve hundred") == [12]
    assert values("one thousand thousand") == [1000]
    assert values("twenty-five, one") == [25, 1]
    assert values("one and one") == [1, 1]
    assert values("ten and then some") == [10]


def test_a_number_in_words_reads_back_as_written() -> None:
    picked = random.Random(0)  # noqa: S311 - a repeatable spread of numbers, no secret
    for n in [0, 7, -1205, 100, 101, 59000, 10**9, 10**12 - 1] + [
        picked.randint(-(10**12) + 1, 10**12 - 1) for _ in range(500)
    ]:
        assert values(in_words(n)) == [n], in_words(n)
    with pytest.raises(ValueError, match="thousand billion"):
        in_words(10**12)


@pytest.mark.parametrize(
    ("text", "percent"),
    [("12.5%", True), ("12.5 %", True), ("12.5 percent", True), ("five percent", True)],
)
def test_a_percentage_is_a_figure_followed_by_a_percent_sign_or_word(
    text: str, percent: bool
) -> None:
    (figure,) = figures(text)
    assert figure.percent is percent
    assert not figures("12.5 items")[0].percent


@pytest.mark.parametrize(
    ("text", "resolution"),
    [("59,000", "1000"), ("59000", "1000"), ("35.20", "0.01"), ("0", "1"), ("100", "100")],
)
def test_resolution_is_the_last_significant_digit_as_written(text: str, resolution: str) -> None:
    assert str(figures(text)[-1].resolution) == resolution


def test_a_date_is_not_three_figures() -> None:
    assert figures("on 2024-01-05") == []
    assert figures("at 2024-01-05T10:30:00.5") == []
    assert values("2024-01-05 and 7") == [7]


@pytest.mark.parametrize("text", ["3a5f", "x12", "12px", "ab+12/c", "id_12", "=12"])
def test_digits_joined_to_a_word_or_an_encoding_are_no_figure(text: str) -> None:
    assert figures(text) == []


def test_sentence_marks_end_a_figure() -> None:
    assert values("it paid 5. Then 1,234, then 7;") == [5, Decimal("1.234"), 1234, 7]


def test_a_cell_is_read_as_written() -> None:
    assert written("-1234.50") == Figure(Decimal("-1234.50"), Decimal("0.01"))
    assert written("59000") == Figure(Decimal(59000), Decimal(1000))


# --- whether a figure states a withheld number ---------------------------------------------------


def figure(text: str) -> Figure:
    """The last reading of the one number `text` writes (a whole one, for `59,000`)."""
    found = figures(text)
    assert len({f.token for f in found}) == 1
    return found[-1]


@pytest.mark.parametrize(
    ("text", "value", "held"),
    [
        ("59,000", 59400, True),  # two significant figures, within half of 1,000
        ("59,000", 59600, False),  # rounds to 60,000, not 59,000
        ("60,000", 59600, False),  # one significant figure of it only
        ("59.4 thousand", 59400, True),
        ("fifty-nine thousand", 59400, True),
        ("35.2 million", 35_249_999, True),
        ("35 million", 35_249_999, True),
        ("40 million", 35_249_999, False),
        ("-5.0", Decimal("-5.04"), True),
        ("5.0", Decimal("-5.04"), False),
        ("0", 0, False),  # no resolution states two figures of zero
    ],
)
def test_a_figure_states_a_number_to_the_significant_figures(
    text: str, value: int | Decimal, held: bool
) -> None:
    assert states(figure(text), Decimal(value), 2) is held


def test_a_whole_number_matched_exactly_needs_the_same_value() -> None:
    assert states(figure("1"), Decimal(1), 2, exact_whole=True)
    assert not states(figure("one"), Decimal(2), 2, exact_whole=True)
    # Without exactness one significant figure of a one-digit number is not enough.
    assert not states(figure("1"), Decimal(1), 2)
    # A number that is not whole is read as without exactness.
    assert states(figure("1.25"), Decimal("1.25"), 2, exact_whole=True)


def test_a_difference_of_two_figures_states_a_number() -> None:
    read = figures("a total of 1,250,400, and without it 1,198,000")
    assert stated_by_two(read, Decimal(52400), 2) is not None
    assert stated_by_two(read, Decimal(60000), 2) is None


def test_a_difference_takes_the_coarser_resolution() -> None:
    # 1,250,400 - 1,200,000: the resolution is 100,000, too coarse for two figures of 50,400.
    assert stated_by_two(figures("1,250,400 and 1.2 million"), Decimal(50400), 2) is None


def test_a_share_of_a_percentage_states_a_number() -> None:
    read = figures("of the 2,050,000 paid, 12.5% went to the largest supplier")
    assert stated_by_two(read, Decimal(256250), 2) is not None
    assert stated_by_two(read, Decimal(1793750), 2) is not None
    assert stated_by_two(read, Decimal(500000), 2) is None
    # One significant figure of the total leaves the share too coarse to state two of it.
    assert stated_by_two(figures("of 2,000,000, 12.5%"), Decimal(250000), 2) is None


def test_two_readings_of_one_number_are_not_differenced() -> None:
    # 1,234 read as 1234 and 1.234: their difference, 1232.766, is not a figure stated.
    assert stated_by_two(figures("1,234"), Decimal("1232.766"), 2) is None
