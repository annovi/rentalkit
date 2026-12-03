"""The README section "Cleaning statement" and the example file are true of the code:
what the section quotes is read, loaded or run here."""

from __future__ import annotations

import re
import tomllib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from rentalkit import cli
from rentalkit.config import DEFAULT_CONFIG_TOML, CleaningConfig, Config
from rentalkit.errors import RentalkitError
from rentalkit.services import assistant, cleaning, idscan

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
EXAMPLE = ROOT / "docs" / "examples" / "cleaning" / "statement-example.csv"
TODAY = date(2026, 12, 3)


def section() -> str:
    start = README.index("\n### Cleaning statement\n")
    return README[start:README.index("\n### Everything at once\n", start)]


def test_the_section_has_the_name_the_texts_give_it() -> None:
    assert section()
    assert '(README, "Cleaning statement")' in cleaning.rule_in_words(Config())
    assert '(see README, "Cleaning statement")' in DEFAULT_CONFIG_TOML
    assert '(README, "Cleaning statement")' in (
        ROOT / "deploy" / "nas" / "config.toml.example").read_text(encoding="utf-8")


def test_every_command_of_the_group_is_shown() -> None:
    names = [command.name for command in cli.cleaning_app.registered_commands]
    assert names == ["import", "read", "check", "list", "show", "remove", "fees"]
    for name in names:
        assert f"\nrentalkit cleaning {name}" in section(), name
    for option in ("--out", "--month", "--replace", "--csv"):
        assert option in section()


def test_the_example_file_is_the_one_shown_and_reads_as_a_statement() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert f"```csv\n{text}```" in section()
    assert "(docs/examples/cleaning/statement-example.csv)" in section()
    draft = cleaning.parse_statement(text, month=None, day_first=True, today=TODAY)
    assert (len(draft.lines), draft.month, draft.notices) == (6, "2026-11", ())
    assert draft.stated_total == draft.total == Decimal("330.00")
    # Its amounts are those of the first rule the section shows.
    rule = CleaningConfig(base=50, included_guests=2, per_extra_guest=10)
    assert [line.amount for line in draft.lines if line.guests] == [
        rule.fee(line.guests) for line in draft.lines if line.guests]


def test_the_sheet_that_is_shown_is_taken_as_it_stands() -> None:
    sheet = re.search(r"taken as it stands:.*?```\n(.*?)```", section(), re.S)[1]
    draft = cleaning.parse_statement(sheet, month=None, day_first=True, today=TODAY)
    assert [cleaning.shown_amount(line) for line in draft.lines] == [
        "75.00 (60+15)", "90.00 (60+30)", "75.00 (60+15)"]
    assert draft.stated_total == draft.total == 240 and draft.month == "2026-11"
    assert "(`75.00 (60+15)`)" in section()


def test_the_lines_the_section_quotes_are_read_or_refused_as_it_says() -> None:
    text = " ".join(section().split())
    assert "and a note: `3/11 - 75 - 2 guests - late checkout`." in text
    [line] = cleaning.parse_statement("3/11 - 75 - 2 guests - late checkout", month="2026-11",
                                      day_first=True, today=TODAY).lines
    assert (line.amount, line.guests, line.note) == (75, 2, "late checkout")
    assert "could be the amount, like `3/11 75 2`, is refused" in text
    with pytest.raises(cleaning.StatementError, match="write the amount with its currency"):
        cleaning.parse_statement("3/11 75 2", month="2026-11", day_first=True, today=TODAY)
    # What a reading of a picture does with such a line is in the tests of the picture.
    assert "could be the amount is pointed out: the reading takes the last one." in text
    # The other lines the section says are refused, each for the reason it gives.
    assert "word for the guests when either could be their number (`3/11 50 pers 2`), and " \
           "a sum written with a result it does not add up to (`3/11 60+15 = 80`)." in text
    for line, why in (("3/11 50 pers 2", "a number stands on either side"),
                      ("3/11 60+15 = 80", "which it does not add up to"),
                      ("3/11 6O", '"6O" is not a number'),
                      ("3/11 75 " + "x" * 500, "is longer than 500 characters")):
        with pytest.raises(cleaning.StatementError, match=why):
            cleaning.parse_statement(line, month="2026-11", day_first=True, today=TODAY)
    assert "A letter among the digits (`6O`) is refused, as is a line longer than " \
           f"{cleaning.MAX_LINE_LENGTH} characters." in text
    # Thousands, and the notice that names the first amount read that way.
    assert "so `30.500` is 30500.00: a notice names the first amount read that way" in text
    draft = cleaning.parse_statement("3/11 30.500", month="2026-11", day_first=True,
                                     today=TODAY)
    assert draft.lines[0].amount == 30500
    assert any("the first of them is 30500.00" in notice for notice in draft.notices)
    # A decimal comma in a file separated by commas.
    assert "(`62,50`) falls into two cells" in text
    draft = cleaning.parse_statement("3/11/2026,62,50\n8/11/2026,62,50\n", month="2026-11",
                                     day_first=True, today=TODAY)
    assert any("separate the columns with a semicolon" in notice for notice in draft.notices)


def test_what_the_section_says_of_headers_titles_and_months_is_what_is_done() -> None:
    text = " ".join(section().split())
    read = dict(day_first=True, today=TODAY)
    assert "the one called `total` is taken as what a cleaning costs, with a notice" in text
    draft = cleaning.parse_statement("date;fee;extra fee;total\n3/11/2026;60;15;75\n",
                                     month=None, **read)
    assert draft.lines[0].amount == 75
    assert 'The amount of each line was taken from the column "total".' in draft.notices
    assert "without such a column the file is refused" in text
    with pytest.raises(cleaning.StatementError, match="more than one column for the amount"):
        cleaning.parse_statement("date;fee;price\n3/11/2026;60;75\n", month=None, **read)
    assert "Lines before the first line with a number, such as a title, are left out" in text
    draft = cleaning.parse_statement("Cleaning in November\n3/11 75\n", month=None, **read)
    assert len(draft.lines) == 1 and any("Left out" in notice for notice in draft.notices)
    assert "A month you give in which none of the lines falls is refused as well" in text
    with pytest.raises(RentalkitError, match="none of the 1 line"):
        cleaning.parse_statement("3/10/2026 75\n", month="2026-11", **read)
    assert f"more than {cleaning.LONG_AGO_DAYS} days back, a notice says which month" in text
    assert "the error names the first ten such rows and counts the rest." in text
    with pytest.raises(cleaning.StatementError) as refused:
        cleaning.parse_statement("date;amount\n" + "3/11/2026;much\n" * 12, month="2026-11",
                                 **read)
    assert str(refused.value).count("\n  line ") == 10 and "and 2 more" in str(refused.value)


def test_what_the_section_says_of_files_is_what_is_done() -> None:
    text = " ".join(section().split())
    assert 'The file is text in UTF-8, which a spreadsheet writes as "CSV UTF-8".' in text
    assert cleaning.decode_text("3/11;75;;caf\xe9".encode()) == ("3/11;75;;caf\xe9", None)
    assert '"CSV" (Windows-1252) is read as well, with a notice' in text
    decoded, notice = cleaning.decode_text("3/11;75;;caf\xe9".encode("cp1252"))
    assert decoded == "3/11;75;;caf\xe9" and notice.startswith("The file is not UTF-8")
    assert 'so is its "Unicode text" (UTF-16)' in text
    assert cleaning.decode_text("3/11\t75".encode("utf-16")) == ("3/11\t75", None)
    assert "A workbook (`.xlsx`, `.xls`, `.ods`) is refused with what to do" in text
    with pytest.raises(RentalkitError, match="this is a workbook"):
        cleaning.decode_text(b"PK\x03\x04 and the rest of it")
    assert "A file that exists is not written over." in text
    assert "On the screen the table needs about 150 columns" in text
    assert "as rows named `note` the sentences the check ends with" in text
    assert cleaning.NOTE_ROW == "note" and cleaning.OWN_TOTAL_ROW == "statement's own total"
    assert f"A picture of more than {idscan.MAX_PIXELS // 1_000_000} million pixels is " \
           "refused with its size" in text


def test_the_three_forms_of_the_fee_load_and_give_what_the_text_says() -> None:
    fee = section()[section().index("**The fee.**"):]
    blocks = [tomllib.loads(block) for block in re.findall(r"```toml\n(.*?)```", fee, re.S)]
    rules = [Config(**block).cleaning for block in blocks]
    assert [[rule.fee(number) for number in (1, 2, 3, 4, 5)] for rule in rules] == [
        [50, 50, 60, 70, 80], [75, 90, 105, 120, 135], [50, 50, 60, 60, 60]]
    assert "(60 plus 15 for" in section()


def test_the_numbers_the_section_gives_are_those_of_the_code() -> None:
    text = " ".join(section().split())
    assert f"at most {cleaning.NO_STAY_DAYS} days earlier" in text
    assert f"more than {cleaning.MAX_DAYS_FROM_MONTH} days from that month" in text
    assert cleaning.LINES_FOR_A_USUAL_FEE == 3 and "which takes three lines" in text
    assert cleaning.LAST_DAYS == 3 and "in the last three days" in text
    for status in cleaning.STATUSES:
        assert f"`{status}`" in text or f"*{status}*" in text, status


def test_the_keys_of_the_section_are_under_configure() -> None:
    start = README.index("\n## Configure\n")
    block = README[README.index("[cleaning] ", start):README.index("[beds24]", start)]
    for key in CleaningConfig.model_fields:
        assert re.search(rf"^#? ?\[?(cleaning\.)?{key}\b", block, re.M), key
    loaded = Config(**tomllib.loads(block)).cleaning
    assert loaded == CleaningConfig(), "the block shows the defaults"


def test_the_page_the_routine_the_layout_and_the_privacy_name_it() -> None:
    assert "\n| Cleaning | The agreed fee in words;" in README
    assert "; who reads a picture and where it goes for that; the stored statements;" in README
    assert "Web: *Cleaning*; `rentalkit cleaning read`, `rentalkit cleaning import` |" in README
    assert "cleaning (the cleaner's statement and its check)" in README
    assert ("- A picture of a cleaner's statement is not kept: no file of it stays, and "
            "nothing of it goes into the database or a log.") in README
    # That the page does so, whatever the size of the picture, is in the tests of the page.
    assert ("`rentalkit cleaning read` holds it in memory only, and so does the web page: what "
            "is sent through the forms of the *Cleaning* page is never put into a temporary "
            "file.") in README
    assert ("- The web pages read nothing of a form before the login is known.") in README
    assert "The stored lines hold days, amounts and notes, and no guest data." in README


def picture_part() -> str:
    text = section()
    return text[text.index("**A picture.**"):text.index("**How a line finds its stay.**")]


def with_provider(config: Config, provider: str) -> Config:
    return config.model_copy(update={
        "assistant": config.assistant.model_copy(update={"provider": provider})})


def test_the_section_says_who_reads_a_picture_with_each_setting() -> None:
    rows = [line for line in picture_part().splitlines()
            if line.startswith(("| `ocr`", "| `assistant`"))]
    assert [row.split(" | ")[0] for row in rows] == [
        "| `ocr` (default)", '| `assistant` with `provider = "local"`',
        '| `assistant` with `provider = "anthropic"`', '| `assistant` with `provider = "off"`']
    assert [row.split(" | ")[-1] for row in rows] == [
        "Nothing. |", "A request to that server, and nothing beyond it. |",
        "A request to Anthropic, outside your network. |", "Nothing. |"]
    # Without the line, and with a provider chosen all the same, a picture stays here.
    assert CleaningConfig().reader == "ocr"
    for provider in ("off", "local", "anthropic"):
        chosen = with_provider(Config(), provider)
        assert not cleaning.read_by_model(chosen)
        assert cleaning.where_read(chosen) == "on this machine"
    # The block that is shown switches the model on, and says where the picture goes.
    [block] = re.findall(r"```toml\n(.*?)```", picture_part(), re.S)
    config = Config(**tomllib.loads(block))
    assert (config.cleaning.reader, config.assistant.provider) == ("assistant", "local")
    assert cleaning.read_by_model(config) and config.assistant.model
    assert cleaning.where_read(config).endswith(
        f"it goes to the local model server at {config.assistant.base_url}; nothing leaves it")
    assert cleaning.where_read(with_provider(config, "anthropic")).endswith(
        "it goes to Anthropic (the Claude API), outside your network")
    with pytest.raises(RentalkitError) as caught:
        cleaning.where_read(with_provider(config, "off"))
    assert "[cleaning]" in str(caught.value) and "[assistant]" in str(caught.value), (
        "the error names the two settings")


def test_the_section_promises_nothing_for_handwriting_read_by_the_recogniser() -> None:
    """It once said that neatly written sheets are read well, which nothing supports."""
    text = " ".join(picture_part().split())
    assert ("With `ocr`, printed sheets are read well; handwriting, also neat handwriting, "
            "often is not, and then typing the few lines is quicker.") in text
    assert "neatly written" not in text


def test_what_the_section_says_of_the_request_is_what_the_code_sends() -> None:
    """The shape of the request itself, key by key, is in the tests of the model reader."""
    text = " ".join(picture_part().split())
    assert cleaning.MAX_SIDE_SENT == 2000 and "its longer side is at most 2000 pixels" in text
    assert "written again as a JPEG that holds the pixels alone" in text
    assert "Of a PDF the first page is sent." in text
    assert ("Next to the name of the model and the technical settings of a request, it holds "
            "two things and no more:") in text
    assert "No stay, no guest, no agreed fee and no file name is in it." in text
    # The instructions are a fixed text; what is added to them is the way dates are
    # written and the month, or today.
    assert "{" not in cleaning.READING_PROMPT
    month = cleaning._reading_request(Config(), "2026-11", TODAY)
    today = cleaning._reading_request(Config(), None, TODAY)
    assert "The statement is of 2026-11" in month and str(TODAY) not in month
    assert f"Today is {TODAY}" in today and "written day first" in today
    assert ("with how your sheets write a date (`day_first`) and the month you gave (with "
            "`--month`, or in the form of the page), or today's date without one.") in text
    assert "above the button *Read the file*" in text
    assert "whatever else it wrote is listed as not understood" in text
    assert "(`tesseract` is not needed)" in text


def test_the_other_places_that_speak_of_the_reader_say_the_same() -> None:
    assert ("A picture is read on your own machine, or by the model of the reply assistant when "
            "you choose that in the config file.") in README
    start = README.index("\n## Configure\n")
    block = README[README.index("[cleaning] ", start):README.index("[beds24]", start)]
    assert ("# assistant = the model of [assistant], and the picture is\n"
            "                              # sent to it (see \"Cleaning statement\")") in block
    reply = " ".join(README[README.index("\n### Reply assistant\n"):
                            README.index("\n### Invoices\n")].split())
    assert ('with `reader = "assistant"` under `[cleaning]`, a picture of the cleaner\'s '
            "statement that you hand in to be read") in reply
    assert "Without that line no picture goes to a model, whatever the provider." in reply
    assert "`rentalkit assistant status` shows which of the two it is." in reply
    privacy = README[README.index("\n## Security and privacy\n"):README.index("\n## Layout\n")]
    assert ("- Guest documents are read on your own machine. No image, no recognised text and "
            "no guest record is sent to any service, including the reply assistant, whatever "
            "the settings.") in privacy
    [bullet] = [line for line in privacy.splitlines() if line.startswith("- Who reads that")]
    for said in (
            'With `reader = "ocr"`, the default, it is read on your own machine and nothing '
            "leaves it.",
            'With `reader = "assistant"` one request goes to the model of `[assistant]`: to '
            'your own model server with `provider = "local"`, to Anthropic with `provider = '
            '"anthropic"`; with `provider = "off"` the picture is refused and nothing is sent.',
            f"scaled down to at most {cleaning.MAX_SIDE_SENT} pixels on its longer side",
            "written again as a JPEG without the place, time and device a photo carries",
            "(of a PDF the first page)",
            "It holds no stay, no guest, no agreed fee and no file name.",
            "The command and the page say where the picture goes before it is sent",
            "It is the only picture that can go to a model."):
        assert said in bullet, said
    # What the status of the assistant calls the two.
    assert assistant.destination(Config(), picture=True) == "nowhere: the reply assistant is off"


def test_the_example_is_the_only_csv_file_git_keeps_in_its_folder() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "*.csv" in lines and "!docs/examples/cleaning/statement-example.csv" in lines
    assert [line for line in lines if line.startswith("!") and "cleaning" in line] == [
        "!docs/examples/cleaning/statement-example.csv"]
