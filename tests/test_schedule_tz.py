"""
tests/test_schedule_tz.py — daily jobs run on US/Eastern, not the host clock.

The VPS clock is UTC. Before this fix the "15:45 ET" force-close fired at
15:45 UTC (10:45 ET), ending the session before the afternoon window.
"""

from datetime import datetime, time

import pytz
import schedule

import bot

ET = pytz.timezone("America/New_York")


def _daily_jobs():
    schedule.clear()
    bot.setup_schedule()
    jobs = [j for j in schedule.get_jobs() if j.at_time is not None]
    schedule.clear()
    return jobs


def test_every_daily_job_is_pinned_to_eastern():
    jobs = _daily_jobs()
    assert len(jobs) == 15            # 3 jobs x 5 weekdays
    assert all(str(j.at_time_zone) == "America/New_York" for j in jobs)


def test_daily_job_times():
    by_name = {}
    for j in _daily_jobs():
        by_name.setdefault(j.job_func.__name__, set()).add(j.at_time)
    assert by_name["pre_market_setup"] == {time(6, 0)}
    assert by_name["end_of_day"] == {time(15, 45)}
    assert by_name["send_report"] == {time(16, 5)}


def test_force_close_lands_at_1545_eastern():
    jobs = [j for j in _daily_jobs() if j.job_func.__name__ == "end_of_day"]
    for j in jobs:
        # next_run is naive local time; convert it to Eastern
        local = j.next_run.astimezone()          # attach the host's zone
        assert local.astimezone(ET).strftime("%H:%M") == "15:45"
