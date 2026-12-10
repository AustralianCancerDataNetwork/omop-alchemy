"""Schema revision commands: report, upgrade and stamp the revision each CDM database records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

import typer
from oa_configurator import load_stack_config
from oa_configurator.migrations import (
    HEAD,
    MigrationError,
    RevisionState,
    history,
    new_revision,
    revision_status,
    stamp,
    upgrade_or_stamp,
)

from ..migrate import (
    SPEC,
    UPGRADE_HINT,
    database_is_new,
    migration_extras,
    orphaned_version_tables,
)
from ._cli_utils import Status, dry_status, omop_command
from .context import MaintenanceContext
from .ui import (
    console,
    render_orphaned_version_tables,
    render_revision_status,
    render_revision_steps,
    render_revision_steps_summary,
    render_revision_summary,
)

app = typer.Typer(
    help="Manage the schema revision of the CDM database.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)


@dataclass(frozen=True)
class DatabaseRevision:
    """The schema revision one database of a CDM deployment records.

    Attributes
    ----------
    roles : tuple[str, ...]
        CDM roles whose tables the database hosts.
    current : str or None
        Recorded revision, ``None`` when it records none.
    expected : str
        Revision the installed omop-alchemy expects.
    status : Status
        ``MATCHED`` at the expected revision, ``READY`` when new, ``MISMATCH`` otherwise.
    detail : str
    """

    roles: tuple[str, ...]
    current: str | None
    expected: str
    status: Status
    detail: str


@dataclass(frozen=True)
class RevisionStep:
    """One revision applied, or planned, on one database.

    Attributes
    ----------
    roles : tuple[str, ...]
        CDM roles whose tables the database hosts.
    revision : str
    description : str
    status : Status
    """

    roles: tuple[str, ...]
    revision: str
    description: str
    status: Status


def collect_revision_status(context: MaintenanceContext) -> tuple[DatabaseRevision, ...]:
    """The recorded and expected revision of each engine of *context*."""
    states = {
        RevisionState.MATCHED: Status.MATCHED,
        RevisionState.NEW: Status.READY,
    }
    found = []
    for engine in context.engines:
        status = revision_status(SPEC, engine, is_new=database_is_new, hint=UPGRADE_HINT)
        found.append(
            DatabaseRevision(
                context.hosted_roles(engine),
                status.current,
                status.expected,
                states.get(status.state, Status.MISMATCH),
                status.message,
            )
        )
    return tuple(found)


def collect_orphaned_version_tables(context: MaintenanceContext) -> tuple[str, ...]:
    """Version tables on the databases of *context* that no configured CDM entry accounts for."""
    stack = load_stack_config()
    return tuple(
        sorted(
            {name for engine in context.engines for name in orphaned_version_tables(stack, engine)}
        )
    )


def _migrate_databases(
    context: MaintenanceContext, *, target: str, dry_run: bool
) -> tuple[RevisionStep, ...]:
    """Bring each engine's tables to *target*, or list what would run.

    A database with no recorded revision and no tables is stamped at *target* rather than replayed.
    """
    steps = []
    for engine in context.engines:
        roles = context.hosted_roles(engine)
        result = upgrade_or_stamp(
            SPEC,
            engine,
            target,
            is_new=database_is_new,
            extras=migration_extras(roles),
            dry_run=dry_run,
        )
        if result.stamped is not None:
            steps.append(
                RevisionStep(roles, result.stamped, "Recorded, new database", dry_status(dry_run))
            )
        steps.extend(
            RevisionStep(roles, revision.revision, revision.description, dry_status(dry_run))
            for revision in result.revisions
        )
    return tuple(steps)


@app.command("history")
def history_command() -> None:
    """List the schema revisions, oldest first."""
    for revision in history(SPEC):
        console.print(f"{revision.revision}  {revision.description}")


@app.command("status")
@omop_command("migrate status", writes=False, enforce_revision=False)
def status_command(context: MaintenanceContext) -> None:
    """Show the schema revision of each database. Exits 1 when one needs an upgrade."""
    found = collect_revision_status(context)
    console.print(render_revision_status(found))
    console.print(render_revision_summary(found))
    orphans = collect_orphaned_version_tables(context)
    if orphans:
        console.print(render_orphaned_version_tables(orphans))
    if any(item.status == Status.MISMATCH for item in found):
        raise typer.Exit(1)


@app.command("upgrade")
@omop_command("migrate upgrade", dry_run=True, enforce_revision=False)
def upgrade_command(
    context: MaintenanceContext,
    to: Annotated[str, typer.Option("--to", help="Revision to stop at.")] = HEAD,
    dry_run: bool = False,
) -> None:
    """Apply the pending schema revisions to each database."""
    steps = _migrate_databases(context, target=to, dry_run=dry_run)
    console.print(render_revision_steps(steps))
    console.print(render_revision_steps_summary(steps, dry_run=dry_run))


@app.command("stamp")
@omop_command("migrate stamp", enforce_revision=False)
def stamp_command(
    context: MaintenanceContext,
    revision: Annotated[str, typer.Argument(help="Revision to record.")],
    confirm: Annotated[
        bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")
    ] = False,
) -> None:
    """Record a revision without changing the schema, for a database migrated by hand."""
    if not confirm:
        typer.confirm(
            f"Record revision {revision} on every database without changing its schema? "
            "The databases are trusted to already have it.",
            abort=True,
        )
    for engine in context.engines:
        stamp(SPEC, engine, revision)
    console.print(render_revision_status(collect_revision_status(context)))


@app.command("new", hidden=True)
def new_command(message: Annotated[str, typer.Argument(help="Revision description.")]) -> None:
    """Write the next revision file into the installed package, for development."""
    try:
        console.print(f"Created {new_revision(SPEC, message)}")
    except MigrationError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
