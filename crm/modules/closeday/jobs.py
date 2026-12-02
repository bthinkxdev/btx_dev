"""Close Day jobs: turn the soft launch into the real thing, mark days nobody closed, and remind people before the end of the day."""
from __future__ import annotations

from datetime import timedelta

from crm.core import india

from . import services as svc


def nightly() -> dict:
    """Runs once a day: upgrade a finished soft launch, then record yesterday (and the two days before it) as missed if never closed."""
    upgraded = svc.upgrade_if_due()
    missed = 0
    for back in (1, 2, 3):
        missed += svc.mark_missed(india.today() - timedelta(days=back))
    return {'upgraded': upgraded, 'missed': missed}


def remind() -> int:
    return svc.remind()
