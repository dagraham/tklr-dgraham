import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import click
from dateutil import parser as dt_parser
from filelock import FileLock, Timeout
from rich import box, print
from rich.console import Console
from rich.table import Table
from rich.text import Text

from tklr.controller import Controller
from tklr.item import Item
from tklr.migration import MIGRATION_ITEM_TYPES, migrate_etm_directory
from tklr.model import DatabaseManager, close_all_databases, td_str_to_seconds
from tklr.query import QueryError
from tklr.shared import (
    TYPE_TO_COLOR,
    datetime_from_timestamp,
    format_decimal_hours,
    format_iso_week,
    format_time_range,
    parse,
    parse_month_spec,
    parse_with_offset,
    round_seconds_to_step_minutes,
)
from tklr.tklr_env import TklrEnvironment, collapse_home
from tklr.urgency_design import (
    format_task_urgency_explanation,
    format_urgency_report,
    get_urgency_computed_values,
)

# from tklr.view_agenda import run_agenda_view
from tklr.versioning import fetch_latest_pypi_version, get_version
from tklr.view import DynamicViewApp


class _DateParam(click.ParamType):
    name = "date"

    def convert(self, value, param, ctx):
        if value is None:
            return None
        if isinstance(value, date):
            return value
        s = str(value).strip().lower()
        if s in ("today", "now"):
            return date.today()
        env = (ctx.obj or {}).get("ENV") if ctx and ctx.obj else None
        ui = getattr(getattr(env, "config", None), "ui", None) if env else None
        yearfirst = getattr(ui, "yearfirst", True)
        dayfirst = getattr(ui, "dayfirst", False)
        try:
            result = parse(s, yearfirst=yearfirst, dayfirst=dayfirst)
            if isinstance(result, (date, datetime)):
                return result if isinstance(result, date) else result.date()
        except Exception:
            pass
        self.fail(f"Unrecognized date '{value}'", param, ctx)


class _DateOrInt(click.ParamType):
    name = "date|int"
    _date = _DateParam()

    def convert(self, value, param, ctx):
        if value is None:
            return None
        # try int
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
        # try date
        return self._date.convert(value, param, ctx)


_DATE = _DateParam()
_DATE_OR_INT = _DateOrInt()

VERSION = get_version()


def ensure_database(db_path: str, env: TklrEnvironment):
    if not Path(db_path).exists():
        print(
            f"[yellow]⚠️ [/yellow]Database not found. Creating new database at {db_path}"
        )
        dbm = DatabaseManager(db_path, env)
        dbm.setup_database()
        dbm.close()


def format_tokens(tokens, width=80):
    return " ".join([f"{t['token'].strip()}" for t in tokens])


def _plain_from_markup(text: str) -> str:
    try:
        return Text.from_markup(text).plain
    except Exception:
        return text


def _print_markup_or_plain(console: Console, text: str, rich: bool) -> None:
    if rich:
        console.print(text)
    else:
        console.print(_plain_from_markup(text), markup=False, highlight=False)


def _print_detail_lines(console: Console, lines: list[str], rich: bool) -> None:
    last_was_blank = False
    for line in lines:
        plain = _plain_from_markup(line)
        is_blank = not plain.strip()
        if is_blank and last_was_blank:
            continue
        _print_markup_or_plain(console, line, rich)
        last_was_blank = is_blank


def _format_command_list(ctx: click.Context) -> str:
    formatter = click.HelpFormatter()
    ctx.command.format_commands(ctx, formatter)
    return formatter.getvalue().rstrip()


def _format_home_candidates() -> str:
    candidates: list[str] = []
    cwd = Path.cwd()
    if (cwd / "config.toml").exists() and (cwd / "tklr.db").exists():
        candidates.append(f"- current directory: {collapse_home(cwd)}")
    env_home = os.getenv("TKLR_HOME")
    if env_home:
        candidates.append(f"- $TKLR_HOME: {collapse_home(env_home)}")
    xdg_home = os.getenv("XDG_CONFIG_HOME")
    if xdg_home:
        candidates.append(
            f"- $XDG_CONFIG_HOME/tklr: {collapse_home(Path(xdg_home) / 'tklr')}"
        )
    candidates.append(f"- default: {collapse_home(Path.home() / '.config' / 'tklr')}")
    return "\n".join(candidates)


def _resolve_rich_output(env: TklrEnvironment, rich: Optional[bool]) -> bool:
    if rich is not None:
        return rich
    return bool(getattr(env.config.ui, "cli_rich", False))


def get_raw_from_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def edit_entry(initial_text: str = "") -> str:
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "vi"
    instructions = (
        "# Enter one or more tklr reminders below.\n"
        "# Separate multiple entries with lines containing only: ...\fn"
        "# Lines starting with '#' are ignored.\n"
        "#\n"
    )
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8"
    ) as f:
        f.write(instructions + (initial_text or ""))
        tmp_path = f.name
    try:
        subprocess.run([editor, tmp_path], check=False)
        with open(tmp_path, encoding="utf-8") as f:
            return f.read().strip()
    finally:
        os.unlink(tmp_path)


def get_raw_from_editor() -> str:
    result = edit_entry()
    return result or ""


def get_raw_from_stdin() -> str:
    return sys.stdin.read().strip()


def _confirm_apply(ctx: click.Context, prompt_text: str, yes: bool) -> bool:
    """
    Shared preview/confirm contract for mutating commands (finish, edit,
    delete): -y applies immediately; interactively, show the prompt and
    ask [y/N]; with no terminal on stdin, print the prompt text, apply
    nothing, and exit 1.

    The non-interactive case is handled explicitly here rather than left
    to fall out of click.confirm's EOFError -> Abort() behavior, so that
    running the identical command twice -- once to preview, once with -y
    -- is a reliable contract: nothing is ever applied without -y.
    """
    if yes:
        return True
    if not sys.stdin.isatty():
        click.echo(prompt_text)
        print(
            "[yellow]No terminal attached; nothing applied. "
            "Re-run with -y to apply.[/yellow]"
        )
        ctx.exit(1)
    return click.confirm(prompt_text, default=False)


def _version_callback(ctx, _param, value):
    if not value or ctx.resilient_parsing:
        return
    from packaging.version import parse as parse_version

    msg = f"tklr version {VERSION}"
    latest = fetch_latest_pypi_version()
    if latest:
        try:
            if parse_version(latest) > parse_version(VERSION):
                msg += f" ({latest} available on PyPI)"
            else:
                msg += " (up to date)"
        except Exception:
            pass
    click.echo(msg)
    ctx.exit()


@click.group(invoke_without_command=True)
@click.option(
    "--version",
    "-V",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_version_callback,
    help="Show the version and exit.",
)
@click.option(
    "--home",
    help="Override the Tklr workspace directory (equivalent to setting $TKLR_HOME).",
)
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose output")
@click.pass_context
def cli(ctx, home, verbose):
    """Tklr CLI – manage your reminders from the command line."""
    if ctx.invoked_subcommand is None and not ctx.resilient_parsing:
        commands = _format_command_list(ctx)
        click.echo(
            "What command would you like to execute?\nPlease append one from the list below.\n"
            f"{commands}"
        )
        ctx.exit(2)

    if home:
        os.environ["TKLR_HOME"] = (
            home  # Must be set before TklrEnvironment is instantiated
        )

    env = TklrEnvironment()

    if home and not env.home.exists():
        click.confirm(
            f"The Tklr home directory '{env.home}' does not exist. Create it now?",
            default=True,
            abort=True,
        )
    elif not home and not env.home.exists() and not ctx.resilient_parsing:
        candidates = _format_home_candidates()
        click.echo(
            "No Tklr home directory found. You can create one in any of these locations:\n"
            f"{candidates}\n"
            f"Creating {collapse_home(env.home)} now. "
            "Use --home or set $TKLR_HOME/$XDG_CONFIG_HOME to choose another."
        )

    env.ensure(init_config=True, init_db_fn=lambda path: ensure_database(path, env))
    env.load_config()
    # Close every database connection the command opened when it finishes.
    ctx.call_on_close(close_all_databases)

    ctx.ensure_object(dict)
    ctx.obj["ENV"] = env
    ctx.obj["DB"] = env.db_path
    ctx.obj["VERBOSE"] = verbose


@cli.command("help")
@click.pass_context
def show_full_help(ctx):
    """Show help for all commands and subcommands."""
    lines = []

    def walk(cmd, info_name):
        sub_ctx = click.Context(cmd, info_name=info_name)
        lines.append(sub_ctx.get_help())
        lines.append("")
        if isinstance(cmd, click.Group):
            for name in cmd.list_commands(sub_ctx):
                subcmd = cmd.get_command(sub_ctx, name)
                if subcmd and name != "help":
                    walk(subcmd, f"{info_name} {name}")

    walk(ctx.parent.command, "tklr")
    click.echo_via_pager("\n".join(lines))


@cli.command()
@click.argument("entry", nargs=-1)
@click.option(
    "--file",
    "-f",
    type=click.Path(exists=True),
    help="Path to file with multiple entries.",
)
@click.option(
    "--batch",
    is_flag=True,
    help="Use editor to create multiple reminders separating successive reminders with lines containing only '...'.",
)
@click.pass_context
def add(ctx, entry, file, batch):
    env = ctx.obj["ENV"]
    db = ctx.obj["DB"]
    verbose = ctx.obj["VERBOSE"]
    bad_items = []
    controller = Controller(db, env)

    def clean_and_split(content: str) -> list[str]:
        """
        Remove comment-like lines (starting with any '#', regardless of spacing)
        and split into entries separated by '...' lines.
        """
        lines = []
        for line in content.splitlines():
            stripped = line.lstrip()  # remove leading whitespace
            if not stripped.startswith("#"):
                lines.append(line)
        cleaned = "\n".join(lines)
        return split_entries(cleaned)

    def split_entries(content: str) -> list[str]:
        """Split raw text into entries using '...' line as separator."""
        return [e.strip() for e in re.split(r"\n\.\.\.(?:\n|$)", content) if e.strip()]

    def get_entries_from_editor() -> list[str]:
        result = edit_entry()
        if not result:
            return []
        return split_entries(result)

    def process_entry(entry_str: str) -> bool:
        def normalize_parse_message(msg: str) -> str:
            return " ".join((msg or "").split())

        def make_draft_entry(raw_entry: str, parse_message: str) -> str:
            lines = raw_entry.splitlines()
            if not lines:
                return raw_entry

            lines[0] = f"? {lines[0]}"
            error_text = f"Import error: {normalize_parse_message(parse_message)}"

            for i, line in enumerate(lines):
                if line.startswith("@d "):
                    lines[i] = f"{line} {error_text}"
                    break
            else:
                lines.append(f"@d {error_text}")

            return "\n".join(lines)

        def should_autocreate_use() -> bool:
            # Auto-draft-on-failure (rather than hard-failing) is a safety
            # net for bulk, human-typed entry via --file/--batch, where
            # losing one bad entry out of many means re-typing everything.
            # A plain/piped single entry is almost always a script or
            # agent call, which already has the exact text it sent and
            # needs a trustworthy pass/fail signal more than it needs a
            # silently-saved draft it didn't ask for.
            return bool(file or batch)

        def extract_unknown_use_name(msg: str) -> str | None:
            if not msg:
                return None
            prefix = "Press F2 to add '"
            suffix = "' as a new use or replace it with an existing use."
            start = msg.find(prefix)
            if start == -1:
                return None
            start += len(prefix)
            end = msg.find(suffix, start)
            if end == -1:
                return None
            use_name = msg[start:end].strip()
            return use_name or None

        msg = None
        item = None
        try:
            item = Item(env=env, raw=entry_str, final=True, controller=controller)
            if (not item.parse_ok or not item.itemtype) and should_autocreate_use():
                unknown_use = extract_unknown_use_name(item.parse_message)
                if unknown_use:
                    try:
                        controller.add_use(unknown_use, "")
                    except ValueError:
                        pass
                    item = Item(
                        env=env, raw=entry_str, final=True, controller=controller
                    )

            if (not item.parse_ok or not item.itemtype) and should_autocreate_use():
                draft_entry = make_draft_entry(entry_str, item.parse_message)
                draft_item = Item(
                    env=env, raw=draft_entry, final=True, controller=controller
                )
                if draft_item.parse_ok and draft_item.itemtype:
                    item = draft_item
                else:
                    msg = f"\n[red]✘ Invalid entry[/red] \nentry: {entry_str}\nparse_message: {item.parse_message}\ndraft_entry: {draft_entry}\ndraft_parse_message: {draft_item.parse_message}\ntokens: {item.relative_tokens}"
            elif not item.parse_ok or not item.itemtype:
                msg = f"\n[red]✘ Invalid entry[/red] \nentry: {entry_str}\nparse_message: {item.parse_message}\ntokens: {item.relative_tokens}"
        except Exception as e:
            msg = f"\n[red]✘ Internal error during parsing:[/red]\nentry: {entry_str}\nexception: {e}"

        if msg:
            if verbose:
                print(f"{msg}")
            else:
                bad_items.append(msg)
            return False

        dry_run = False
        if dry_run:
            print(f"[green]would have added:\n {item = }")
        else:
            controller.add_item(item)
        return True

    # Determine the source of entries
    if file:
        entries = clean_and_split(get_raw_from_file(file))
    elif batch:
        entries = clean_and_split(get_raw_from_editor())
    elif entry:
        entries = clean_and_split(" ".join(entry).strip())
    elif not sys.stdin.isatty():
        entries = clean_and_split(get_raw_from_stdin())
    else:
        print("[bold yellow]No entry provided.[/bold yellow]")
        if click.confirm("Create one or more entries in your editor?", default=True):
            entries = clean_and_split(get_entries_from_editor())
        else:
            print("[yellow]✘ Cancelled.[/yellow]")
            sys.exit(1)

    if not entries:
        print("[red]✘ No valid entries to add.[/red]")
        sys.exit(1)

    print(
        f"[blue]➤ Adding {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}[/blue]"
    )
    count = 0
    for e in entries:
        if process_entry(e):
            count += 1

    controller.db_manager.populate_dependent_tables()
    print(
        f"[green]✔ Added {count} entr{'y' if count == 1 else 'ies'} successfully.[/green]"
    )
    if bad_items:
        print("\n\n=== Invalid items ===\n")
        for item in bad_items:
            print(item)
        ctx.exit(1)


@cli.command()
@click.pass_context
def ui(ctx):
    """Launch the Tklr Textual interface."""
    env = ctx.obj["ENV"]
    db = ctx.obj["DB"]
    verbose = ctx.obj["VERBOSE"]

    if verbose:
        print(f"[blue]Launching UI with database:[/blue] {db}")

    controller = Controller(db, env)
    DynamicViewApp(controller).run()


@cli.command()
@click.argument("entry", nargs=-1)
@click.pass_context
def check(ctx, entry):
    """Check whether an entry is valid (parsing only)."""
    env = ctx.obj["ENV"]
    verbose = ctx.obj["VERBOSE"]

    if not entry and not sys.stdin.isatty():
        entry = sys.stdin.read().strip()
    else:
        entry = " ".join(entry).strip()

    if not entry:
        print("[bold red]✘ No entry provided. Use argument or pipe.[/bold red]")
        sys.exit(1)

    controller = Controller(ctx.obj["DB"], env)
    try:
        item = Item(env=env, raw=entry, controller=controller)
        if item.parse_ok:
            print("[green]✔ Entry is valid.[/green]")
            if verbose:
                print(f"[blue]Entry:[/blue] {format_tokens(item.relative_tokens)}")
        else:
            print(f"[red]✘ Invalid entry:[/red] {entry!r}")
            print(f"  {item.parse_message}")
            if verbose:
                print(f"[blue]Entry:[/blue] {format_tokens(item.relative_tokens)}")
            sys.exit(1)
    except Exception as e:
        print(f"[red]✘ Unexpected error:[/red] {e}")
        sys.exit(1)


@cli.command()
@click.option(
    "--width",
    type=click.IntRange(10, 200),
    default=40,
    help="Maximum line width.",
)
@click.option(
    "--rich",
    "rich",
    flag_value=True,
    default=None,
    help="Use Rich colors/styling for this command.",
)
@click.option(
    "--plain",
    "rich",
    flag_value=False,
    help="Disable Rich colors/styling for this command.",
)
@click.option(
    "--ids",
    is_flag=True,
    help="Append record ids in parentheses for each reminder row.",
)
@click.option(
    "--html",
    "as_html",
    is_flag=True,
    help="Output a self-contained HTML page; tap a reminder to show its details.",
)
@click.pass_context
def agenda(ctx, width, rich, ids, as_html):
    """
    Display the current agenda: events for the next 3 days with drafts and notices along with tasks ordered by urgency.

    Examples:
      tklr agenda
      tklr agenda --width 60
      tklr agenda --rich
    """
    env = ctx.obj["ENV"]
    db = ctx.obj["DB"]
    verbose = ctx.obj["VERBOSE"]

    if as_html:
        import contextlib
        import io

        from tklr.agenda_html import build_agenda_html

        # Stray status prints (e.g. cache warnings) would corrupt the page
        # when current_command captures stdout to a file.
        with contextlib.redirect_stdout(io.StringIO()):
            page = build_agenda_html(Controller(db, env))
        sys.stdout.write(page)
        return
    controller = Controller(db, env)
    rows = controller.get_agenda(yield_rows=True)
    rich = _resolve_rich_output(env, rich)

    if verbose:
        print(f"[blue]Displaying agenda with {len(rows)} items[/blue]")

    # ---- console: config default unless overridden by --rich/--plain ----
    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,
        highlight=False,
    )

    for i, row in enumerate(rows):
        text = row.get("text", "")
        is_header = row.get("record_id") is None

        from rich.text import Text

        rendered = Text.from_markup(text)
        comparison_text = rendered.plain.strip()

        if not comparison_text:
            continue

        # Add spacing only before the Tasks header
        if is_header and "Tasks" in comparison_text:
            console.print()

        if is_header and "Goals" in comparison_text:
            console.print()

        display_text = rendered if is_header else Text("  ") + rendered

        if len(display_text.plain) > width:
            truncated = display_text.copy()
            truncated.truncate(width, overflow="ellipsis")
        else:
            truncated = display_text

        record_id = row.get("record_id")
        append_id = ids and (record_id is not None) and not is_header

        if rich:
            output_text = truncated
            if append_id:
                suffix_style = "dim"
                output_text = output_text.copy()
                output_text.append(f" ({record_id})", style=suffix_style)
            console.print(output_text)
        else:
            output_plain = truncated.plain
            if append_id:
                output_plain = f"{output_plain} ({record_id})"
            console.print(output_plain, markup=False, highlight=False)


def _parse_local_text_dt(s: str) -> datetime | date:
    """
    Parse DateTimes TEXT ('YYYYMMDD' or 'YYYYMMDDTHHMM') into a
    local-naive datetime or date, matching how DateTimes are stored.
    """
    s = (s or "").strip()
    if not s:
        raise ValueError("empty datetime text")

    if "T" in s:
        # datetime (local naive)
        return datetime.strptime(s, "%Y%m%dT%H%M")
    else:
        # date-only (all-day)
        return datetime.strptime(s, "%Y%m%d").date()


def _format_instance_time(
    start_text: str, end_text: str | None, controller: Controller
) -> str:
    """
    Render a human friendly time range from DateTimes TEXT.
    - date-only: returns '' (treated as all-day)
    - datetime: 'HH:MM' or 'HH:MM-HH:MM'
    """
    start = _parse_local_text_dt(start_text)
    end = _parse_local_text_dt(end_text) if end_text else None
    # get AMPM from config.toml via environment
    AMPM = controller.AMPM

    # date-only => all-day
    if isinstance(start, date) and not isinstance(start, datetime):
        return ""

    return format_time_range(start, end, AMPM)


def _wrap_or_truncate(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    # leave room for an ellipsis
    return text[: max(0, width - 3)] + "…"


def _group_instances_by_date_for_weeks(
    events,
    db_manager: DatabaseManager | None = None,
    controller: Controller | None = None,
) -> Dict[date, List[dict]]:
    """
    events rows from get_events_for_period:
        (dt_id, start_text, end_text, itemtype, subject, record_id, job_id)

    Returns:
        { date -> [ { 'time': time|None,
                      'itemtype': str,
                      'subject': str,
                      'record_id': int,
                      'job_id': int|None,
                      'start_text': str,
                      'end_text': str|None } ] }
    If db_manager is provided, project instances with a job_id will use
    the job's display_subject (matching Controller.get_week_details behavior).
    If controller is provided, event subjects will run through
    apply_anniversary_if_needed to expand {XXX} placeholders.
    """
    grouped: Dict[date, List[dict]] = defaultdict(list)
    job_subject_cache: dict[tuple[int, int], str | None] = {}

    for dt_id, start_text, end_text, itemtype, subject, record_id, job_id in events:
        try:
            parsed = _parse_local_text_dt(start_text)
        except Exception:
            continue  # skip malformed rows

        display_subject = subject or ""
        display_type = itemtype

        if (
            db_manager
            and itemtype == "^"
            and job_id is not None
            and record_id is not None
        ):
            cache_key = (record_id, job_id)
            if cache_key not in job_subject_cache:
                job_subject_cache[cache_key] = db_manager.get_job_display_subject(
                    record_id, job_id
                )
            job_subject = job_subject_cache[cache_key]
            if job_subject:
                display_subject = job_subject

        if isinstance(parsed, datetime):
            d = parsed.date()
            t = parsed.time()
            instance_dt = parsed
        else:
            d = parsed  # a date
            t = None
            instance_dt = datetime.combine(parsed, time.min)

        if (
            controller
            and itemtype == "*"
            and record_id is not None
            and instance_dt is not None
        ):
            display_subject = controller.apply_anniversary_if_needed(
                record_id, display_subject, instance_dt
            )

        grouped[d].append(
            {
                "time": t,
                "itemtype": display_type,
                "subject": display_subject,
                "record_id": record_id,
                "job_id": job_id,
                "start_text": start_text,
                "end_text": end_text,
            }
        )

    # sort each day by time (all-day items first)
    # dict(grouped) as date keys with corresponding sorted list of reminders for that date

    for d in grouped:
        grouped[d].sort(key=lambda r: (r["time"] is not None, r["time"] or time.min))

    return dict(grouped)


def _format_alert_trigger_display(trigger_text: str, ampm: bool) -> str:
    try:
        parsed = _parse_local_text_dt(trigger_text)
    except Exception:
        return trigger_text

    if isinstance(parsed, datetime):
        date_part = parsed.strftime("%a %b %d")
        if ampm:
            time_part = parsed.strftime("%I:%M %p").lstrip("0")
            if time_part.startswith(":"):
                time_part = "0" + time_part
        else:
            time_part = parsed.strftime("%H:%M")
        return f"{date_part} {time_part}"
    if isinstance(parsed, date):
        return parsed.strftime("%a %b %d")
    return trigger_text


@cli.command()
@click.option(
    "--start",
    "start_opt",
    type=_DATE,
    help="Start date or 'today'. Defaults to today.",
)
@click.option(
    "--end",
    "end_opt",
    type=_DATE_OR_INT,
    default="4",
    help="End date or number of weeks. Default: 4.",
)
@click.option(
    "--width",
    type=click.IntRange(10, 200),
    default=40,
    help="Maximum line width (good for small screens).",
)
@click.option(
    "--rich",
    "rich",
    flag_value=True,
    default=None,
    help="Use Rich colors/styling for this command.",
)
@click.option(
    "--plain",
    "rich",
    flag_value=False,
    help="Disable Rich colors/styling for this command.",
)
@click.option(
    "--ids",
    is_flag=True,
    help="Append record ids in parentheses for each reminder row.",
)
@click.pass_context
def weeks(ctx, start_opt, end_opt, width, rich, ids):
    """
    weeks(start: date = today(); end: date|int = 4; width: int = 40)

    Examples:
      tklr weeks
      tklr weeks --start 2025-11-01 --end 8
      tklr weeks --end 2025-12-31 --width 60
      tklr weeks --rich
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]

    # dbm = DatabaseManager(db_path, env)
    controller = Controller(db_path, env)
    dbm = controller.db_manager
    verbose = ctx.obj["VERBOSE"]
    if verbose:
        print(f"tklr version: {get_version()}")
        print(f"using home directory: {env.get_home()}")
    rich = _resolve_rich_output(env, rich)

    # ---- 1) parse start / end into Monday .. Sunday range ----
    start_date = start_opt or datetime.now().date()
    start_monday = start_date - timedelta(days=start_date.weekday())

    if isinstance(end_opt, int):
        end_sunday = start_monday + timedelta(weeks=end_opt, days=6)
    else:
        end_sunday = end_opt + timedelta(days=(6 - end_opt.weekday()) % 7)

    start_dt = datetime.combine(start_monday, time(0, 0))
    end_dt = datetime.combine(end_sunday, time(23, 59))

    # ---- 2) fetch instances and group by day ----
    events = dbm.get_events_for_period(start_dt, end_dt)
    by_date = _group_instances_by_date_for_weeks(events, dbm, controller)

    # ---- 3) console: config default unless overridden by --rich/--plain ----
    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,  # still allow [bold] etc when --rich
        highlight=False,  # 👈 disable auto syntax highlighting
    )

    today = datetime.now().date()
    week_start = start_monday

    first_week = True
    while week_start <= end_sunday:
        iso_year, iso_week, _ = week_start.isocalendar()

        if not first_week:
            console.print()
        first_week = False

        # week_label = format_iso_week(datetime.combine(week_start, time(0, 0)))
        #
        # if rich:
        #     console.print(f"[not bold]{week_label}[/not bold]")
        # else:
        #     console.print(week_label)
        week_label = format_iso_week(datetime.combine(week_start, time(0, 0)))

        if rich:
            console.print(f"[bold deep_sky_blue1]{week_label}[/bold deep_sky_blue1]")
        else:
            console.print(week_label)
        # Days within this week
        for i in range(7):
            d = week_start + timedelta(days=i)
            day_events = by_date.get(d, [])
            if not day_events:
                continue  # skip empty days

            # Day header
            flag = " (today)" if d == today else ""
            day_header = f" {d:%a, %b %-d}{flag}"
            console.print(day_header)

            # Day rows, max width
            for row in day_events:
                t = row["time"]
                itemtype = row["itemtype"]
                subject = row["subject"]

                time_str = ""
                if row["start_text"]:
                    time_str = _format_instance_time(
                        row["start_text"], row["end_text"], controller
                    )

                body = (
                    f"{itemtype} {time_str} {subject}"
                    if time_str
                    else f"{itemtype} {subject}"
                )
                record_id = row.get("record_id")
                append_id = ids and (record_id is not None)

                if rich:
                    from rich.text import Text

                    row_text = Text("  ")
                    row_text.append(body, style=TYPE_TO_COLOR.get(itemtype, "white"))
                    display = row_text.copy()
                    if len(display.plain) > width:
                        display.truncate(width, overflow="ellipsis")
                    if append_id:
                        display.append(f" ({record_id})", style="dim")
                    console.print(display)
                else:
                    base = f"  {body}"
                    trimmed = _wrap_or_truncate(base, width)
                    if append_id:
                        trimmed = f"{trimmed} ({record_id})"
                    console.print(trimmed)

            # console.print()  # blank line between days

        week_start += timedelta(weeks=1)


@cli.command()
@click.option(
    "--start",
    "start_opt",
    type=_DATE,
    help="Start date or 'today'. Defaults to today.",
)
@click.option(
    "--end",
    "end_opt",
    type=_DATE_OR_INT,
    default="7",
    help="End date or number of days. Default: 7.",
)
@click.option(
    "--width",
    type=click.IntRange(10, 200),
    default=40,
    help="Maximum line width (good for small screens).",
)
@click.option(
    "--rich",
    "rich",
    flag_value=True,
    default=None,
    help="Use Rich colors/styling for this command.",
)
@click.option(
    "--plain",
    "rich",
    flag_value=False,
    help="Disable Rich colors/styling for this command.",
)
@click.option(
    "--ids",
    is_flag=True,
    help="Append record ids in parentheses for each reminder row.",
)
@click.pass_context
def days(ctx, start_opt, end_opt, width, rich, ids):
    """
    days(start: date = today(); end: date|int = 7; width: int = 40)

    Display reminders grouped by date without week grouping.

    Examples:
      tklr days
      tklr days --start 2025-11-01 --end 14
      tklr days --end 2025-12-31 --width 60
      tklr days --rich
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]

    controller = Controller(db_path, env)
    dbm = controller.db_manager
    verbose = ctx.obj["VERBOSE"]
    if verbose:
        print(f"tklr version: {get_version()}")
        print(f"using home directory: {env.get_home()}")
    rich = _resolve_rich_output(env, rich)

    # ---- 1) parse start / end into date range ----
    start_date = start_opt or datetime.now().date()

    if isinstance(end_opt, int):
        end_date = start_date + timedelta(days=end_opt - 1)
    else:
        end_date = end_opt

    start_dt = datetime.combine(start_date, time(0, 0))
    end_dt = datetime.combine(end_date, time(23, 59))

    # ---- 2) fetch instances and group by day ----
    events = dbm.get_events_for_period(start_dt, end_dt)
    by_date = _group_instances_by_date_for_weeks(events, dbm, controller)

    # ---- 3) console: config default unless overridden by --rich/--plain ----
    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,
        highlight=False,
    )

    today = datetime.now().date()
    current_date = start_date

    first_day = True
    while current_date <= end_date:
        day_events = by_date.get(current_date, [])
        if day_events:  # only show days with events
            if not first_day:
                console.print()
            first_day = False

            # Day header with full date including year
            flag = " (today)" if current_date == today else ""
            day_header = f" {current_date:%a, %b %-d, %Y}{flag}"
            console.print(day_header)

            # Day rows, max width
            for row in day_events:
                itemtype = row["itemtype"]
                subject = row["subject"]

                time_str = ""
                if row["start_text"]:
                    time_str = _format_instance_time(
                        row["start_text"], row["end_text"], controller
                    )

                body = (
                    f"{itemtype} {time_str} {subject}"
                    if time_str
                    else f"{itemtype} {subject}"
                )
                record_id = row.get("record_id")
                append_id = ids and (record_id is not None)

                if rich:
                    from rich.text import Text

                    row_text = Text("  ")
                    row_text.append(body, style=TYPE_TO_COLOR.get(itemtype, "white"))
                    display = row_text.copy()
                    if len(display.plain) > width:
                        display.truncate(width, overflow="ellipsis")
                    if append_id:
                        display.append(f" ({record_id})", style="dim")
                    console.print(display)
                else:
                    base = f"  {body}"
                    trimmed = _wrap_or_truncate(base, width)
                    if append_id:
                        trimmed = f"{trimmed} ({record_id})"
                    console.print(trimmed)

        current_date += timedelta(days=1)


@cli.command()
@click.option(
    "--end",
    type=click.IntRange(0, 365),
    default=0,
    show_default=True,
    help="Include alerts through N days beyond today.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Output format: table (human) or json (machine-readable).",
)
@click.pass_context
def alerts(ctx, end, output_format):
    """
    List alerts scheduled for today and the next N days.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)
    rows = controller.db_manager.get_alerts_for_window(end)

    if output_format.lower() == "json":
        click.echo(json.dumps(rows, indent=2))
        return

    console = Console()
    if not rows:
        console.print("[dim]No alerts found in the requested window.[/dim]")
        return

    table = Table(
        box=box.SIMPLE_HEAVY,
        show_lines=False,
        header_style="bold",
    )
    table.add_column("Trigger", style="cyan")
    table.add_column("Record", style="magenta", overflow="fold")
    table.add_column("Alert", style="yellow")
    table.add_column("Command", overflow="fold")

    for entry in rows:
        trigger_display = _format_alert_trigger_display(
            entry["trigger_datetime"], controller.AMPM
        )
        record_display = f"{entry['record_id']} · {entry['record_name']}"
        table.add_row(
            trigger_display,
            record_display,
            entry["alert_name"],
            entry["alert_command"],
        )

    console.print(table)


@cli.group()
@click.pass_context
def uses(ctx):
    """Manage @u "uses" to which jot times can be assigned."""


def _read_multiline_use_entry() -> tuple[str, str]:
    click.echo(
        "Enter the use name on the first line, then optional details.\n"
        "Submit a blank line to finish."
    )
    lines: list[str] = []
    while True:
        prompt = "Name: " if not lines else "Details: "
        click.echo(prompt, nl=False)
        line = sys.stdin.readline()
        if line == "":
            break  # EOF
        line = line.rstrip("\n")
        if line == "":
            if not lines:
                click.echo("Use name cannot be blank.")
                continue
            break
        lines.append(line)
    if not lines:
        raise click.ClickException("Use name cannot be blank.")
    name = lines[0].strip()
    if not name:
        raise click.ClickException("Use name cannot be blank.")
    details = "\n".join(lines[1:])
    return name, details


def _read_use_entry_from_stdin() -> tuple[str, str]:
    raw = sys.stdin.read()
    lines = raw.splitlines()
    if not lines:
        raise click.ClickException("Use name cannot be blank.")
    name = (lines[0] or "").strip()
    if not name:
        raise click.ClickException("Use name cannot be blank.")
    details = "\n".join(lines[1:])
    return name, details


@uses.command("add")
@click.argument("name_parts", nargs=-1)
@click.pass_context
def uses_add(ctx, name_parts):
    """Create a new @u "use" name with optional details."""
    name = " ".join(name_parts).strip()
    if not name:
        if sys.stdin.isatty():
            name, details = _read_multiline_use_entry()
        else:
            name, details = _read_use_entry_from_stdin()
    else:
        details = ""

    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)
    try:
        use = controller.add_use(name, details)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Added use #{use['id']}: {use['name']}")


@uses.command("list")
@click.pass_context
def uses_list(ctx):
    """List all defined uses."""
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)
    entries = controller.list_uses()
    if not entries:
        click.echo("No uses defined yet. Use 'tklr uses add' to create one.")
        return
    table = Table(box=box.SIMPLE_HEAVY, header_style="bold")
    table.add_column("ID", style="cyan", justify="right")
    table.add_column("Name", style="magenta")
    table.add_column("Details", style="green")
    for entry in entries:
        table.add_row(str(entry["id"]), entry["name"], entry.get("details") or "")
    console = Console()
    console.print(table)


@uses.command("report")
@click.option(
    "--months",
    default="",
    help="YYMM or YYMM-YYMM (inclusive). Defaults to previous+current month.",
)
@click.option(
    "--use",
    "use_filter",
    default="all",
    help="Filter uses by case-insensitive substring (default: all).",
)
@click.option(
    "--verbose",
    is_flag=True,
    help="Show @d details on a new indented line.",
)
@click.pass_context
def uses_report(ctx, months, use_filter, verbose):
    """Report jot uses for a month/use filter."""
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    _emit_jot_uses_report(env, db_path, months, use_filter, verbose, tag_pad="  ")


@cli.command()
@click.argument("query_parts", nargs=-1)
@click.option(
    "--limit",
    type=click.IntRange(1, 500),
    help="Maximum number of matches to display.",
)
@click.option(
    "--ids",
    is_flag=True,
    help="Append record ids in parentheses for each matching reminder.",
)
@click.option(
    "--rich",
    is_flag=True,
    help="Use Rich colors/styling (default output is plain).",
)
@click.pass_context
def query(ctx, query_parts, limit, ids, rich):
    """Run an advanced query and list matching reminders."""
    query_text = " ".join(query_parts).strip()
    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,
        highlight=False,
    )
    if not query_text:
        console.print("Enter a query string.")
        ctx.exit(1)

    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    try:
        response = controller.run_query(query_text)
    except QueryError as exc:
        if rich:
            console.print(f"[red]Query error:[/red] {exc}")
        else:
            console.print(f"Query error: {exc}")
        ctx.exit(1)

    if response.info_id is not None:
        record_id = response.info_id
        try:
            title, lines, _ = controller.get_details_for_record(record_id)
        except Exception:
            console.print(f"No record found with id {record_id}.")
            ctx.exit(1)
        _print_detail_lines(console, lines, rich)
        return

    matches = response.matches
    total = len(matches)
    if total == 0:
        console.print("No results.")
        return

    if limit is not None and limit < total:
        display_matches = matches[:limit]
    else:
        display_matches = matches

    for match in display_matches:
        subject = match.subject or "(untitled)"
        if rich:
            from rich.text import Text

            color = TYPE_TO_COLOR.get(match.itemtype, "white")
            line = Text()
            line.append(f"{match.itemtype} {subject}", style=color)
            if ids:
                line.append(f" ({match.record_id})", style="dim")
            console.print(line)
        else:
            line = f"{match.itemtype} {subject}"
            if ids:
                line = f"{line} ({match.record_id})"
            console.print(line)

    if limit is not None and limit < total:
        console.print(f"Showing first {limit} of {total} matches.")
    else:
        suffix = "" if total == 1 else "es"
        console.print(f"{total} match{suffix}.")


@cli.command()
@click.argument("finish_parts", nargs=-1)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Apply finish without prompting for confirmation.",
)
@click.pass_context
def finish(ctx, finish_parts, yes):
    """
    Mark a reminder finished, providing the id and, optionally, the completion
    datetime -- or, for a goal, the number of completions to record (default 1).
    """
    if not finish_parts:
        print("[red]Enter the record id to finish.[/red]")
        ctx.exit(1)

    id_text = finish_parts[0]
    try:
        record_id = int(id_text)
    except ValueError:
        print(f"[red]Invalid record id:[/red] {id_text!r}")
        ctx.exit(1)

    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    record = controller.db_manager.get_record_as_dictionary(record_id)
    if not record:
        print(f"[red]No record found with id {record_id}.[/red]")
        ctx.exit(1)
    subject = record.get("subject") or "(untitled)"

    if record.get("itemtype") == "!":
        amount_text = " ".join(finish_parts[1:]).strip() or "1"
        try:
            amount = int(amount_text)
        except ValueError:
            amount = 0
        if amount < 1:
            print(
                f"[red]For a goal, give the number of completions to record "
                f"(a positive whole number), not[/red] {amount_text!r}"
            )
            ctx.exit(1)
        prompt = f"Record {amount} for goal {record_id}: {subject!r}?"
        if not _confirm_apply(ctx, prompt, yes):
            print("[yellow]Finish cancelled.[/yellow]")
            return
        if not controller.finish_goal(record_id, amount):
            print("[red]Finish failed;[/red] the goal needs both @s and @t.")
            ctx.exit(1)
        controller.db_manager.populate_dependent_tables()
        print(f"[green]✔ Recorded[/green] {amount} for {subject!r} ({record_id})")
        return

    when_text = " ".join(finish_parts[1:]).strip()
    if when_text:
        try:
            finish_dt = parse_with_offset(when_text, dt_parser.parse)
            if not isinstance(finish_dt, datetime):
                finish_dt = datetime.combine(finish_dt, datetime.min.time())
        except (ValueError, dt_parser.ParserError) as exc:
            print(f"[red]Could not parse finish datetime:[/red] {exc}")
            ctx.exit(1)
    else:
        finish_dt = datetime.now()

    finish_label = controller.fmt_user(finish_dt)

    prompt = f"Finish {record_id}: {subject!r}\nat {finish_label}?"
    if not _confirm_apply(ctx, prompt, yes):
        print("[yellow]Finish cancelled.[/yellow]")
        return

    try:
        changed = controller.finish_task(record_id, job_id=None, when=finish_dt)
    except Exception as exc:
        print(f"[red]Finish failed:[/red] {exc}")
        ctx.exit(1)

    if not changed:
        print("[yellow]No changes made; task may already be finished.[/yellow]")
        return

    controller.db_manager.populate_dependent_tables()
    print(f"[green]✔ Finished[/green] {subject!r} ({record_id})\nat {finish_label}")


@cli.command()
@click.argument("edit_parts", nargs=-1)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Apply the edit without prompting for confirmation.",
)
@click.pass_context
def edit(ctx, edit_parts, yes):
    """
    Replace a reminder's entire entry text.

    Usage: tklr edit RECORD_ID '<new full entry text>'
    """
    if not edit_parts:
        print("[red]Enter the record id to edit.[/red]")
        ctx.exit(1)

    id_text = edit_parts[0]
    try:
        record_id = int(id_text)
    except ValueError:
        print(f"[red]Invalid record id:[/red] {id_text!r}")
        ctx.exit(1)

    new_text = " ".join(edit_parts[1:]).strip()
    if not new_text:
        print("[red]Enter the new entry text.[/red]")
        ctx.exit(1)

    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    old_text = controller.get_entry_from_record(record_id)
    if not old_text:
        print(f"[red]No record found with id {record_id}.[/red]")
        ctx.exit(1)

    if new_text.strip() == old_text.strip():
        print(
            "[yellow]No changes; new text is identical to the current entry.[/yellow]"
        )
        return

    # Validate before showing the preview, so what's previewed is exactly
    # what -y would apply -- never a broken entry the user approved blind.
    draft = Item(env=env, raw=new_text, final=True, controller=controller)
    if not draft.parse_ok or not draft.itemtype:
        print(f"[red]✘ Invalid entry:[/red] {draft.parse_message}")
        ctx.exit(1)

    prompt = (
        f"Edit {record_id}:\n"
        f"  before: {old_text}\n"
        f"  after:  {new_text}\n"
        "Apply this change?"
    )
    if not _confirm_apply(ctx, prompt, yes):
        print("[yellow]Edit cancelled.[/yellow]")
        return

    try:
        changed = controller.apply_textual_edit(record_id, lambda _raw: new_text)
    except Exception as exc:
        print(f"[red]Edit failed:[/red] {exc}")
        ctx.exit(1)

    if not changed:
        print("[yellow]No changes made.[/yellow]")
        return

    controller.db_manager.populate_dependent_tables()
    print(f"[green]✔ Updated[/green] record {record_id}.")


@cli.command()
@click.argument("record_id", type=int)
@click.option(
    "--instance",
    "instance_text",
    metavar="DATETIME",
    help="Delete only this occurrence (required if the reminder repeats "
    "and you don't want to delete the whole thing).",
)
@click.option(
    "--from-instance",
    "from_instance_text",
    metavar="DATETIME",
    help="Delete this occurrence and all subsequent ones.",
)
@click.option(
    "--record",
    "whole_record",
    is_flag=True,
    help="Delete the entire reminder (all occurrences/jobs). Required "
    "explicitly for a repeating reminder; implied for a non-repeating one.",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Apply the deletion without prompting for confirmation.",
)
@click.pass_context
def delete(ctx, record_id, instance_text, from_instance_text, whole_record, yes):
    """
    Delete a reminder. This cannot be undone.

    For a reminder that repeats (@r), you must say which of --instance,
    --from-instance, or --record you mean -- there is no default.
    """
    scope_flags = [instance_text, from_instance_text, whole_record]
    if sum(1 for f in scope_flags if f) > 1:
        print(
            "[red]Specify only one of --instance, --from-instance, or --record.[/red]"
        )
        ctx.exit(1)

    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    record = controller.db_manager.get_record_as_dictionary(record_id)
    if not record:
        print(f"[red]No record found with id {record_id}.[/red]")
        ctx.exit(1)

    subject = record.get("subject") or "(untitled)"
    is_repeating = "RRULE" in (record.get("rruleset") or "")

    if is_repeating and not any(scope_flags):
        print(
            f"[red]Record {record_id} ({subject!r}) repeats.[/red] "
            "Specify one of:\n"
            "  --instance DATETIME       delete just that occurrence\n"
            "  --from-instance DATETIME  delete that occurrence and all later ones\n"
            "  --record                  delete the entire reminder"
        )
        ctx.exit(1)

    if not is_repeating and (instance_text or from_instance_text):
        print(
            f"[red]Record {record_id} ({subject!r}) does not repeat;[/red] "
            "--instance/--from-instance do not apply. Use --record, or omit "
            "the scope flags entirely."
        )
        ctx.exit(1)

    if instance_text:
        scope_desc = f"just the occurrence at {instance_text}"
    elif from_instance_text:
        scope_desc = f"the occurrence at {from_instance_text} and all later ones"
    else:
        scope_desc = "the entire reminder" + (" and all its jobs" if record.get("jobs") and record["jobs"] != "[]" else "")

    prompt = (
        f"Delete {record_id}: {subject!r}\n"
        f"  {scope_desc}?\n"
        "This cannot be undone."
    )
    if not _confirm_apply(ctx, prompt, yes):
        print("[yellow]Delete cancelled.[/yellow]")
        return

    if instance_text:
        ok = controller.delete_instance(record_id, instance_text=instance_text)
    elif from_instance_text:
        ok = controller.delete_this_and_future(record_id, instance_text=from_instance_text)
    else:
        controller.delete_record(record_id)
        ok = True

    if not ok:
        print(f"[red]Delete failed;[/red] check that the datetime given is valid.")
        ctx.exit(1)

    controller.db_manager.populate_dependent_tables()
    print(f"[green]✔ Deleted[/green] {scope_desc} for {subject!r} ({record_id}).")


@cli.command()
@click.argument("regex_parts", nargs=-1)
@click.pass_context
def find(ctx, regex_parts):
    """
    Search reminders whose subject or @d description matches a case-insensitive regex.

    Examples:
        tklr find waldo
        tklr find '(?i)project\\d+'
    """
    pattern = " ".join(regex_parts).strip()
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    matches = controller.db_manager.find_records(pattern)
    if not matches:
        if pattern:
            print(f"No reminders matched {pattern!r}.")
        else:
            print("No reminders found.")
        return

    for record_id, subject, _description, itemtype, _last_ts, _next_ts in matches:
        subj = subject or "(untitled)"
        print(f"{itemtype} {subj} (id {record_id})")

    suffix = "" if len(matches) == 1 else "es"
    print(f"{len(matches)} match{suffix}.")


@cli.command()
@click.argument("record_id", type=int)
@click.option(
    "--rich",
    is_flag=True,
    help="Use Rich colors/styling (default output is plain).",
)
@click.pass_context
def details(ctx, record_id, rich):
    """
    Display the details for a reminder with the provided id.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    try:
        title, lines, _ = controller.get_details_for_record(record_id)
    except Exception:
        print(f"[red]No record found with id {record_id}.[/red]")
        ctx.exit(1)

    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,
        highlight=False,
    )

    _print_detail_lines(console, lines, rich)


@cli.command("urgency-report")
@click.option(
    "--rich",
    "rich",
    flag_value=True,
    default=None,
    help="Use Rich colors/styling for this command.",
)
@click.option(
    "--plain",
    "rich",
    flag_value=False,
    help="Disable Rich colors/styling for this command.",
)
@click.option(
    "--width",
    type=click.IntRange(20, 300),
    default=None,
    help="Maximum line width for detail lines (default: terminal width).",
)
@click.pass_context
def urgency_report(ctx, rich, width):
    """
    Show the urgency model settings and the current ranking of all tasks,
    with a per-task breakdown of how each urgency score was computed.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]

    for line in format_urgency_report(env):
        click.echo(line)

    # ── ranked tasks section ────────────────────────────────────────────────
    rich = _resolve_rich_output(env, rich)
    is_tty = sys.stdout.isatty()
    console = Console(
        force_terminal=rich and is_tty,
        no_color=not rich,
        markup=rich,
        highlight=False,
    )

    controller = Controller(db_path, env)
    if width is None:
        width = shutil.get_terminal_size().columns - 2
    controller.width = max(20, width - 8)
    now = datetime.now()
    urgency_records = controller.db_manager.get_urgency()
    computed = get_urgency_computed_values(env)
    max_possible = computed["maximum_possible_urgency"]

    console.print(f"Tasks ({len(urgency_records)})")

    for (
        record_id,
        job_id,
        subject,
        urgency,
        color,
        status,
        weights_raw,
        pinned,
        datetime_id,
        instance_ts,
    ) in urgency_records:
        urgency_pct = round(100 * urgency)
        due_prefix = controller._agenda_due_prefix(instance_ts, now)
        subject_text = controller.apply_flags(record_id, subject)
        if due_prefix:
            subject_text = f"{due_prefix} {subject_text}"

        # Task line (mirrors agenda Tasks section)
        _print_markup_or_plain(console, f"  {urgency_pct:>3}  {subject_text}", rich)

        # Parse weights JSON
        weights: dict = {}
        if weights_raw:
            try:
                parsed = json.loads(weights_raw)
                if isinstance(parsed, dict):
                    weights = parsed
            except Exception:
                pass

        # Urgency explanation block
        if pinned:
            console.print(
                "      pinned (urgency forced to 100%)", markup=False, highlight=False
            )
        else:
            for line in format_task_urgency_explanation(
                weights, urgency_pct, max_possible
            ):
                console.print(line, markup=False, highlight=False)

        # Detail lines (entry + rruleset + id/cr/md), indented 6 spaces.
        # Each "line" from get_details_for_record may contain embedded \n
        # (format_tokens joins @d / @m blocks that way).  Split and re-indent.
        try:
            _, detail_lines, _ = controller.get_details_for_record(
                record_id,
                job_id=job_id,
                datetime_id=datetime_id,
                instance_ts=instance_ts,
            )
            detail_indent = "      "  # 6 spaces — first line of every detail element
            cont_indent = "        "  # 8 spaces — continuation sub-lines within entry
            first_content_line = True
            for line in detail_lines:
                plain = _plain_from_markup(line)
                if not plain.strip():
                    continue
                sub_lines = line.split("\n")
                for i, sub in enumerate(sub_lines):
                    sub_plain = _plain_from_markup(sub)
                    if not sub_plain.strip():
                        continue
                    # Continuation sub-lines (i > 0) within the entry get the
                    # extra 2-space indent; all other lines use detail_indent.
                    indent = (
                        cont_indent if (first_content_line and i > 0) else detail_indent
                    )
                    if rich:
                        console.print(f"{indent}{sub}")
                    else:
                        console.print(
                            f"{indent}{sub_plain}", markup=False, highlight=False
                        )
                first_content_line = False
        except Exception:
            pass
        console.print()  # blank separator between tasks


@cli.command()
@click.option(
    "--force",
    is_flag=True,
    help="Rebuild even if nothing appears to have changed.",
)
@click.pass_context
def rebuild(ctx, force):
    """
    Rebuild derived tables (DateTimes, Alerts, Notice, Urgency, BusyWeeks)
    from Records. Normally these refresh automatically as needed; this is
    a manual recovery path for when something looks stale.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    changed = controller.rebuild(force=force)
    if changed:
        print("[green]✔ Rebuilt derived tables.[/green]")
    else:
        print("[blue]Derived tables already up to date; nothing to rebuild.[/blue]")


@cli.command()
@click.pass_context
def doctor(ctx):
    """
    Check the database for records that have a schedule but no DateTimes
    rows — i.e., reminders that would silently be invisible in the
    schedule views and never alert. Run `tklr rebuild` to fix any found.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    controller = Controller(db_path, env)

    missing = controller.find_records_missing_datetimes()
    if not missing:
        print("[green]✔ No issues found.[/green]")
        return

    print(
        f"[red]✘ {len(missing)} record(s) have a schedule but no DateTimes rows:[/red]"
    )
    for record_id, itemtype, subject in missing:
        print(f"  {record_id}\t{itemtype} {subject}")
    print("\n[yellow]Run 'tklr rebuild --force' to fix.[/yellow]")
    ctx.exit(1)


@cli.command("dispatch-alerts")
@click.option(
    "--max-late",
    "max_late",
    default="60m",
    show_default=True,
    metavar="TIMEDELTA",
    help="Drop (without firing) any alert more than this overdue, e.g. "
    "'30m', '2h'. Prevents a scheduler that missed a long stretch from "
    "bursting out everything it missed at once.",
)
@click.pass_context
def dispatch_alerts(ctx, max_late):
    """
    Fire all due/overdue alerts and clear the ones that succeed.

    Alerts normally fire only while `tklr ui` is open (its tick loop is
    what executes [alerts] commands). This is the scheduler-friendly
    equivalent: run it from cron/systemd/launchd so alerts are delivered
    even when no TUI session is open. Safe to run alongside a live TUI --
    they coordinate via a lock file so an alert is never fired twice.
    """
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]

    try:
        max_late_seconds = td_str_to_seconds(max_late)
    except Exception:
        print(f"[red]Invalid --max-late value:[/red] {max_late!r}")
        ctx.exit(1)

    lock = FileLock(str(env.alerts_lock_path), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print(
            "[blue]tklr ui is currently running; it owns alert delivery. "
            "Skipping.[/blue]"
        )
        return

    try:
        controller = Controller(db_path, env)
        result = controller.dispatch_alerts(max_late_seconds=max_late_seconds)
    finally:
        lock.release()

    fired = result["fired"]
    dropped = result["dropped"]
    failed = result["failed"]

    if not (fired or dropped or failed):
        print("No alerts due.")
        return

    for _alert_id, alert_name, alert_command in dropped:
        print(f"[yellow]dropped (too late)[/yellow] {alert_name}: {alert_command}")
    for _alert_id, alert_name, alert_command in failed:
        print(f"[red]✘ failed, will retry[/red] {alert_name}: {alert_command}")

    print(
        f"\n{len(fired)} fired, {len(dropped)} dropped, {len(failed)} failed."
    )


@cli.command()
@click.argument("etm_dir", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--outfile",
    type=click.Path(dir_okay=False),
    help="Defaults to [--home]/etm.txt",
)
@click.option(
    "--secret",
    help="Secret from etm cfg.yaml used to decode @m values. Absent a valid 'secret', @m values will be left encoded. (default: None)",
)
@click.option(
    "--record-ids",
    is_flag=True,
    help="Append @# tags with the original etm record ids. (default: False)",
)
@click.option(
    "--include-archive",
    is_flag=True,
    help="Include archived etm entries. (default: False)",
)
@click.option(
    "--types",
    type=click.Choice(MIGRATION_ITEM_TYPES),
    multiple=True,
    help="Restrict migration to specific etm item types (default: all).",
)
@click.pass_context
def migrate(
    ctx,
    etm_dir,
    outfile,
    secret,
    record_ids,
    include_archive,
    types,
):
    """
    Convert ETM reminders into a Tklr batch-entry file for the current home.

    Migrated reminders will be extracted from the ``etm.json`` file in ETM_DIR .

    Example:

      tklr --home ~/.config/tklr migrate ~/etm
    """

    env = ctx.obj["ENV"]
    etm_dir_path = Path(etm_dir)
    outfile_path = Path(outfile) if outfile else env.home / "etm.txt"
    allowed = set(types) if types else None

    try:
        count = migrate_etm_directory(
            etm_dir_path,
            outfile_path,
            secret=secret,
            include_archive=include_archive,
            include_record_ids=record_ids,
            allowed_item_types=allowed,
        )
    except FileNotFoundError as exc:
        raise click.UsageError(str(exc)) from exc

    noun = "record" if count == 1 else "records"
    click.echo(f"Migrated {count} {noun} to {outfile_path}")


@cli.command("jot")
@click.argument("entry", nargs=-1)
@click.option(
    "--file",
    "-f",
    type=click.Path(exists=True),
    help="Path to file with multiple jot entries.",
)
@click.pass_context
def jot(ctx, entry, file):
    """Quickly add jot entries (itemtype '-') without worrying about '-' option parsing."""

    def normalize(entry_str: str) -> str:
        stripped = entry_str.strip()
        if not stripped:
            return ""
        if not stripped.startswith("-"):
            return f"- {stripped}"
        return stripped

    if entry:
        entries = [normalize(" ".join(entry))]
    elif file:
        content = get_raw_from_file(file)
        entries = [normalize(line) for line in content.splitlines() if line.strip()]
    else:
        raw = get_raw_from_stdin().strip()
        entries = [normalize(raw)] if raw else []

    entries = [e for e in entries if e]
    if not entries:
        print("[bold red]✘ No jot text provided.[/bold red]")
        return

    ctx.invoke(add, entry=tuple(entries), file=None, batch=False)


def _emit_jot_uses_report(
    env: TklrEnvironment,
    db_path: str,
    months: str,
    use_filter: str,
    verbose: bool,
    *,
    tag_pad: str = "  ",
) -> None:
    controller = Controller(db_path, env)
    step_minutes = env.config.ui.minutes

    try:
        start_date, end_date, label = parse_month_spec(months)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    start_dt = datetime.combine(start_date, datetime.min.time())
    end_dt = datetime.combine(end_date, datetime.min.time())
    rows = controller.db_manager.get_jot_uses_for_period(start_dt, end_dt)

    needle = (use_filter or "").strip().lower()
    if not needle or needle == "all":
        needle = ""

    month_map: dict[tuple[int, int], dict[str, list[dict]]] = {}
    month_totals: dict[tuple[int, int], int] = {}
    use_totals: dict[tuple[int, int], dict[str, int]] = {}
    total_minutes = 0
    for (
        dt_id,
        start_ts,
        _end_ts,
        subject,
        description,
        extent,
        record_id,
        job_id,
        use_name,
        itemtype,
    ) in rows:
        if not start_ts:
            continue
        start_dt = datetime_from_timestamp(start_ts)
        if not start_dt:
            continue
        use_label = use_name.strip() if use_name else "unassigned"
        if needle and needle not in use_label.lower():
            continue
        month_key = (start_dt.year, start_dt.month)
        extent_minutes = round_seconds_to_step_minutes(
            td_str_to_seconds(extent or ""), step_minutes
        )
        month_totals[month_key] = month_totals.get(month_key, 0) + extent_minutes
        use_totals.setdefault(month_key, {}).setdefault(use_label, 0)
        use_totals[month_key][use_label] += extent_minutes
        total_minutes += extent_minutes
        display_subject = subject or "(untitled)"
        if itemtype and itemtype != "-":
            display_subject = f"{itemtype} {display_subject}"
        month_map.setdefault(month_key, {}).setdefault(use_label, []).append(
            {
                "record_id": record_id,
                "job_id": job_id,
                "datetime_id": dt_id,
                "instance_ts": start_ts,
                "subject": display_subject,
                "description": description or "",
                "extent": extent or "",
                "extent_minutes": extent_minutes,
                "start_dt": start_dt,
            }
        )

    if not month_map:
        click.echo("No matching entries found.")
        return

    width = shutil.get_terminal_size((80, 20)).columns
    available_width = max(20, width - 2)

    def wrap_text(base: str, text: str, *, indent_width: int) -> list[str]:
        base_len = len(base)
        first_width = max(1, available_width - base_len - 1)
        rest_width = max(1, available_width - indent_width)
        first_parts = textwrap.wrap(text, width=first_width) or [""]
        lines = [f"{base} {first_parts[0]}".rstrip()]
        remaining = " ".join(first_parts[1:]).strip()
        if remaining:
            indent = " " * max(indent_width, 0)
            for extra in textwrap.wrap(remaining, width=rest_width):
                lines.append(f"{indent}{extra}")
        return lines

    _sort_key = lambda name: (name.lower() == "unassigned", name.lower())

    def _render_uses(
        use_labels: list[str],
        month_key: tuple[int, int],
        use_map: dict,
        indent: str,
        depth: int = 0,
    ) -> None:
        groups: dict[str, list[str]] = {}
        for label in use_labels:
            parts = label.split(".")
            prefix = ".".join(parts[: depth + 1]) if len(parts) > depth + 1 else label
            groups.setdefault(prefix, []).append(label)

        for prefix in sorted(groups.keys(), key=_sort_key):
            members = sorted(groups[prefix], key=_sort_key)
            if len(members) > 1:
                group_minutes = sum(
                    use_totals.get(month_key, {}).get(m, 0) for m in members
                )
                group_header = prefix
                if group_minutes > 0:
                    group_header = f"{group_header}: {format_decimal_hours(group_minutes, step_minutes)}"
                click.echo(f"{indent}{group_header}")
                _render_uses(members, month_key, use_map, f"{indent}  ", depth + 1)
            else:
                use_label = members[0]
                use_minutes = use_totals.get(month_key, {}).get(use_label, 0)
                use_header = use_label
                if use_minutes > 0:
                    use_header = f"{use_header}: {format_decimal_hours(use_minutes, step_minutes)}"
                click.echo(f"{indent}{use_header}")
                record_indent = f"{indent}{tag_pad}"
                for entry in use_map.get(use_label, []):
                    if entry["extent"]:
                        extent_str = format_decimal_hours(
                            entry["extent_minutes"], step_minutes
                        )
                    else:
                        extent_str = ""
                    extent_str = extent_str.rjust(4)
                    time_display = entry["start_dt"].strftime("%H:%M")
                    day_display = entry["start_dt"].strftime("%-d")
                    base = f"{record_indent}{time_display} {day_display} {extent_str}"
                    subject = controller.apply_flags(
                        entry["record_id"], entry["subject"]
                    )
                    for line in wrap_text(
                        base, subject, indent_width=len(record_indent)
                    ):
                        click.echo(line)
                    if verbose and entry["description"]:
                        detail_indent = " " * (len(base) + 1)
                        detail_lines = textwrap.wrap(
                            entry["description"],
                            width=max(1, available_width - len(detail_indent)),
                        )
                        for dline in detail_lines:
                            click.echo(f"{detail_indent}{dline}")

    title = f"Used Time - {label}"
    if total_minutes > 0:
        title = f"{title}: {format_decimal_hours(total_minutes, step_minutes)}"
    click.echo(title)
    for year, month in sorted(month_map.keys()):
        month_label = date(year, month, 1).strftime("%b %Y")
        month_minutes = month_totals.get((year, month), 0)
        if month_minutes > 0:
            month_label = (
                f"{month_label}: {format_decimal_hours(month_minutes, step_minutes)}"
            )
        click.echo(month_label)
        use_map = month_map[(year, month)]
        _render_uses(
            sorted(use_map.keys(), key=_sort_key), (year, month), use_map, "  "
        )


@cli.command("jots")
@click.option(
    "--months",
    default="",
    help="YYMM or YYMM-YYMM (inclusive). Defaults to previous+current month.",
)
@click.option(
    "--use",
    "use_filter",
    default="all",
    help="Filter uses by case-insensitive substring (default: all).",
)
@click.option(
    "--verbose",
    is_flag=True,
    help="Show @d details on a new indented line.",
)
@click.pass_context
def jots_report(ctx, months, use_filter, verbose):
    """List used time (jots, plus @u-tagged events/tasks), grouped by month then use."""
    env = ctx.obj["ENV"]
    db_path = ctx.obj["DB"]
    _emit_jot_uses_report(env, db_path, months, use_filter, verbose, tag_pad="  ")


if __name__ == "__main__":
    cli()
