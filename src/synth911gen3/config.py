"""Runtime generation request and output-format configuration.

:class:`GenerationRequest` is the single in-memory description of what a
generation run should produce — row count, area, format, dataset, date
range, seed, personnel pools, realism overrides, and database-export
options. Every entry point (CLI, TUI, params files, REST API) builds one
of these and hands it to :class:`synth911gen3.app.Synth911Application`.

The enums used across the CLI flags, params files, and REST payloads live
in :mod:`synth911gen3.constants`; the shared validation rules (output
paths, PSAP agency, date ranges, database options) live in
:mod:`synth911gen3.validation` and are applied by both this runtime layer
and the pydantic public contract in :mod:`synth911gen3.schema`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import validation
from .constants import (
    DEFAULT_AREA_QUERY,
    DEFAULT_COUNTRY,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_OUTPUT_STEM,
    DEFAULT_PSAP_AGENCY,
    DEFAULT_ROWS,
    DatabaseDialect,
    DatasetKind,
    IdFormat,
    OutputFormat,
)
from .emergency_numbers import EmergencyNumber, resolve_emergency_numbers
from .exceptions import ValidationError
from .realism_config import RealismConfig
from .shifts import SHIFT_PRESETS


@dataclass(slots=True)
class GenerationRequest:
    """Everything needed to run one generation, with defaults.

    Defaults match the CLI defaults: Kansas City MO, CSV output, incidents
    only, integer IDs, seed 911. Row counts default to 10,000 unless
    ``population`` is set (deriving rows from service-area population) — see
    :meth:`resolved_rows` for the full rows/population precedence. Optional
    values (``None``) mean "use the built-in default" and are resolved lazily
    by the ``resolved_*`` methods.
    """

    # Incident row count. ``None`` (the default) means "not specified": the
    # count is derived from ``population`` when set, else DEFAULT_ROWS.
    # Any explicit value — from --rows, a params file, the TUI, or the API —
    # always wins over population derivation (manual/synthetic-training mode).
    rows: int | None = None
    area_query: str = DEFAULT_AREA_QUERY
    output_format: OutputFormat = OutputFormat.CSV
    dataset: DatasetKind = DatasetKind.INCIDENTS
    id_format: IdFormat = IdFormat.INTEGER
    output_dir: Path = Path(DEFAULT_OUTPUT_DIR)
    output_stem: str = DEFAULT_OUTPUT_STEM
    start_date: date | None = None
    end_date: date | None = None
    # ISO week alternative to start_date/end_date. When set, the resolved
    # range covers Monday through Sunday of that ISO week in the given year.
    # Explicit start_date/end_date always win over the week spec.
    year: int | None = None
    week: int | None = None
    seed: int = 911
    calltaker_pool_size: int = 12
    dispatcher_pool_size: int = 10
    shift_preset: str | None = None
    # Queue modelling (Erlang-C / Erlang-A). When enabled, staffing (calltakers
    # per shift) drives answer-time percentages and abandoned-call counts in the
    # hourly phone-metrics generator. Opt-in by design (see REALISMGUIDE):
    # ``None`` (the default) leaves the realism config's
    # ``phone_metrics.queue_model_enabled`` in charge — itself off by default —
    # while an explicit True/False here overrides it.
    queue_model_enabled: bool | None = None
    realism_config: RealismConfig | None = None
    realism_config_path: Path | None = None
    max_memory_bytes: int | None = None
    # Population of the service area. When set (and ``rows`` is omitted),
    # both incident rows and phone-metrics volume derive from population via
    # the tiered ``population_rates`` realism section. When ``rows`` is also
    # given, rows win for incidents while population still drives phone
    # volume (documented precedence — see ``resolved_rows``).
    population: int | None = None
    # Tracks how population was resolved: "" (not set), "explicit" (user-provided),
    # or "nominatim" (auto-resolved from OSM extratags).
    population_source: str = ""
    # Auto-switch to Parquet when row count exceeds this threshold.
    # Set to 0 to disable auto-switching (always use the explicit format).
    # Set to None to use the default threshold (100000).
    auto_parquet_threshold: int | None = None
    # PSAP agency filter — restricts which agencies appear in the output.
    # Valid values: "all", "law", "fire", "ems", "fire_ems".
    psap_agency: str = DEFAULT_PSAP_AGENCY
    # Emergency-number registry selection
    country: str = DEFAULT_COUNTRY
    emergency_numbers: str | None = None
    include_10_digit_emergency: bool = False
    # When True and dataset=ALL, add an ``events_created`` column to the
    # hourly call counts showing how many incidents fell into each hour.
    include_event_counts: bool = False
    # Optional path to an existing incidents file (CSV/Parquet) to derive
    # hourly event counts from (events_created, events_closed, events_remaining,
    # open_incidents). Used with dataset=phone to add workflow columns without
    # generating incidents.
    incidents_input: Path | None = None
    # Database export options
    db_dialect: DatabaseDialect | None = None
    db_host: str | None = None
    db_port: int | None = None
    db_name: str | None = None
    db_user: str | None = None
    db_password: str | None = None
    db_table_incidents: str = "incidents"
    db_table_phone: str = "hourly_call_counts"
    db_schema: str | None = None
    db_batch_size: int = 10000
    db_if_exists: str = "append"  # "append", "replace", "fail"
    db_create_indexes: bool = True

    def resolved_rows(self) -> int:
        """Effective incident row count under the rows/population precedence.

        Explicit ``rows`` always wins. Otherwise, when ``population`` is set,
        rows derive from population (``incidents_per_1000_yearly`` scaled to
        the requested date range, at least 1). With neither set, DEFAULT_ROWS.
        Phone-metrics volume follows the same precedence independently: an
        explicit ``rows`` never suppresses population-driven phone volume —
        only the incident count is manual in that case.
        """
        if self.rows is not None:
            return self.rows
        if self.population is not None:
            realism = self.get_realism_config()
            days = (self.resolved_end_date() - self.resolved_start_date()).days + 1
            derived = round(
                self.population
                / 1_000.0
                * realism.incidents_per_1000_yearly()
                * days
                / 365.0
            )
            return max(1, derived)
        return DEFAULT_ROWS

    def resolved_output_format(self) -> OutputFormat:
        """Effective output format under the auto-parquet-threshold logic.

        When ``auto_parquet_threshold`` is set (or defaults to 100000) and
        the resolved row count exceeds it, the format automatically switches
        to Parquet for better compression and performance. Set threshold to
        0 to disable auto-switching (always use the explicit format).
        """
        threshold = self.auto_parquet_threshold
        if threshold is None:
            threshold = 100_000  # Default threshold

        # If threshold is 0 or negative, disable auto-switching
        if threshold <= 0:
            return self.output_format

        # Only auto-switch from CSV to Parquet (not from other formats)
        if self.output_format != OutputFormat.CSV:
            return self.output_format

        # Check if row count exceeds threshold
        row_count = self.resolved_rows()
        if row_count >= threshold:
            return OutputFormat.PARQUET

        return self.output_format

    def resolved_start_date(self) -> date:
        """Effective start date.

        Precedence: explicit ``start_date`` > ISO-week Monday > Jan 1 of this year.
        """
        if self.start_date is not None:
            return self.start_date
        if self.year is not None and self.week is not None:
            return date.fromisocalendar(self.year, self.week, 1)
        today = date.today()  # noqa: DTZ011
        return date(today.year, 1, 1)

    def resolved_end_date(self) -> date:
        """Effective end date.

        Precedence: explicit ``end_date`` > ISO-week Sunday > Dec 31 of this year.
        """
        if self.end_date is not None:
            return self.end_date
        if self.year is not None and self.week is not None:
            return date.fromisocalendar(self.year, self.week, 7)
        today = date.today()  # noqa: DTZ011
        return date(today.year, 12, 31)

    def get_realism_config(self) -> RealismConfig:
        """Resolve the realism config: explicit object, YAML path, or defaults.

        When the request sets ``queue_model_enabled`` explicitly, it is applied
        over the resolved config's ``phone_metrics`` so the caller-supplied
        staffing preference takes effect regardless of which realism config
        (or none) is in use. When it is ``None`` (the default), the realism
        config's own value governs — off by default, so the tuned answer-time
        and abandonment rates stand unless the caller opts in.
        """
        if self.realism_config is not None:
            config = self.realism_config
        elif self.realism_config_path is not None:
            config = RealismConfig.from_yaml(self.realism_config_path)
        else:
            config = RealismConfig()
        if self.queue_model_enabled is not None:
            config.phone_metrics["queue_model_enabled"] = self.queue_model_enabled
        return config

    def resolved_emergency_numbers(self) -> list[EmergencyNumber]:
        """Resolve the emergency-number registry for the request's country."""
        return resolve_emergency_numbers(
            self.country, self.emergency_numbers, self.include_10_digit_emergency
        )

    def validate(self) -> None:
        """Validate the request, raising :class:`ValidationError` on any problem.

        Checks row counts, output paths, personnel pools, date ordering,
        shift-preset names, emergency-number overrides, realism config,
        and database options (for database formats). The shared rules for
        output paths, PSAP agency, dates, and database options come from
        :mod:`synth911gen3.validation`, which the pydantic models in
        :mod:`synth911gen3.schema` also apply.
        """
        if self.population is not None and self.population <= 0:
            raise ValidationError("population must be greater than zero when set.")
        if self.population is not None and not self.population_source:
            self.population_source = "explicit"
        if self.rows is not None and self.rows <= 0:
            raise ValidationError("rows must be greater than zero.")
        if self.week is not None:
            if self.year is None:
                raise ValidationError("year must be set when week is specified.")
            if not (1 <= self.week <= 53):
                raise ValidationError("week must be between 1 and 53.")
            try:
                date.fromisocalendar(self.year, self.week, 1)
            except ValueError as exc:
                raise ValidationError(
                    f"Invalid ISO week {self.week} for year {self.year}: {exc}"
                ) from exc
        if self.year is not None and self.week is None and self.start_date is None and self.end_date is None:
            # year alone with no other date spec is ambiguous — require week.
            # (If explicit dates are set, year/week are ignored entirely.)
            raise ValidationError("week must be set when year is specified without explicit dates.")
        if not self.area_query.strip():
            raise ValidationError("area_query must not be empty.")
        if self.calltaker_pool_size <= 0:
            raise ValidationError("calltaker_pool_size must be greater than zero.")
        if self.dispatcher_pool_size <= 0:
            raise ValidationError("dispatcher_pool_size must be greater than zero.")
        if self.max_memory_bytes is not None and self.max_memory_bytes <= 0:
            raise ValidationError("max_memory_bytes must be greater than zero when set.")
        if self.shift_preset is not None and self.shift_preset not in SHIFT_PRESETS:
            raise ValidationError(
                f"Unknown shift_preset {self.shift_preset!r}. Available presets: "
                f"{', '.join(sorted(SHIFT_PRESETS))}."
            )
        try:
            validation.validate_output_stem(self.output_stem)
            validation.validate_output_dir(self.output_dir)
            # Check-only: the raw value is kept so downstream consumers keep
            # normalizing at use (params files already lowercase the filter).
            validation.normalize_psap_agency(self.psap_agency)
            validation.validate_date_range(
                self.resolved_start_date(), self.resolved_end_date()
            )
            self.resolved_emergency_numbers()
            # Validate realism config if provided
            self.get_realism_config()
            for key, value in validation.resolve_database_options(
                output_format=self.output_format,
                db_dialect=self.db_dialect,
                output_stem=self.output_stem,
                db_name=self.db_name,
                db_host=self.db_host,
                db_port=self.db_port,
                db_user=self.db_user,
                db_if_exists=self.db_if_exists,
                db_batch_size=self.db_batch_size,
            ).items():
                setattr(self, key, value)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
