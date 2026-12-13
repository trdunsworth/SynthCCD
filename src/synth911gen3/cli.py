"""Typer command-line interface for SynthCCD.

Commands: ``generate`` (default workflow, with params-file support and
schema/dry-run previews), ``validate-config``, ``schema`` (export the
schema definition), and ``tui``. The CLI builds a validated
:class:`~synth911gen3.config.GenerationRequest` from CLI flags merged
over a params file, then delegates to :class:`Synth911Application`.
See USERSGUIDE.md for the full flag reference.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import typer
import yaml

from .addresses import OpenStreetMapAddressProvider
from .app import Synth911Application
from .config import (
    DatabaseDialect,
    DatasetKind,
    GenerationRequest,
    IdFormat,
    OutputFormat,
)
from .exceptions import AddressLookupError, ExportError, ValidationError
from .logging_conf import configure_logging, get_logger
from .params import (
    build_request_from_params,
    load_params_file,
    save_params_file,
)
from .params import (
    coerce_param as _coerce_param,  # noqa: F401  (re-exported for tests)
)
from .tls import maybe_inject_system_trust
from .tui import run as run_tui


def _parse_date(value: str | None) -> date | None:
    """Parse an ISO date string, or return ``None`` when not provided."""
    if value is None:
        return None
    return date.fromisoformat(value)


app = typer.Typer(
    help="Synthetic 911 CAD incident and hourly phone-center data generator.",
    no_args_is_help=True,
)

logger = get_logger("cli")


@app.callback()
def configure(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug-level logging."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress non-error logging."),
) -> None:
    """Global callback: set log verbosity for every command."""
    configure_logging(verbose=verbose, quiet=quiet)


def _describe_frame(name: str, frame: pd.DataFrame) -> str:
    """One-line dataset summary for in-memory (pandas/polars) runs."""
    return f"{name}: {len(frame):,} rows x {len(frame.columns)} columns"


def _print_schema(name: str, frame: pd.DataFrame) -> None:
    """Print a dataset's column names and dtypes."""
    typer.echo(f"{name} schema ({len(frame.columns)} columns):")
    for column in frame.columns:
        typer.echo(f"  {column:<28} {frame[column].dtype}")
    typer.echo()


def _print_samples(name: str, frame: pd.DataFrame, rows: int) -> None:
    """Print the first ``rows`` rows of a dataset as a text table."""
    typer.echo(f"{name} sample rows ({min(len(frame), rows)}):")
    typer.echo(frame.head(rows).to_string(index=False))
    typer.echo()


def _describe(request: GenerationRequest, *, dry_run: bool) -> None:
    """Print the schema (and sample rows for dry runs) using preview datasets."""
    from .describe import SAMPLE_ROWS, build_preview_datasets
    from .logging_conf import configure_logging

    # Suppress logging during preview generation to avoid polluting output
    configure_logging(quiet=True)

    preview = build_preview_datasets(request, schema_only=not dry_run)
    mode = "Dry run" if dry_run else "Schema preview"
    typer.echo(f"{mode}: no files written, no OpenStreetMap fetch (illustrative sample addresses).")
    typer.echo()
    for name, frame in preview.items():
        _print_schema(name, frame)
        if dry_run:
            _print_samples(name, frame, SAMPLE_ROWS)


@app.command()
def generate(
    params: Path | None = typer.Option(
        None,
        "--params",
        "-p",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Path to a JSON/YAML/TOML file of generation parameters. CLI flags override file values.",
    ),
    save_params: Path | None = typer.Option(
        None,
        "--save-params",
        file_okay=True,
        dir_okay=False,
        help=(
            "Write the effective parameters (CLI flags plus --params file, if any) "
            "to a JSON/YAML/TOML params file and exit without generating."
        ),
    ),
    rows: int | None = typer.Option(
        None,
        "--rows",
        min=1,
        show_default=False,
        help=(
            "Number of incident rows to generate. Omit to derive the count "
            "from --population (or fall back to 10000 when neither is given). "
            "An explicit --rows always wins for incidents, even with "
            "--population set."
        ),
    ),
    area: str | None = typer.Option(
        None,
        "--area",
        show_default=False,
        help='Area query: city name, county name, or bounding box. '
             'Examples: "Kansas City, MO", "Douglas County, KS", "39.0,-94.7,39.15,-94.5".',
    ),
    output_format: OutputFormat | None = typer.Option(
        None,
        "--format",
        metavar="FORMAT",
        case_sensitive=False,
        show_default=False,
        help=(
            "Output format: csv, parquet, json, yaml, pandas, polars, geojson, "
            "shapefile, postgresql, sqlserver, mariadb, duckdb, sqlite (default: csv)."
        ),
    ),
    dataset: DatasetKind | None = typer.Option(
        None,
        "--dataset",
        case_sensitive=False,
        show_default=False,
        help="Dataset to generate: incidents, phone, or all (default: incidents).",
    ),
    id_format: IdFormat | None = typer.Option(
        None,
        "--id-format",
        case_sensitive=False,
        show_default=False,
        help="id_number style: integer or guid (default: integer).",
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        show_default=False,
        help="Directory where file exports should be written (default: output).",
    ),
    output_stem: str | None = typer.Option(
        None,
        "--output-stem",
        show_default=False,
        help="Filename stem used for exported datasets (default: synthetic_911).",
    ),
    start_date: str | None = typer.Option(
        None,
        "--start-date",
        help="Inclusive start date for generated data (YYYY-MM-DD).",
    ),
    end_date: str | None = typer.Option(
        None,
        "--end-date",
        help="Inclusive end date for generated data (YYYY-MM-DD).",
    ),
    year: int | None = typer.Option(
        None,
        "--year",
        show_default=False,
        help=(
            "ISO year for week-based date selection (alternative to --start-date/--end-date). "
            "Must be combined with --week. Explicit --start-date/--end-date override the week range."
        ),
    ),
    week: int | None = typer.Option(
        None,
        "--week",
        min=1,
        max=53,
        show_default=False,
        help=(
            "ISO week number (1-53) for week-based date selection. Generates Monday-Sunday "
            "of that week. Must be combined with --year. Explicit --start-date/--end-date override."
        ),
    ),
    seed: int | None = typer.Option(
        None,
        "--seed",
        show_default=False,
        help="Random seed for reproducible output (default: 911).",
    ),
    calltaker_pool_size: int | None = typer.Option(
        None,
        "--calltaker-pool-size",
        show_default=False,
        help="Number of unique calltaker names (default: 12).",
    ),
    dispatcher_pool_size: int | None = typer.Option(
        None,
        "--dispatcher-pool-size",
        show_default=False,
        help="Number of unique dispatcher names (default: 10).",
    ),
    shift_preset: str | None = typer.Option(
        None,
        "--shift-preset",
        case_sensitive=False,
        show_default=False,
        help=(
            "Shift structure preset: 2x12h-4shift-14day, 2x12h-2shift, "
            "3x8h-3shift, or 4x10h-4shift (default: realism config)."
        ),
    ),
    max_memory_bytes: int | None = typer.Option(
        None,
        "--max-memory-bytes",
        min=1,
        show_default=False,
        help=(
            "Approximate in-memory budget per incident chunk in bytes; "
            "CSV/Parquet exports are streamed in chunks to stay under it "
            "(default: 2147483648 / 2 GiB)."
        ),
    ),
    population: int | None = typer.Option(
        None,
        "--population",
        min=1,
        show_default=False,
        help=(
            "Population of the service area. When set (and --rows is omitted), "
            "incident rows and phone-metrics volume both derive from "
            "population via the tiered population_rates realism section. "
            "When --rows is also given, rows win for incidents while "
            "population still drives phone volume."
        ),
    ),
    auto_parquet_threshold: int | None = typer.Option(
        None,
        "--auto-parquet-threshold",
        min=0,
        show_default=False,
        help=(
            "Automatically switch to Parquet format when row count exceeds this threshold. "
            "Set to 0 to disable auto-switching (always use the explicit format). "
            "Default: 100000 rows."
        ),
    ),
    config: Path | None = typer.Option(
        None,
        "--config",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Path to YAML realism configuration file.",
    ),
    country: str | None = typer.Option(
        None,
        "--country",
        show_default=False,
        help="ISO 3166-1 alpha-2 country code selecting emergency numbers (default: US).",
    ),
    emergency_numbers: str | None = typer.Option(
        None,
        "--emergency-numbers",
        show_default=False,
        help='Comma-separated emergency numbers to model, overriding the country registry (e.g. "999,112").',
    ),
    include_10_digit_emergency: bool = typer.Option(
        False,
        "--include-10-digit-emergency",
        help="Include 10-digit direct-dial emergency lines from the registry.",
    ),
    include_event_counts: bool = typer.Option(
        False,
        "--include-event-counts",
        help=(
            "When generating both incidents and phone data (dataset=all), add "
            "events_created, events_closed, events_remaining, and open_incidents "
            "columns to hourly call counts showing incident workflow per hour."
        ),
    ),
    queue_model_enabled: bool | None = typer.Option(
        None,
        "--queue-model-enabled/--no-queue-model-enabled",
        help="Enable Erlang-C/Erlang-A queue modelling so staffing (calltakers per shift) drives answer-time percentages and abandoned-call counts. Off by default; omit to use the realism config value.",
    ),
    incidents_input: Path | None = typer.Option(
        None,
        "--incidents-input",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        show_default=False,
        help=(
            "Path to an existing incidents CSV/Parquet file to derive hourly event "
            "counts from (events_created, events_closed, events_remaining, open_incidents). "
            "Used with dataset=phone to add workflow columns without generating incidents."
        ),
    ),
    psap_agency: str | None = typer.Option(
        None,
        "--psap-agency",
        metavar="AGENCY",
        case_sensitive=False,
        show_default=False,
        help=(
            "PSAP agency filter: all, law, fire, ems, fire_ems (default: all). "
            "Restricts which agency types appear in the output."
        ),
    ),
    db_dialect: DatabaseDialect | None = typer.Option(
        None,
        "--db-dialect",
        metavar="DIALECT",
        case_sensitive=False,
        show_default=False,
        help="Database dialect override (postgresql, sqlserver, mariadb, duckdb, sqlite).",
    ),
    db_host: str | None = typer.Option(
        None,
        "--db-host",
        show_default=False,
        help="Database host (not needed for file-based duckdb/sqlite).",
    ),
    db_port: int | None = typer.Option(
        None,
        "--db-port",
        min=1,
        max=65535,
        show_default=False,
        help="Database port (defaults: postgresql 5432, sqlserver 1433, mariadb 3306).",
    ),
    db_name: str | None = typer.Option(
        None,
        "--db-name",
        show_default=False,
        help=("Database name; for duckdb/sqlite the file path (defaults to the output stem)."),
    ),
    db_user: str | None = typer.Option(
        None,
        "--db-user",
        show_default=False,
        help="Database username (not needed for file-based duckdb/sqlite).",
    ),
    db_password: str | None = typer.Option(
        None,
        "--db-password",
        show_default=False,
        help="Database password (not needed for file-based duckdb/sqlite).",
    ),
    db_table_incidents: str | None = typer.Option(
        None,
        "--db-table-incidents",
        show_default=False,
        help="Incidents table name (default: incidents).",
    ),
    db_table_phone: str | None = typer.Option(
        None,
        "--db-table-phone",
        show_default=False,
        help="Hourly phone metrics table name (default: hourly_call_counts).",
    ),
    db_schema: str | None = typer.Option(
        None,
        "--db-schema",
        show_default=False,
        help="Database schema (ignored for sqlite).",
    ),
    db_batch_size: int | None = typer.Option(
        None,
        "--db-batch-size",
        min=1,
        show_default=False,
        help="Rows per insert batch (default: 10000).",
    ),
    db_if_exists: str | None = typer.Option(
        None,
        "--db-if-exists",
        case_sensitive=False,
        show_default=False,
        help="Table-exists behavior: append, replace, or fail (default: append).",
    ),
    db_create_indexes: bool | None = typer.Option(
        None,
        "--no-db-indexes",
        help="Skip creating indexes on key columns (default: create them).",
    ),
    schema: bool = typer.Option(
        False,
        "--schema",
        help="Print the generated schema (columns and types) without generating data or fetching addresses.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the schema plus a few sample rows without writing files or fetching addresses.",
    ),
) -> None:
    cli_params: dict[str, Any] = {}
    if rows is not None:
        cli_params["rows"] = rows
    if area is not None:
        cli_params["area_query"] = area
    if output_format is not None:
        cli_params["output_format"] = output_format
    if dataset is not None:
        cli_params["dataset"] = dataset
    if id_format is not None:
        cli_params["id_format"] = id_format
    if output_dir is not None:
        cli_params["output_dir"] = output_dir
    if output_stem is not None:
        cli_params["output_stem"] = output_stem
    if start_date is not None:
        cli_params["start_date"] = _parse_date(start_date)
    if end_date is not None:
        cli_params["end_date"] = _parse_date(end_date)
    if year is not None:
        cli_params["year"] = year
    if week is not None:
        cli_params["week"] = week
    if seed is not None:
        cli_params["seed"] = seed
    if calltaker_pool_size is not None:
        cli_params["calltaker_pool_size"] = calltaker_pool_size
    if dispatcher_pool_size is not None:
        cli_params["dispatcher_pool_size"] = dispatcher_pool_size
    if shift_preset is not None:
        cli_params["shift_preset"] = shift_preset
    if max_memory_bytes is not None:
        cli_params["max_memory_bytes"] = max_memory_bytes
    if population is not None:
        cli_params["population"] = population
    if auto_parquet_threshold is not None:
        cli_params["auto_parquet_threshold"] = auto_parquet_threshold
    if config is not None:
        cli_params["realism_config_path"] = config
    if country is not None:
        cli_params["country"] = country
    if emergency_numbers is not None:
        cli_params["emergency_numbers"] = emergency_numbers
    if include_10_digit_emergency:
        cli_params["include_10_digit_emergency"] = True
    if include_event_counts:
        cli_params["include_event_counts"] = True
    if queue_model_enabled is not None:
        cli_params["queue_model_enabled"] = queue_model_enabled
    if incidents_input is not None:
        cli_params["incidents_input"] = str(incidents_input)
    if psap_agency is not None:
        cli_params["psap_agency"] = psap_agency.lower()
    if db_dialect is not None:
        cli_params["db_dialect"] = db_dialect
    if db_host is not None:
        cli_params["db_host"] = db_host
    if db_port is not None:
        cli_params["db_port"] = db_port
    if db_name is not None:
        cli_params["db_name"] = db_name
    if db_user is not None:
        cli_params["db_user"] = db_user
    if db_password is not None:
        cli_params["db_password"] = db_password
    if db_table_incidents is not None:
        cli_params["db_table_incidents"] = db_table_incidents
    if db_table_phone is not None:
        cli_params["db_table_phone"] = db_table_phone
    if db_schema is not None:
        cli_params["db_schema"] = db_schema
    if db_batch_size is not None:
        cli_params["db_batch_size"] = db_batch_size
    if db_if_exists is not None:
        cli_params["db_if_exists"] = db_if_exists
    if db_create_indexes is not None:
        cli_params["db_create_indexes"] = False

    file_params = load_params_file(params) if params is not None else {}

    if save_params is not None:
        effective = {**file_params, **cli_params}
        save_params_file(save_params, effective)
        typer.echo(f"Saved parameters to {save_params}")
        return

    request = build_request_from_params(file_params, cli_params)

    logger.info(
        "Generating %d rows (%s, %s)",
        request.resolved_rows(),
        request.dataset.value,
        request.resolved_output_format().value,
    )
    try:
        if dry_run or schema:
            _describe(request, dry_run=dry_run)
            return
        result = Synth911Application(address_provider=OpenStreetMapAddressProvider()).generate(
            request
        )
    except (AddressLookupError, ExportError, ValidationError) as exc:
        logger.error("%s: %s", type(exc).__name__, exc)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if request.resolved_output_format() in (OutputFormat.PANDAS, OutputFormat.POLARS):
        if result.incidents is not None:
            typer.echo(_describe_frame("incidents", result.incidents))
        if result.hourly_call_counts is not None:
            typer.echo(_describe_frame("hourly_call_counts", result.hourly_call_counts))
        return

    for dataset_name, artifact in result.exported_artifacts.items():
        logger.info("Exported %s -> %s", dataset_name, artifact)
        typer.echo(f"{dataset_name}: {artifact}")


@app.command()
def validate_config(
    config_paths: list[Path] = typer.Argument(
        ...,
        metavar="CONFIG",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Path to a YAML realism configuration file to validate.",
    ),
    calibration_tolerance: float = typer.Option(
        0.02,
        "--calibration-tolerance",
        help="Acceptable gap (in cumulative-probability units) between a published "
        "answer-time target and the configured lognormal. Default 0.02 (= 2pp).",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Fail (exit 1) if any answer-time target is outside --calibration-tolerance.",
    ),
) -> None:
    """Validate one or more realism config files without generating data.

    When a config carries an ``answer_time_targets`` section (published
    percentile-compliance points such as NENA 90%@15s / 95%@20s), the command
    also reports how closely the configured 9-1-1 / non-emergency answer-time
    lognormal reproduces those targets. Use ``--strict`` to make a miss fail the run.
    """

    from .realism_config import RealismConfig

    failed = False
    for path in config_paths:
        try:
            config = RealismConfig.from_yaml(path)
        except (ValidationError, yaml.YAMLError, ValueError, TypeError) as exc:
            failed = True
            typer.secho(f"{path}: {exc}", fg=typer.colors.RED, err=True)
            continue
        typer.echo(f"{path}: OK")

        checks = config.check_answer_time_targets(calibration_tolerance)
        if not checks:
            continue
        typer.echo("  answer-time calibration check:")
        off_count = 0
        for check in checks:
            status = "OK" if check.ok else "OFF"
            if not check.ok:
                off_count += 1
            if check.note:
                typer.echo(
                    f"    {check.line} @ {check.threshold:>3.0f}s: {check.note} [{status}]"
                )
                continue
            typer.echo(
                f"    {check.line} @ {check.threshold:>3.0f}s: "
                f"target {check.target_pct * 100:5.1f}%  "
                f"implied {check.implied_pct * 100:5.1f}%  "
                f"gap {check.gap * 100:+5.1f}pp  [{status}]"
            )
        if off_count:
            typer.secho(
                f"  {off_count} target(s) outside tolerance ±{calibration_tolerance * 100:.1f}pp",
                fg=typer.colors.YELLOW,
            )
            if strict:
                failed = True
    if failed:
        raise typer.Exit(code=1)


@app.command()
def schema(
    format: str = typer.Option(
        "json",
        "--format",
        "-f",
        case_sensitive=False,
        show_default=False,
        help="Output format for the schema definition: json or yaml (default: json).",
    ),
    dataset: DatasetKind = typer.Option(
        DatasetKind.INCIDENTS,
        "--dataset",
        "-d",
        case_sensitive=False,
        show_default=False,
        help="Dataset to describe: incidents, phone, or all (default: incidents).",
    ),
    config: Path | None = typer.Option(
        None,
        "--config",
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        help="Path to YAML realism configuration file.",
    ),
    id_format: IdFormat | None = typer.Option(
        None,
        "--id-format",
        case_sensitive=False,
        show_default=False,
        help="id_number style: integer or guid (default: integer).",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        file_okay=True,
        dir_okay=False,
        help="Write the schema definition to this file instead of printing to stdout.",
    ),
) -> None:
    """Export the output schema (columns and types) as JSON or YAML."""

    from .describe import build_schema_definition
    from .logging_conf import configure_logging

    # Suppress logging during schema generation to avoid polluting JSON/YAML output
    configure_logging(quiet=True)

    fmt = format.lower()
    if fmt not in ("json", "yaml"):
        typer.secho(
            f"Unsupported format: {format!r}. Use 'json' or 'yaml'.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    request = GenerationRequest(
        dataset=dataset,
        realism_config_path=config,
        id_format=id_format or IdFormat.INTEGER,
    )

    try:
        definition = build_schema_definition(request)
    except (ValidationError, yaml.YAMLError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    text = json.dumps(definition, indent=2, sort_keys=True) if fmt == "json" else yaml.safe_dump(
        definition, sort_keys=False, default_flow_style=None
    )

    if output is not None:
        output.write_text(text, encoding="utf-8")
        typer.echo(f"Schema written to {output}")
    else:
        typer.echo(text)


@app.command()
def tui() -> None:
    """Launch the TUI scaffold."""

    run_tui()


def _load_samples(path: Path) -> list[float]:
    """Load per-call answer times from CSV, JSON, or JSONL.

    CSV: uses a ``seconds`` column if present, else the first numeric column.
    JSON: a list of numbers, a list of record dicts (key ``seconds``/``answer_time``
    or the first field), or a dict with a ``seconds``/``samples`` key.
    """
    import json

    text = path.read_text(encoding="utf-8").strip()
    if path.suffix.lower() in (".json", ".jsonl"):
        data: object = json.loads(text)
        if isinstance(data, dict):
            data = data.get("seconds") or data.get("samples") or next(iter(data.values()))
        if isinstance(data, list) and data and isinstance(data[0], dict):
            rec = data[0]
            key = next(
                (k for k in ("seconds", "answer_time", "answer_time_seconds") if k in rec),
                next(iter(rec)),
            )
            data = [r[key] for r in data]  # type: ignore[misc]
        if not isinstance(data, list):
            raise typer.BadParameter(f"Could not parse samples from {path}")
        return [float(x) for x in data]  # type: ignore[misc]
    df = pd.read_csv(path)
    col = "seconds" if "seconds" in df.columns else df.select_dtypes("number").columns[0]
    return [float(x) for x in df[col].tolist()]


@app.command()
def calibrate_answer_time(
    percentile: list[str] = typer.Option(
        [],
        "--percentile",
        "-p",
        help="A (threshold_seconds,probability) pair, e.g. -p 15,0.90 -p 20,0.95.",
    ),
    samples_file: Path | None = typer.Option(
        None,
        "--samples-file",
        help="CSV/JSON of per-call answer times (column 'seconds' or first numeric column).",
    ),
    line: str = typer.Option(
        "911",
        "--line",
        help="Which line the data describes: '911' or 'non_emergency'.",
    ),
    ne_ratio: float = typer.Option(
        2.5,
        "--ne-ratio",
        help="If calibrating only 911, scale the non-emergency mean by this factor (default 2.5).",
    ),
    emit_yaml: bool = typer.Option(
        False,
        "--emit-yaml",
        help="Emit a phone_metrics YAML snippet instead of a human table.",
    ),
) -> None:
    """Calibrate answer-time mean/sigma from real PSAP data.

    Fit the lognormal that drives SynthCCD's answer-time simulation either from
    published percentile-compliance points (e.g. NENA 90%@15s, 95%@20s) or from
    raw per-call answer times. Prints the resulting mean-seconds / sigma and the
    implied % answered within 10/15/20/40 s so you can sanity-check the fit.
    """
    from .calibration import (
        answer_time_config_block,
        fit_lognormal_from_percentiles,
        fit_lognormal_from_samples,
        lognormal_cdf,
    )

    line = line.strip().lower()
    if line not in ("911", "non_emergency"):
        raise typer.BadParameter("line must be '911' or 'non_emergency'")

    try:
        if samples_file is not None:
            mean, sigma = fit_lognormal_from_samples(_load_samples(samples_file))
        elif percentile:
            points: list[tuple[float, float]] = []
            for raw in percentile:
                parts = raw.split(",")
                if len(parts) != 2:
                    raise typer.BadParameter(
                        f"--percentile expects 'threshold,prob', got {raw!r}"
                    )
                try:
                    t_val, p_val = float(parts[0]), float(parts[1])
                except ValueError:
                    raise typer.BadParameter(f"--percentile values must be numeric, got {raw!r}")
                points.append((t_val, p_val))
            mean, sigma = fit_lognormal_from_percentiles(points)
        else:
            raise typer.BadParameter("Provide --percentile points or --samples-file.")
    except (ValueError, IndexError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    if line == "911":
        nine_one_one = (mean, sigma)
        non_emergency_pair = (mean * ne_ratio, sigma)
    else:
        non_emergency_pair = (mean, sigma)
        nine_one_one = (mean / ne_ratio, sigma)

    block = answer_time_config_block(nine_one_one, non_emergency_pair)

    if emit_yaml:
        typer.echo("phone_metrics:")
        for key, value in block.items():
            typer.echo(f"  {key}: {value!r}")
        return

    typer.echo(f"Fitted line: {line}")
    typer.echo(f"  mean seconds = {mean:.3f}")
    typer.echo(f"  sigma        = {sigma:.3f}")
    typer.echo("  implied % answered within:")
    for thr in (10, 15, 20, 40):
        typer.echo(f"    {thr:>2} s: {lognormal_cdf(mean, sigma, thr) * 100:5.1f}%")
    typer.echo("  phone_metrics block:")
    for key, value in block.items():
        typer.echo(f"    {key} = {value!r}")


def main() -> None:
    """CLI entry point: inject system TLS trust, then run the Typer app."""
    maybe_inject_system_trust()
    app()
