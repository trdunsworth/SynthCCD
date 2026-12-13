"""Tests for the GenerationRequest dataclass and its validation."""
from pathlib import Path

import pytest

from synth911gen3.config import (
    DatabaseDialect,
    DatasetKind,
    GenerationRequest,
    IdFormat,
    OutputFormat,
)
from synth911gen3.exceptions import ValidationError


def test_generation_request_defaults() -> None:
    request = GenerationRequest()

    # Rows default to "unspecified" (None) and resolve to 10,000 without
    # population, or derive from population when set.
    assert request.rows is None
    assert request.resolved_rows() == 10_000
    assert request.area_query == "Kansas City, MO"
    assert request.output_format is OutputFormat.CSV
    assert request.dataset is DatasetKind.INCIDENTS
    assert request.id_format is IdFormat.INTEGER
    assert request.output_stem == "synthetic_911"
    assert request.max_memory_bytes is None


def test_queue_model_defaults_to_unspecified_opt_in() -> None:
    """Queue modelling is opt-in: an unspecified request defers to the realism
    config, whose own default is off (the tuned rates stand by default)."""
    from synth911gen3.realism_config import RealismConfig

    request = GenerationRequest()
    assert request.queue_model_enabled is None
    assert request.get_realism_config().phone_metrics["queue_model_enabled"] is False
    assert RealismConfig().phone_metrics["queue_model_enabled"] is False


def test_queue_model_request_flag_overrides_realism_config() -> None:
    """An explicit request value wins over the realism config."""
    on = GenerationRequest(queue_model_enabled=True)
    assert on.get_realism_config().phone_metrics["queue_model_enabled"] is True
    off = GenerationRequest(queue_model_enabled=False)
    assert off.get_realism_config().phone_metrics["queue_model_enabled"] is False


def test_queue_model_realism_config_respected_when_request_unset() -> None:
    """With no request flag, a realism config's queue setting governs."""
    from synth911gen3.realism_config import RealismConfig

    realism = RealismConfig()
    realism.phone_metrics["queue_model_enabled"] = True
    request = GenerationRequest(realism_config=realism)
    assert request.get_realism_config().phone_metrics["queue_model_enabled"] is True


@pytest.mark.parametrize("budget", [0, -5])
def test_max_memory_bytes_rejects_non_positive_values(budget: int) -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(max_memory_bytes=budget).validate()


def test_max_memory_bytes_accepts_positive_value_and_none() -> None:
    GenerationRequest(max_memory_bytes=1_048_576).validate()
    GenerationRequest(max_memory_bytes=None).validate()


@pytest.mark.parametrize("id_format", [IdFormat.INTEGER, IdFormat.GUID])
def test_generation_request_accepts_id_formats(id_format: IdFormat) -> None:
    assert GenerationRequest(id_format=id_format).id_format is id_format


@pytest.mark.parametrize(
    "stem", [".", "..", "a/b", "a\\b", "CON", "con.csv", "NUL", "COM1", "aux", "has\x00null"]
)
def test_output_stem_rejects_unsafe_values(stem: str) -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(output_stem=stem).validate()


@pytest.mark.parametrize(
    "output_dir", [Path("../outside"), Path("nested/../../escape"), Path("x\x00y")]
)
def test_output_dir_rejects_unsafe_values(output_dir: Path) -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(output_dir=output_dir).validate()


def test_output_dir_accepts_normal_paths(tmp_path: Path) -> None:
    request = GenerationRequest(output_dir=tmp_path / "exports", output_stem="kc_911")
    request.validate()
    assert request.output_dir == tmp_path / "exports"


def test_sqlite_output_format_requires_no_connection_params() -> None:
    request = GenerationRequest(rows=10, output_format=OutputFormat.SQLITE)
    request.validate()
    assert request.db_name == "synthetic_911.sqlite3"
    assert request.db_port is None


def test_sqlite_default_name_uses_output_stem() -> None:
    request = GenerationRequest(
        rows=10,
        output_format=OutputFormat.SQLITE,
        output_stem="kc_cad",
    )
    request.validate()
    assert request.db_name == "kc_cad.sqlite3"


def test_sqlite_explicit_db_name_is_preserved() -> None:
    request = GenerationRequest(
        rows=10,
        output_format=OutputFormat.SQLITE,
        db_name="warehouse.db",
    )
    request.validate()
    assert request.db_name == "warehouse.db"


def test_sqlite_dialect_enum_values() -> None:
    assert DatabaseDialect.SQLITE.value == "sqlite"
    assert OutputFormat.SQLITE.value == "sqlite"


def test_sqlite_dialect_override_defaults_file_name() -> None:
    request = GenerationRequest(
        rows=10,
        output_format=OutputFormat.DUCKDB,
        db_dialect=DatabaseDialect.SQLITE,
        output_stem="mixed",
    )
    request.validate()
    assert request.db_name == "mixed.sqlite3"


def test_sqlite_rejects_invalid_if_exists() -> None:
    request = GenerationRequest(
        rows=10,
        output_format=OutputFormat.SQLITE,
        db_if_exists="drop",
    )
    with pytest.raises(ValidationError, match="db_if_exists must be"):
        request.validate()


def test_sqlite_rejects_non_positive_batch_size() -> None:
    request = GenerationRequest(
        rows=10,
        output_format=OutputFormat.SQLITE,
        db_batch_size=0,
    )
    with pytest.raises(ValidationError, match="db_batch_size must be greater"):
        request.validate()


# ---------------------------------------------------------------------------
# PSAP agency filter
# ---------------------------------------------------------------------------


def test_psap_agency_defaults_to_all() -> None:
    request = GenerationRequest()
    assert request.psap_agency == "all"


@pytest.mark.parametrize("agency", ["all", "law", "fire", "ems", "fire_ems"])
def test_psap_agency_accepts_valid_values(agency: str) -> None:
    request = GenerationRequest(psap_agency=agency)
    assert request.psap_agency == agency


@pytest.mark.parametrize(
    "agency", ["ALL", "Law", "FIRE_ems", "  all  "],
)
def test_psap_agency_normalizes_case_and_whitespace(agency: str) -> None:
    """Validation normalizes before checking — case/whitespace variants should be accepted."""
    request = GenerationRequest(psap_agency=agency)
    request.validate()  # should not raise


@pytest.mark.parametrize("agency", ["invalid", "both", "police", "law_and_fire"])
def test_psap_agency_rejects_invalid_values(agency: str) -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(psap_agency=agency).validate()


# ---------------------------------------------------------------------------
# ISO week-based date selection (alternative to start_date/end_date)
# ---------------------------------------------------------------------------

def test_week_based_range_resolves_to_monday_sunday() -> None:
    """--year/--week resolves to Monday..Sunday of that ISO week."""
    from datetime import date

    request = GenerationRequest(year=2026, week=13)
    request.validate()
    assert request.resolved_start_date() == date.fromisocalendar(2026, 13, 1)
    assert request.resolved_end_date() == date.fromisocalendar(2026, 13, 7)
    # Monday is weekday 0, Sunday is weekday 6.
    assert request.resolved_start_date().weekday() == 0
    assert request.resolved_end_date().weekday() == 6


def test_explicit_dates_override_week_range() -> None:
    """Explicit start_date/end_date always win over the week spec."""
    from datetime import date

    request = GenerationRequest(
        year=2026,
        week=13,
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
    )
    request.validate()
    assert request.resolved_start_date() == date(2026, 3, 1)
    assert request.resolved_end_date() == date(2026, 3, 31)


def test_week_without_year_is_rejected() -> None:
    with pytest.raises(ValidationError, match="year must be set"):
        GenerationRequest(week=13).validate()


def test_year_without_week_is_rejected() -> None:
    """Year alone (no week, no explicit dates) is ambiguous and rejected."""
    with pytest.raises(ValidationError, match="week must be set"):
        GenerationRequest(year=2026).validate()


@pytest.mark.parametrize("week", [0, 54, -1])
def test_week_out_of_range_is_rejected(week: int) -> None:
    with pytest.raises(ValidationError, match="week must be between 1 and 53"):
        GenerationRequest(year=2026, week=week).validate()


def test_absent_week_for_year_rejected() -> None:
    """2021 has 52 ISO weeks; week 53 does not exist and must be rejected."""
    with pytest.raises(ValidationError, match="Invalid ISO week"):
        GenerationRequest(year=2021, week=53).validate()


def test_week_53_accepted_when_year_has_53_iso_weeks() -> None:
    """2026 has 53 ISO weeks, so week 53 is valid."""
    GenerationRequest(year=2026, week=53).validate()


def test_week_defaults_to_none() -> None:
    request = GenerationRequest()
    assert request.year is None
    assert request.week is None
