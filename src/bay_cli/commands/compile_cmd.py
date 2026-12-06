"""`bay compile`: build services.yml from bay.fleet.toml and the pinned bay.toml files.

Each project is read at the commit its lock pins, through the same temp
copy of the fleet that ``bay plan`` and ``bay up`` compile
(:func:`bay_cli.plan.compiled_fleet`). A project with no pinned commit is
left out, with a note. ``--working-tree`` reads the fleet and the checkout
you stand in as they are instead (dev use); another repo project is not read.

Exit codes: 0 written or already up to date (or ``--check`` found no
difference), 1 for a ``--check`` difference, invalid input, a hand-edited
target or a feature the deploy code cannot express yet.
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Annotated

import typer

from bay_cli import console
from bay_cli.context import Context, context_from
from bay_cli.errors import BayError
from bay_cli.utils.atomic import atomic_write_text


def compile_fleet(
    ctx: typer.Context,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="The fleet directory. Default: the fleet Bay finds."),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Write under this directory instead of the fleet, at the same "
            "relative path as in the fleet.",
        ),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Write nothing. Exit 1 and print a diff if the file differs."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite a file that was edited by hand."),
    ] = False,
    adopt: Annotated[
        bool,
        typer.Option(
            "--adopt",
            help="First compile: replace a services.yml that bay compile did not write.",
        ),
    ] = False,
    working_tree: Annotated[
        bool,
        typer.Option(
            "--working-tree",
            help="Read the fleet and the checkout you stand in as they are, not at the "
            "pinned commits (dev use).",
        ),
    ] = False,
    allow_unsupported: Annotated[
        bool,
        typer.Option(
            "--allow-unsupported",
            help="Write the file even when a bay.toml uses a feature Bay cannot deploy yet.",
        ),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document."),
    ] = False,
) -> None:
    """Compile bay.fleet.toml and every pinned bay.toml into services.yml."""
    from bay_cli import compiler, layout
    from bay_cli.commands.project_cmd import _json_error
    from bay_cli.fleet import GENERATED_SERVICES, FleetError, load_inputs

    json_out = console.want_json(as_json)
    notes: list[str] = []

    def _emit(doc: dict[str, object]) -> None:
        typer.echo(json.dumps(doc, indent=2))

    try:
        cx = Context.resolve(fleet) if fleet is not None else context_from(ctx)
        target = (
            (out / GENERATED_SERVICES) if out is not None else (cx.fleet_root / GENERATED_SERVICES)
        )

        # A writer: move flat locks into project folders, after the behind check.
        for line in layout.ensure_for_write(cx.fleet_root):
            note = f"fleet layout: {line}"
            notes.append(note)
            if not json_out:
                typer.echo(f"note: {note}", err=True)
        if working_tree:
            try:
                inputs = load_inputs(
                    cx.fleet_root, output=target, checkouts=_working_checkouts(cx.fleet_root)
                )
                result = compiler.compile_fleet(inputs)
            except (FleetError, compiler.CompileError) as exc:
                if not json_out:
                    for line in exc.lines:
                        typer.echo(line, err=True)
                err = BayError(f"compile failed with {len(exc.lines)} problem(s)")
                if json_out:
                    _json_error(err, {"errors": list(exc.lines), "notes": notes})
                raise err from None
            for note in result.notes:
                notes.append(note)
                if not json_out:
                    typer.echo(f"note: {note}", err=True)
        else:
            from bay_cli.plan import compiled_fleet

            with compiled_fleet(cx, cwd=Path.cwd()) as comp:
                for note in [*comp.notes, *comp.uncommitted]:
                    notes.append(note)
                    if not json_out:
                        typer.echo(f"note: {note}", err=True)
                if comp.result is None:
                    if not json_out:
                        for line in comp.errors:
                            typer.echo(line, err=True)
                    err = BayError(
                        f"compile failed with {len(comp.errors)} problem(s)",
                        hint="Pass --working-tree to read the local checkouts as they are.",
                    )
                    if json_out:
                        _json_error(err, {"errors": list(comp.errors), "notes": notes})
                    raise err
                result = comp.result

        unsupported = [str(item) for item in result.unsupported]
        if unsupported:
            if not json_out:
                for item in unsupported:
                    typer.echo(item, err=True)
            if not allow_unsupported:
                err = BayError(
                    f"{len(unsupported)} feature(s) above cannot be deployed yet",
                    hint="Remove them from bay.toml, or pass --allow-unsupported to write the "
                    "closest form Bay can deploy today.",
                )
                if json_out:
                    _json_error(err, {"unsupported": unsupported, "notes": notes})
                raise err

        text = result.text()
        current = target.read_text() if target.is_file() else None

        if check:
            if current == text:
                if json_out:
                    _emit(
                        {
                            "ok": True,
                            "target": str(target),
                            "changed": False,
                            "written": False,
                            "services": len(result.services),
                            "accessories": len(result.accessories),
                            "notes": notes,
                            "unsupported": unsupported,
                        }
                    )
                else:
                    console.success(f"{target} is up to date")
                return
            diff_text = "".join(
                difflib.unified_diff(
                    (current or "").splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    fromfile=f"{target} (on disk)",
                    tofile=f"{target} (compiled)",
                )
            )
            if json_out:
                _emit(
                    {
                        "ok": False,
                        "target": str(target),
                        "changed": True,
                        "written": False,
                        "diff": diff_text,
                        "services": len(result.services),
                        "accessories": len(result.accessories),
                        "notes": notes,
                        "unsupported": unsupported,
                    }
                )
            else:
                typer.echo(diff_text, nl=False)
            raise typer.Exit(1)

        if current == text:
            if json_out:
                _emit(
                    {
                        "ok": True,
                        "target": str(target),
                        "changed": False,
                        "written": False,
                        "services": len(result.services),
                        "accessories": len(result.accessories),
                        "notes": notes,
                        "unsupported": unsupported,
                    }
                )
            else:
                console.success(f"{target} is up to date")
            return
        if current is not None and not force:
            _refuse_hand_edits(target, current, adopt)

        atomic_write_text(target, text)
    except BayError as exc:
        if not json_out:
            raise
        _json_error(exc, {"notes": notes})
    if json_out:
        _emit(
            {
                "ok": True,
                "target": str(target),
                "changed": True,
                "written": True,
                "services": len(result.services),
                "accessories": len(result.accessories),
                "notes": notes,
                "unsupported": unsupported,
            }
        )
        return
    console.success(
        f"wrote {target} ({len(result.services)} service(s), "
        f"{len(result.accessories)} other container(s))"
    )


def _working_checkouts(fleet_root: Path) -> dict[str, Path]:
    """``--working-tree``: a repo project is read from the checkout you stand in.

    Only when the checkout's origin is the project's repo. Any other repo
    project has no files here; the compile names it.
    """
    from bay_cli import lockfile, reposource
    from bay_cli.fleet import LOCK_FILE, PROJECTS_DIR

    out: dict[str, Path] = {}
    for path in sorted((fleet_root / PROJECTS_DIR).glob(f"*/{LOCK_FILE}")):
        try:
            raw = lockfile.read(path)
        except (OSError, ValueError):
            continue
        repo = (raw or {}).get("repo")
        checkout = reposource.checkout_for(Path.cwd(), str(repo)) if repo else None
        if checkout is not None:
            out[path.parent.name] = checkout
    return out


def _refuse_hand_edits(target: Path, current: str, adopt: bool) -> None:
    from bay_cli import compiler

    recorded, body = compiler.split_header(current)
    if recorded is None:
        if adopt:
            return
        raise BayError(
            f"{target} was not written by bay compile",
            hint="Run `bay compile --adopt` once to replace it. Git keeps the old file.",
        )
    if recorded != compiler.body_digest(body):
        raise BayError(
            f"{target} was edited by hand after the last compile; its hash no longer matches",
            hint="Move the change into bay.toml or bay.fleet.toml, then run "
            "`bay compile --force` to overwrite the file.",
        )
