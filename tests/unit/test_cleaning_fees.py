"""The `[cleaning]` section: the agreed fee for a number of guests, and what is refused."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from rentalkit.config import DEFAULT_CONFIG_TOML, CleaningConfig, Config, load_config
from rentalkit.errors import ConfigError

ROOT = Path(__file__).resolve().parents[2]
NAS_EXAMPLE = ROOT / "deploy" / "nas" / "config.toml.example"


def loaded(tmp_path: Path, text: str) -> Config:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_without_the_section_no_rule_is_set() -> None:
    settings = Config().cleaning
    assert not settings.has_rule and settings.fee(2) is None
    assert settings.included_guests == 2 and settings.per_extra_guest == 0
    assert settings.counts == "departing" and settings.infants is False
    assert settings.tolerance == 0 and settings.day_first is True and settings.reader == "ocr"


def test_a_base_fee_with_a_supplement_for_each_guest_beyond_the_included_ones() -> None:
    rule = CleaningConfig(base=50, included_guests=2, per_extra_guest=10)
    assert rule.has_rule
    assert [rule.fee(n) for n in (1, 2, 3, 5)] == [50, 50, 60, 80]
    assert rule.fee(0) is None, "a booking without a number of guests has no expected fee"
    flat = CleaningConfig(base=45)
    assert [flat.fee(n) for n in (1, 2, 9)] == [45, 45, 45]


def test_tiers_take_the_smallest_listed_number_that_holds_the_party() -> None:
    rule = CleaningConfig(by_guests={2: 50, 4: 60}, per_extra_guest=15)
    assert [rule.fee(n) for n in (1, 2, 3, 4)] == [50, 50, 60, 60]
    assert [rule.fee(n) for n in (5, 6)] == [75, 90], "above the largest: one supplement each"
    assert rule.fee(0) is None
    assert CleaningConfig(by_guests={3: 55}).fee(8) == 55, "no supplement was agreed"


def test_tiers_win_over_the_base_fee() -> None:
    rule = CleaningConfig(base=10, included_guests=1, per_extra_guest=1, by_guests={2: 50})
    assert rule.fee(2) == 50 and rule.fee(4) == 52


def test_the_table_loads_from_toml_where_a_key_is_a_text(tmp_path) -> None:
    config = loaded(tmp_path, "[cleaning]\nper_extra_guest = 12.5\ntolerance = 0.1\n"
                              "[cleaning.by_guests]\n2 = 50\n4 = 60\n")
    assert config.cleaning.by_guests == {2: Decimal("50"), 4: Decimal("60")}
    assert all(isinstance(key, int) for key in config.cleaning.by_guests)
    assert config.cleaning.fee(5) == Decimal("72.5")
    assert config.cleaning.tolerance == Decimal("0.1"), "no binary noise of a float"
    assert config.cleaning.has_rule


def test_every_key_loads(tmp_path) -> None:
    config = loaded(tmp_path, '[cleaning]\nbase = 47.5\nincluded_guests = 3\n'
                              'per_extra_guest = "8"\ncounts = "arriving"\ninfants = true\n'
                              'tolerance = 2\nday_first = false\nreader = "ocr"\n')
    rule = config.cleaning
    assert rule.base == Decimal("47.5") and rule.fee(4) == Decimal("55.5")
    assert (rule.counts, rule.infants, rule.tolerance, rule.day_first) == (
        "arriving", True, 2, False)


@pytest.mark.parametrize(("text", "said"), [
    ("[cleaning.by_guests]\n0 = 50\n", "'0' is not a number of guests"),
    ("[cleaning.by_guests]\n51 = 50\n", "use a whole number from 1 to 50"),
    ("[cleaning.by_guests]\ntwo = 50\n", "'two' is not a number of guests"),
    ('[cleaning.by_guests]\n"2.5" = 50\n', "is not a number of guests"),
    ('[cleaning.by_guests]\n"-2" = 50\n', "is not a number of guests"),
    ("[cleaning.by_guests]\n2 = -1\n", "the fee for 2 guests is negative"),
    ('[cleaning.by_guests]\n2 = "fifty"\n', "the fee for 2 guests must be an amount"),
    ("[cleaning.by_guests]\n2 = true\n", "the fee for 2 guests must be an amount"),
    ("[cleaning]\nby_guests = 50\n", "must be a table"),
    ("[cleaning]\nbase = -5\n", "cleaning.base"),
    ('[cleaning]\nbase = "a lot"\n', "must be an amount"),
    ("[cleaning]\nbase = true\n", "must be an amount"),
    ("[cleaning]\nper_extra_guest = -1\n", "cleaning.per_extra_guest"),
    ("[cleaning]\ntolerance = -0.5\n", "cleaning.tolerance"),
    ("[cleaning]\nincluded_guests = -1\n", "cleaning.included_guests"),
    ("[cleaning]\nincluded_guests = 51\n", "cleaning.included_guests"),
    ('[cleaning]\ncounts = "both"\n', "cleaning.counts"),
    ('[cleaning]\nreader = "a friend"\n', "cleaning.reader"),
    ("[cleaning]\nbase_fee = 50\n", "cleaning.base_fee"),
])
def test_what_is_not_a_rule_is_refused_in_words(tmp_path, text: str, said: str) -> None:
    with pytest.raises(ConfigError) as caught:
        loaded(tmp_path, text)
    assert said in str(caught.value) and "invalid config" in str(caught.value)


def test_the_reader_is_one_of_two_and_the_model_only_when_it_is_written(tmp_path) -> None:
    assert loaded(tmp_path, "[cleaning]\n").cleaning.reader == "ocr", "without the line"
    assert loaded(tmp_path, '[cleaning]\nreader = "ocr"\n').cleaning.reader == "ocr"
    # The line alone switches no model on: which one reads is under [assistant].
    chosen = loaded(tmp_path, '[cleaning]\nreader = "assistant"\n')
    assert chosen.cleaning.reader == "assistant" and chosen.assistant.provider == "off"
    for other in ('"model"', '"anthropic"', '"OCR"', '""', "true"):
        with pytest.raises(ConfigError, match="cleaning.reader"):
            loaded(tmp_path, f"[cleaning]\nreader = {other}\n")


@pytest.mark.parametrize("source", ["default", "nas"])
def test_the_written_config_sets_no_rule_until_its_lines_are_uncommented(
        tmp_path, source: str) -> None:
    """A fee that nobody agreed would be compared with every statement, so the example
    numbers stay comments: taking the "#" away is what sets the rule."""
    text = DEFAULT_CONFIG_TOML if source == "default" else NAS_EXAMPLE.read_text("utf-8")
    assert "\n[cleaning]" in text
    config = loaded(tmp_path, text)
    assert not config.cleaning.has_rule and config.cleaning.reader == "ocr"

    with_base = text
    for line in ("base = 50", "included_guests = 2", "per_extra_guest = 10"):
        assert f"\n# {line}" in text, line
        with_base = with_base.replace(f"\n# {line}", f"\n{line}")
    rule = loaded(tmp_path, with_base).cleaning
    assert rule.has_rule and [rule.fee(n) for n in (2, 3, 4)] == [50, 60, 70]

    with_tiers = text
    for line in ("[cleaning.by_guests]", "2 = 50", "4 = 60"):
        assert f"\n# {line}\n" in text, line
        with_tiers = with_tiers.replace(f"\n# {line}\n", f"\n{line}\n")
    tiers = loaded(tmp_path, with_tiers)
    assert tiers.cleaning.by_guests == {2: 50, 4: 60} and tiers.cleaning.fee(3) == 60
    assert tiers.backend == "beds24", "the sections after it are still read"


def test_a_fixed_part_plus_an_amount_for_every_guest(tmp_path) -> None:
    """`included_guests = 0`: the fee as a cleaner writes it, 60+15 for one guest."""
    config = loaded(tmp_path, "[cleaning]\nbase = 60\nincluded_guests = 0\n"
                              "per_extra_guest = 15\n")
    settings = config.cleaning
    assert [settings.fee(number) for number in (1, 2, 3, 6)] == [75, 90, 105, 150]
    assert settings.fee(0) is None, "a booking without a number has no expected fee"
    # What the rule itself gives for no guest at all is the fixed part.
    assert settings.by_rule(0) == 60 and settings.by_rule(2) == 90
    assert CleaningConfig(by_guests={2: 50, 4: 60}).by_rule(0) == 50
    assert CleaningConfig().by_rule(3) is None
