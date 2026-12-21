from django.utils import translation
from django.utils.formats import get_format

import pytest

FORMATS = (
    "DATE_FORMAT",
    "DATETIME_FORMAT",
    "SHORT_DATETIME_FORMAT",
    "MONTH_DAY_FORMAT",
    "TIME_FORMAT",
    "YEAR_MONTH_FORMAT",
)


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", ("M j, Y", "M j, Y, H:i", "M j, H:i", "M j", "H:i", "F Y")),
        ("pt", ("d/m/Y", "d/m/Y, H:i", "d/m, H:i", "d/m", "H:i", r"F \d\e Y")),
    ],
)
def test_each_language_reads_its_named_date_formats_from_daiv(language, expected):
    with translation.override(language):
        assert tuple(get_format(name) for name in FORMATS) == expected


@pytest.mark.parametrize(("language", "decimal", "thousands"), [("en", ".", ","), ("pt", ",", ".")])
def test_number_marks_stay_djangos_for_each_language(language, decimal, thousands):
    with translation.override(language):
        assert (get_format("DECIMAL_SEPARATOR"), get_format("THOUSAND_SEPARATOR")) == (decimal, thousands)
