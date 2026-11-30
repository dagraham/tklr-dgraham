import os
import shutil
import sys
import tomllib
from pathlib import Path
from typing import ClassVar, Dict, List, Optional

from jinja2 import Template
from pydantic import (
    BaseModel,
    Field,
    RootModel,
    ValidationError,
    field_validator,
    model_validator,
)

from .mask import generate_secret


class PriorityConfig(RootModel[dict[str, float]]):
    DEFAULTS: ClassVar[dict[str, float]] = {
        "first": 16.0,
        "second": 10.0,
        "third": 4.0,
        "fourth": 0.0,
        "fifth": -2.0,
    }

    _ALIASES: ClassVar[dict[str, str]] = {
        "1": "first",
        "2": "second",
        "3": "third",
        "4": "fourth",
        "5": "fifth",
        # Names used before first..fifth (February 2026).
        "next": "first",
        "high": "second",
        "medium": "third",
        "low": "fourth",
        "someday": "fifth",
    }

    @model_validator(mode="before")
    @classmethod
    def normalize_priority_names(cls, value):
        """
        Canonicalize urgency.priority keys to first..fifth and fill missing defaults.

        Accepts old names (next/high/...) and numeric names ("1".. "5") as input,
        but always stores/render as first..fifth.
        """
        if value is None:
            return dict(cls.DEFAULTS)

        # RootModel can receive {'root': {...}} or just {...}.
        raw = (
            value.get("root") if isinstance(value, dict) and "root" in value else value
        )
        if not isinstance(raw, dict):
            return dict(cls.DEFAULTS)

        normalized = dict(cls.DEFAULTS)
        for key, val in raw.items():
            canonical = cls._ALIASES.get(str(key), str(key))
            if canonical in cls.DEFAULTS and isinstance(val, (int, float)):
                normalized[canonical] = float(val)
        return normalized


# ─── Config Schema ─────────────────────────────────────────────────
class UIConfig(BaseModel):
    theme: str = Field("dark", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    show_completed: bool = True
    ampm: bool = False
    dayfirst: bool = False
    yearfirst: bool = True
    two_digit_year: bool = True
    history_weight: int = 3
    agenda_days: int = Field(3, ge=1)
    cli_rich: bool = False
    minutes: int = 6
    timer_warning_minutes: int = 90
    timer_urgent_minutes: int = 180
    palette: Dict[str, Dict[str, str]] = Field(default_factory=dict)
    current_command: str = ""
    current_path: str = "current.txt"

    @field_validator("minutes")
    @classmethod
    def validate_minutes(cls, value: int) -> int:
        allowed = {3, 6, 12, 15, 30}
        if value not in allowed:
            raise ValueError("minutes must be one of 3, 6, 12, 15, or 30")
        return value


class DueConfig(BaseModel):
    interval: str = "7d"
    max: float = 14.0


class PastdueConfig(BaseModel):
    interval: str = "1d"
    max: float = 2.0


class RecentConfig(BaseModel):
    interval: str = "6d"
    max: float = 5.0


class AgeConfig(BaseModel):
    interval: str = "96d"
    max: float = 16.0


class ExtentConfig(BaseModel):
    interval: str = "6h"
    max: float = 2.0


class BlockingConfig(BaseModel):
    count: int = 2
    max: float = 2.0


class TagsConfig(BaseModel):
    count: int = 3
    max: float = 2.0


class ProjectConfig(BaseModel):
    max: float = 2.0


class DescriptionConfig(BaseModel):
    max: float = 2.0


class ColorsConfig(BaseModel):
    min_hex_color: str = "#6495ed"
    max_hex_color: str = "#ffff00"
    min_urgency: float = 0.0
    steps: int = 10


class UrgencyConfig(BaseModel):
    colors: ColorsConfig = ColorsConfig()
    # project: float = 2.0
    due: DueConfig = DueConfig()
    pastdue: PastdueConfig = PastdueConfig()
    recent: RecentConfig = RecentConfig()
    age: AgeConfig = AgeConfig()
    extent: ExtentConfig = ExtentConfig()
    blocking: BlockingConfig = BlockingConfig()
    tags: TagsConfig = TagsConfig()
    project: ProjectConfig = ProjectConfig()
    description: DescriptionConfig = DescriptionConfig()

    priority: PriorityConfig = PriorityConfig(
        {
            "first": 16.0,
            "second": 10.0,
            "third": 4.0,
            "fourth": 0.0,
            "fifth": -2.0,
        }
    )


class TklrConfig(BaseModel):
    title: str = "Tklr Configuration"
    secret: str = Field(default_factory=generate_secret)
    num_completions: int = Field(6, ge=0)
    num_logs: int = Field(3, ge=0)
    alert_horizon: str = "24h"
    ui: UIConfig = UIConfig()
    alerts: dict[str, str] = {}
    urgency: UrgencyConfig = UrgencyConfig()
    bin_orders: Dict[str, List[str]] = Field(default_factory=dict)


CONFIG_TEMPLATE = """\
# DO NOT EDIT TITLE
title = "{{ title }}"

# secret: used to encode/decode masked (@m) fields.
secret = "{{ secret }}"

# num_completions: int >= 0
# For infinitely repeating tasks (@r with no &c / no &u):
#   0 -> keep all completions
#   N -> keep only the N most recent completions
num_completions = {{ num_completions }}

# num_logs: int >= 0
# For daily log files "logs/log_YYMMDD.md" and "logs/bug_YYMMDD.md":
#   0 -> keep all log files
#   N -> keep only the N most recent files for each kind (log and bug)
num_logs = {{ num_logs }}

# alert_horizon: timedelta string, e.g. "24h", "6h", "7d"
# How far ahead of now Alerts rows are generated/kept current. The TUI
# regenerates this window continuously, so 24h is plenty there. A
# scheduler (cron/systemd/launchd) running `tklr dispatch-alerts` only
# sees an alert if its row already exists, so set this past the longest
# gap you expect between scheduler runs (a week is comfortable).
alert_horizon = "{{ alert_horizon }}"

[ui]
# theme: str = name of a theme. Built in: dark, light, nord, gruvbox-dark,
# gruvbox-light, solarized-dark, solarized-light, catppuccin-mocha,
# catppuccin-latte. Add your own as $TKLR_HOME/themes/<name>.toml (see README).
# The Style view (S) lists all themes; press t there to try the next one.
theme = "{{ ui.theme }}"

# ampm: bool = true | false
# Use 12 hour AM/PM when true else 24 hour
ampm = {{ ui.ampm | lower }}

# history_weight: int
# Apply this weight to the prior history when computing
# the next offset for a task
history_weight = {{ ui.history_weight }}

# agenda_days: int >= 1
# Number of event days to display in Agenda view / CLI command.
agenda_days = {{ ui.agenda_days }}

# cli_rich: bool = true | false
# Use Rich colors/styling by default for CLI commands that support
# the --rich/--plain override pair.
cli_rich = {{ ui.cli_rich | lower }}

# minutes: int = 3 | 6 | 12 | 15 | 30
# Rounding step (in minutes) for jot extents.
minutes = {{ ui.minutes }}

# timer_warning_minutes: int (default 90)
# Minutes elapsed before the jot timer footer indicator turns to a warning color.
timer_warning_minutes = {{ ui.timer_warning_minutes }}

# timer_urgent_minutes: int (default 180)
# Minutes elapsed before the jot timer footer indicator turns to an urgent color.
timer_urgent_minutes = {{ ui.timer_urgent_minutes }}

# current_command: optional CLI snippet to run after saving changes in the UI.
# Example: 'days --end 8 --width 46'
# Prefix with '!' to run a standalone command/script (no automatic 'tklr').
# The output of this command is written to current_path (below).
current_command = "{{ ui.current_command }}"

# current_path: where current_command's output is written. A relative path is
# taken relative to the Tklr home directory; "~" is expanded. E.g., to keep an
# agenda page in iCloud for your phone, set current_command = "agenda --html"
# and current_path = "~/Library/Mobile Documents/com~apple~CloudDocs/agenda.html"
current_path = "{{ ui.current_path }}"

# dayfirst and yearfirst settings
# These settings are used to resolve ambiguous date entries involving
# 2-digit components. E.g., the interpretation of the date "12-10-11"
# with the various possible settings for dayfirst and yearfirst:
#
# dayfirst  yearfirst    date     interpretation  standard
# ========  =========  ========   ==============  ========
#   True     True      12-10-11    2012-11-10     Y-D-M ??
#   True     False     12-10-11    2011-10-12     D-M-Y EU
#   False    True      12-10-11    2012-10-11     Y-M-D ISO 8601
#   False    False     12-10-11    2011-12-10     M-D-Y US
#
# The defaults:
#   dayfirst = false
#   yearfirst = true
# correspond to the Y-M-D ISO 8601 standard.

# dayfirst: bool = true | false
dayfirst = {{ ui.dayfirst | lower }}

# yearfirst: bool = true | false
yearfirst = {{ ui.yearfirst | lower }}

# two_digit_year: bool = true | false
# If true, years are displayed using the last two digits, e.g.,
# 25 instead of 2025.
two_digit_year = {{ ui.two_digit_year | lower }}

# palette overrides (per theme). Uncomment any entries you want to override.
# Available keys: label_color, type_color, at_color, am_color, header_color,
# event_color, available_color, task_color, waiting_color, finished_color,
# note_color, pastdue_color, notice_color, goal_color, draft_color,
# bin_color, active_bin_color, chore_color, jot_color, jot_none, jot_extent,
# jot_use, jot_full, urgency_min_color, urgency_max_color, goal_min_color,
# goal_max_color, title_color, footer_color, dim_style, busy_color,
# conflict_color, allday_color, busy_header_color, match_color, status_info,
# status_warning, status_error
# The table name is the theme name, e.g. [ui.palette.nord].
#
# [ui.palette.dark]
# header_color = "#1f4b7a"
# jot_full = "#9ad1ff"
#
# [ui.palette.light]
# note_color = "#b56576"

{% if ui.palette %}
{% for theme, values in ui.palette | dictsort %}
[ui.palette.{{ theme }}]
{% for key, value in values | dictsort %}
{{ key }} = {{ value }}
{% endfor %}

{% endfor %}
{% endif %}

[alerts]
# dict[str, str]: character -> command_str.
# E.g., this entry
#   v = '/usr/bin/say -v Alex "{name}, {when}"'
# would, on my macbook, invoke the system voice to speak the name (subject)
# of the reminder and when (the time remaining until the scheduled datetime).
# The character "d" would be associated with this command so that, e.g.,
# the alert entry "@a 30m, 15m: d" would trigger this command 30
# minutes before and again 15 minutes before the scheduled datetime.
# Additional keys: start (scheduled datetime), time (spoken version of
# start), location, description.
{% for key, value in alerts.items() %}
{{ key }} = {{ value }}
{% endfor %}

# ─── Urgency Configuration ─────────────────────────────────────

[urgency.colors]
# The hex color "min_hex_color" applies to urgencies in [-1.0, min_urgency].
# Hex colors for the interval [min_urgency, 1.0] are broken into "steps"
# equal steps along the gradient from "min_hex_color" to "max_hex_color".
# These colors are used for tasks in the urgency listing.
min_hex_color = "{{ urgency.colors.min_hex_color }}"
max_hex_color = "{{ urgency.colors.max_hex_color }}"
min_urgency = {{ urgency.colors.min_urgency }}
steps = {{ urgency.colors.steps }}

[urgency.due]
# The "due" urgency increases from 0.0 to "max" as now passes from
# due - interval to due.
interval = "{{ urgency.due.interval }}"
max = {{ urgency.due.max }}


[urgency.pastdue]
# The "pastdue" urgency increases from 0.0 to "max" as now passes
# from due to due + interval.
interval = "{{ urgency.pastdue.interval }}"
max = {{ urgency.pastdue.max }}

[urgency.recent]
# The "recent" urgency decreases from "max" to 0.0 as now passes
# from modified to modified + interval.
interval = "{{ urgency.recent.interval }}"
max = {{ urgency.recent.max }}

[urgency.age]
# The "age" urgency  increases from 0.0 to "max" as now increases
# from modified to modified + interval.
interval = "{{ urgency.age.interval }}"
max = {{ urgency.age.max }}

[urgency.extent]
# The "extent" urgency increases from 0.0 when extent = "0m" to "max"
# when extent >= interval.
interval = "{{ urgency.extent.interval }}"
max = {{ urgency.extent.max }}

[urgency.blocking]
# The "blocking" urgency increases from 0.0 when blocked = 0 to "max"
# when blocked >= count.
count = {{ urgency.blocking.count }}
max = {{ urgency.blocking.max }}

[urgency.tags]
# The "tags" urgency increases from 0.0 when tags = 0 to "max" when
# when tags >= count.
count = {{ urgency.tags.count }}
max = {{ urgency.tags.max }}

[urgency.priority]
# The "priority" urgency corresponds to the value from "1" (highest) to
# "5" (lowest) of `@p` specified in the task. E.g, with "@p 3", the value
# would correspond to the "3" entry below. Absent an entry for "@p", the
# value 0.0 is used.
# Note: "first" is treated as the maximum priority when normalizing urgency.
{% for key, value in urgency.priority.items() %}
"{{ key }}" = {{ value }}
{% endfor %}

[urgency.description]
# The "description" urgency equals "max" if the task has an "@d" entry and
# 0.0 otherwise.
max = {{ urgency.description.max }}

[urgency.project]
# The "project" urgency equals "max" if the task belongs to a project and
# 0.0 otherwise.
max = {{ urgency.project.max }}

[bin_orders]
# Specify custom ordering of children for a root bin.
# Example:
#   seedbed = ["germinating", "sprouting", "growing", "flowering"]
{% for root, order_list in bin_orders.items() %}
{{ root }} = ["{{ order_list | join('","') }}"]
{% endfor %}

"""
# # ─── Commented Template ────────────────────────────────────
# CONFIG_TEMPLATE = """\
# title = "{{ title }}"
#
# [ui]
# # theme: str = 'dark' | 'light'
# theme = "{{ ui.theme }}"
#
# # ampm: bool = true | false
# ampm = {{ ui.ampm | lower }}
#
# # dayfirst: bool = true | false
# dayfirst = {{ ui.dayfirst | lower }}
#
# # yearfirst: bool = true | false
# yearfirst = {{ ui.yearfirst | lower }}
#
# [alerts]
# # dict[str, str]: character -> command_str
# {% for key, value in alerts.items() %}
# {{ key }} = '{{ value }}'
# {% endfor %}
#
# [urgency]
# # values for task urgency calculation
#
# # does this task or job have a description?
# description = {{ urgency.description }}
#
# # is this a job and thus part of a project?
# project = {{ urgency.project }}
#
# # Each of the "max/interval" settings below involves a
# # max and an interval over which the contribution ranges
# # between the max value and 0.0. In each case, "now" refers
# # to the current datetime, "due" to the scheduled datetime
# # and "modified" to the last modified datetime. Note that
# # necessarily, "now" >= "modified". The returned value
# # varies linearly over the interval in each case.
#
# [urgency.due]
# # Return 0.0 when now <= due - interval and max when
# # now >= due.
#
# max = {{ urgency.due.max }}
# interval = "{{ urgency.due.interval }}"
#
# [urgency.pastdue]
# # Return 0.0 when now <= due and max when now >=
# # due + interval.
#
# max = {{ urgency.pastdue.max }}
# interval = "{{ urgency.pastdue.interval }}"
#
# [urgency.recent]
# # The "recent" value is max when now = modified and
# # 0.0 when now >= modified + interval. The maximum of
# # this value and "age" (below) is returned. The returned
# # value thus decreases initially over the
#
# max = {{ urgency.recent.max }}
# interval = "{{ urgency.recent.interval }}"
#
# [urgency.age]
# # The "age" value is 0.0 when now = modified and max
# # when now >= modified + interval. The maximum of this
# # value and "recent" (above) is returned.
#
# max = {{ urgency.age.max }}
# interval = "{{ urgency.age.interval }}"
#
# [urgency.extent]
# # The "extent" value is 0.0 when extent = "0m" and max
# # when extent >= interval.
#
# max = {{ urgency.extent.max }}
# interval = "{{ urgency.extent.interval }}"
#
# [urgency.blocking]
# # The "blocking" value is 0.0 when blocking = 0 and max
# # when blocking >= count.
#
# max = {{ urgency.blocking.max }}
# count = {{ urgency.blocking.count }}
#
# [urgency.tags]
# # The "tags" value is 0.0 when len(tags) = 0 and max
# # when len(tags) >= count.
#
# max = {{ urgency.tags.max }}
# count = {{ urgency.tags.count }}
#
# [urgency.priority]
# # Priority levels used in urgency calculation.
# # These are mapped from user input `@p 1` through `@p 5`
# # so that entering "@p 1" entails the priority value for
# # "first", "@p 2" the priority value for "second" and so forth.
# #
# #   @p 1 = first     → most urgent
# #   @p 2 = second
# #   @p 3 = third
# #   @p 4 = fourth
# #   @p 5 = fifth     → least urgent
# #
# # Set these values to tune the effect of each level. Note
# # that omitting @p in a task is equivalent to setting
# # priority = 0.0 for the task.
#
# fifth  = {{ urgency.priority.fifth }}
# fourth = {{ urgency.priority.fourth }}
# third  = {{ urgency.priority.third }}
# second = {{ urgency.priority.second }}
# first  = {{ urgency.priority.first }}
#
# [bin_orders]
# # Specify custom ordering of children for a root bin.
# # Example:
# #   seedbed = ["seed", "germination", "seedling", "growth", "flowering"]
# {% for root, order_list in bin_orders.items() %}
# {{ root }} = ["{{ order_list | join('","') }}"]
# {% endfor %}

# ─── Save Config with Comments ───────────────────────────────


def _toml_str(value: str) -> str:
    """Render a Python string as a TOML string literal, choosing the quote
    style so the value round-trips even if it contains an apostrophe."""
    if "'" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _render_config(config: TklrConfig) -> str:
    """Render CONFIG_TEMPLATE, pre-quoting free-text string values so the
    result is always valid TOML regardless of what they contain."""
    context = config.model_dump()
    context["alerts"] = {k: _toml_str(v) for k, v in context.get("alerts", {}).items()}
    ui = context.get("ui") or {}
    palette = ui.get("palette")
    if palette:
        context["ui"] = dict(ui)
        context["ui"]["palette"] = {
            theme: {k: _toml_str(v) for k, v in values.items()}
            for theme, values in palette.items()
        }
    template = Template(CONFIG_TEMPLATE)
    return template.render(**context).strip() + "\n"


def save_config_from_template(config: TklrConfig, path: Path):
    path.write_text(_render_config(config), encoding="utf-8")
    print(f"✅ Config with comments written to: {path}")


# ─── Main Environment Class ───────────────────────────────


def collapse_home(path: str | Path) -> str:
    # Normalize without resolve()'s symlink-following: a symlinked
    # $TKLR_HOME (e.g. ~/tklr -> a cloud-sync folder) should still
    # display as the friendly symlink path, not its real target.
    str_path = os.path.abspath(str(Path(path).expanduser()))
    str_path = str_path.replace(str(Path.home()), "~")
    return str_path


class TklrEnvironment:
    def __init__(self):
        # self.cwd = Path.cwd()
        self._home = self._resolve_home()
        # self.usrhome = Path.home()
        self._config: Optional[TklrConfig] = None

    def get_paths(self):
        return [collapse_home(p) for p in [self.home, self.db_path, self.config_path]]

    def get_home(self):
        return collapse_home(self.home)

    @property
    def home(self) -> Path:
        return self._home

    @property
    def config_path(self) -> Path:
        return self.home / "config.toml"

    @property
    def db_path(self) -> Path:
        return self.home / "tklr.db"

    @property
    def alerts_lock_path(self) -> Path:
        """Lock file marking who currently owns alert delivery (the TUI's
        tick loop, or a `tklr dispatch-alerts` run) so both never fire the
        same alert. See filelock.FileLock in view.py / cli/main.py."""
        return self.home / "alerts.lock"

    def ensure(self, init_config: bool = True, init_db_fn: Optional[callable] = None):
        self.home.mkdir(parents=True, exist_ok=True)

        if init_config and not self.config_path.exists():
            save_config_from_template(TklrConfig(), self.config_path)

        if init_db_fn and not self.db_path.exists():
            init_db_fn(self.db_path)

    def load_config(self) -> TklrConfig:
        # Step 1: Create the file if it doesn't exist
        if not os.path.exists(self.config_path):
            self.home.mkdir(parents=True, exist_ok=True)
            config = TklrConfig()
            with open(self.config_path, "w", encoding="utf-8") as f:
                f.write(_render_config(config))
            print(f"✅ Created new config file at {self.config_path}")
            self._config = config
            return config

        # Step 2: Try to load and validate the config
        try:
            with open(self.config_path, "rb") as f:
                data = tomllib.load(f)
            config = TklrConfig.model_validate(data)
        except (ValidationError, tomllib.TOMLDecodeError) as e:
            # Do not let a broken file be replaced by defaults: preserve it
            # (plus a timestamped-free backup) and use defaults for this run
            # only, leaving the original on disk for the user to fix.
            backup = self.config_path.with_suffix(".toml.bad")
            shutil.copy2(self.config_path, backup)
            print(
                f"⚠️ Config error in {self.config_path}: {e}\n"
                f"   Original preserved at {backup}; using defaults for this run."
            )
            self._config = TklrConfig()
            return self._config

        # Step 3: Always regenerate the canonical version, but never
        # overwrite a good file with something that fails to parse.
        rendered = _render_config(config)

        with open(self.config_path, "r", encoding="utf-8") as f:
            current_text = f.read()

        if rendered != current_text:
            try:
                tomllib.loads(rendered)
            except tomllib.TOMLDecodeError as e:
                print(
                    f"⚠️ Internal error: regenerated config would be invalid "
                    f"TOML ({e}); leaving {self.config_path} unchanged."
                )
            else:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    f.write(rendered)
                print(f"✅ Updated {self.config_path} with any missing defaults.")

        self._config = config
        return config

    @property
    def config(self) -> TklrConfig:
        if self._config is None:
            return self.load_config()
        return self._config

    def _resolve_home(self) -> Path:
        cwd = Path.cwd()
        if (cwd / "config.toml").exists() and (cwd / "tklr.db").exists():
            return cwd

        env_home = os.getenv("TKLR_HOME")
        if env_home:
            return Path(env_home).expanduser()

        xdg_home = os.getenv("XDG_CONFIG_HOME")
        if xdg_home:
            return Path(xdg_home).expanduser() / "tklr"
        else:
            return Path.home() / ".config" / "tklr"
