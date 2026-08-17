"""Tests for time and date utilities."""

from datetime import datetime, timedelta

import pytest

from garmin_connect_mcp.time_utils import (
    format_date_for_api,
    get_range_description,
    get_today_date_string,
    get_week_ranges,
    parse_date_string,
    parse_time_range,
)


def _today():
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)


def test_parse_time_range_relative_days():
    """Test parsing a relative '7d' period."""
    start, end = parse_time_range("7d")
    today = _today()
    assert start == today - timedelta(days=7)
    assert end == today


def test_parse_time_range_ytd():
    """Test parsing 'ytd' returns start of the current year."""
    start, end = parse_time_range("ytd")
    today = _today()
    assert start == datetime(today.year, 1, 1)
    assert end == today


def test_parse_time_range_this_week():
    """Test parsing 'this-week' returns Monday of the current week."""
    start, end = parse_time_range("this-week")
    today = _today()
    assert start.weekday() == 0
    assert start <= today
    assert end == today


def test_parse_time_range_this_month():
    """Test parsing 'this-month' returns the first of the current month."""
    start, end = parse_time_range("this-month")
    today = _today()
    assert start == datetime(today.year, today.month, 1)
    assert end == today


def test_parse_time_range_this_year():
    """Test parsing 'this-year' returns January 1st of the current year."""
    start, end = parse_time_range("this-year")
    today = _today()
    assert start == datetime(today.year, 1, 1)
    assert end == today


def test_parse_time_range_absolute():
    """Test parsing an absolute 'YYYY-MM-DD:YYYY-MM-DD' range."""
    start, end = parse_time_range("2024-01-01:2024-01-31")
    assert start == datetime(2024, 1, 1)
    assert end == datetime(2024, 1, 31)


def test_parse_time_range_absolute_start_after_end():
    """Test that an absolute range with start after end raises ValueError."""
    with pytest.raises(ValueError, match="Invalid absolute date range format"):
        parse_time_range("2024-01-31:2024-01-01")


def test_parse_time_range_invalid_relative():
    """Test that a malformed relative period raises ValueError."""
    with pytest.raises(ValueError, match="Invalid relative period format"):
        parse_time_range("abcd")


def test_parse_time_range_invalid_format():
    """Test that an unrecognised period string raises ValueError."""
    with pytest.raises(ValueError, match="Invalid period format"):
        parse_time_range("nonsense")


def test_get_range_description_relative():
    """Test human-readable description for a relative period."""
    assert get_range_description("30d") == "Last 30 days"


def test_get_range_description_ytd():
    """Test human-readable description for 'ytd'."""
    year = datetime.now().year
    assert get_range_description("ytd") == f"Year to date ({year})"


def test_get_range_description_this_week():
    """Test human-readable description for 'this-week'."""
    assert get_range_description("this-week") == "This week"


def test_get_range_description_this_year():
    """Test human-readable description for 'this-year'."""
    year = datetime.now().year
    assert get_range_description("this-year") == f"Year {year}"


def test_get_range_description_absolute():
    """Test human-readable description for an absolute range."""
    description = get_range_description("2024-01-01:2024-01-10")
    assert description == "2024-01-01 to 2024-01-10 (10 days)"


def test_get_range_description_invalid_returns_input():
    """Test that an invalid period is returned unchanged instead of raising."""
    assert get_range_description("garbage") == "garbage"


def test_format_date_for_api():
    """Test formatting a datetime for Garmin Connect API calls."""
    assert format_date_for_api(datetime(2024, 3, 5)) == "2024-03-05"


def test_get_week_ranges_full_weeks():
    """Test splitting an exact two-week Monday-to-Sunday range."""
    weeks = get_week_ranges(datetime(2024, 1, 1), datetime(2024, 1, 14))
    assert weeks == [
        (datetime(2024, 1, 1), datetime(2024, 1, 7)),
        (datetime(2024, 1, 8), datetime(2024, 1, 14)),
    ]


def test_get_week_ranges_clamped_to_range():
    """Test that partial weeks at the edges are clamped to the given range."""
    weeks = get_week_ranges(datetime(2024, 1, 3), datetime(2024, 1, 10))
    assert weeks == [
        (datetime(2024, 1, 3), datetime(2024, 1, 7)),
        (datetime(2024, 1, 8), datetime(2024, 1, 10)),
    ]


def test_get_week_ranges_single_day():
    """Test a range spanning a single day."""
    weeks = get_week_ranges(datetime(2024, 1, 3), datetime(2024, 1, 3))
    assert weeks == [(datetime(2024, 1, 3), datetime(2024, 1, 3))]


def test_get_today_date_string():
    """Test that today's date string matches the current date."""
    assert get_today_date_string() == datetime.now().strftime("%Y-%m-%d")


def test_parse_date_string_today():
    """Test parsing the literal string 'today'."""
    assert parse_date_string("today") == _today()


def test_parse_date_string_yesterday():
    """Test parsing the literal string 'yesterday'."""
    assert parse_date_string("yesterday") == _today() - timedelta(days=1)


def test_parse_date_string_iso_date():
    """Test parsing a plain 'YYYY-MM-DD' string."""
    assert parse_date_string("2024-06-15") == datetime(2024, 6, 15)


def test_parse_date_string_iso_datetime_with_z():
    """Test parsing an ISO datetime string with a 'Z' suffix."""
    parsed = parse_date_string("2024-06-15T10:30:00Z")
    assert parsed.year == 2024
    assert parsed.month == 6
    assert parsed.day == 15
    assert parsed.hour == 10
    assert parsed.minute == 30


def test_parse_date_string_invalid():
    """Test that an unparsable date string raises ValueError."""
    with pytest.raises(ValueError, match="Invalid date format"):
        parse_date_string("not-a-date")
