from datetime import date, timedelta

import pytest
from click.testing import CliRunner

from tklr.cli.main import cli


@pytest.fixture
def home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TKLR_HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def _run(*args):
    return CliRunner().invoke(cli, ["urgency-report", "--plain", *args])


def test_urgency_report_shows_settings_with_no_tasks(home):
    result = _run()

    assert result.exit_code == 0, result.output
    assert "Urgency report" in result.output
    assert "Current urgency model and settings:" in result.output
    assert "due:" in result.output
    assert "priority:" in result.output
    assert "maximum_possible_urgency" in result.output
    assert "Tasks (0)" in result.output


def test_urgency_report_ranks_and_explains_tasks(home, tmp_path):
    soon = (date.today() + timedelta(days=2)).isoformat()
    entries = tmp_path / "entries.txt"
    entries.write_text(f"~ file taxes @s {soon}\n...\n~ clean garage @p 1\n")
    # One add (a single process, as in real use) for both reminders.
    added = CliRunner().invoke(cli, ["add", "--file", str(entries)])
    assert added.exit_code == 0, added.output

    result = _run("--width", "100")

    assert result.exit_code == 0, result.output
    out = result.output
    assert "Tasks (2)" in out
    # Priority 1 (16) outranks a task due in two days (due ramps to 14).
    assert out.index("clean garage") < out.index("file taxes")
    # Each task gets a breakdown of its score and its entry.
    assert "priority(@p1 = 16)" in out
    assert "due(" in out
    assert "~ file taxes @s" in out


def test_urgency_report_rejects_too_narrow_width(home):
    result = _run("--width", "10")

    assert result.exit_code == 2
    assert "--width" in result.output
