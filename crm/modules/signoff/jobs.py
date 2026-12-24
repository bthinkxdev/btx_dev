"""Sign-off jobs: send long-waiting requests up a level, and record yesterday's days that were never signed off."""
from __future__ import annotations

from datetime import timedelta

from crm.core import india

from . import services as svc


def escalate() -> int:
    return svc.escalate()


def nightly() -> int:
    return svc.record_missed(india.today() - timedelta(days=1))
