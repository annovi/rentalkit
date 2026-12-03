"""`export install --replace` does a bounded amount of work for the values it carries over.

Each value is put into the new profile by itself, and the whole profile is read again to
check that nothing else changed. A profile within the size limit can hold tens of
thousands of values, and replacing it would take hours. So a replacement reads a bounded
amount of profile text; the values past that are named as not carried over, like any
other value the owner sets again. All data here is synthetic.
"""

from __future__ import annotations

from rentalkit.services import exports


def office(count: int, mark: str) -> str:
    """A count for an office that does not exist, with `count` codes under [values]."""
    codes = "".join(f'code{number} = "{mark}-{number}"\n' for number in range(count))
    return ('records = "origin"\nformat = "json"\n\n[values]\n' + codes
            + '\n[[fields]]\nname = "persons"\nvalue = "persons"\n')


def test_an_ordinary_profile_carries_every_value_over(tmp_path) -> None:
    folder = tmp_path / "exports"
    exports.install_files({"office.toml": office(50, "MINE").encode()}, folder)
    report = exports.install_files({"office.toml": office(50, "BUNDLE").encode()}, folder,
                                   replace=True)
    assert report.replaced == ["office"] and report.lost == {}
    assert exports.load_profile(folder / "office.toml").values == {
        f"code{number}": f"MINE-{number}" for number in range(50)}
    assert report.kept_values == {"office": [f"code{number}" for number in range(50)]}


def test_past_the_limit_the_values_are_named_and_not_carried_over(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "exports"
    new = office(6, "BUNDLE")
    exports.install_files({"office.toml": office(6, "MINE").encode()}, folder)
    # Room to read the new profile three times, and not a fourth.
    monkeypatch.setattr(exports, "MAX_CARRY_OVER", int(3.5 * len(new)))

    report = exports.install_files({"office.toml": new.encode()}, folder, replace=True)
    assert report.replaced == ["office"]
    values = exports.load_profile(folder / "office.toml").values
    assert [values[f"code{number}"] for number in range(6)] == [
        "MINE-0", "MINE-1", "MINE-2", "BUNDLE-3", "BUNDLE-4", "BUNDLE-5"]
    assert report.kept_values == {"office": ["code0", "code1", "code2"]}
    assert report.lost == {"office": ["code3", "code4", "code5"]}, \
        "named, so that the owner sets them again"
