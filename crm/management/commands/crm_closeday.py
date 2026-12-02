"""Roll out Close Day.

    python manage.py crm_closeday status   # the mode, the soft-launch dates and how many people it applies to
    python manage.py crm_closeday start    # begin the soft launch (everything is recorded, nothing blocks) for the set number of days
    python manage.py crm_closeday hard     # switch it on for real now
    python manage.py crm_closeday off

After the soft launch ends the nightly job switches it to hard by itself."""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from crm.models import CompanySettings
from crm.modules.closeday import services as svc


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['status', 'start', 'hard', 'off'])

    def handle(self, *args, action, **o):
        if action == 'start':
            svc.start_soft_launch()
        elif action == 'hard':
            svc.switch_mode('hard')
        elif action == 'off':
            svc.switch_mode('off')
        c = CompanySettings.get()
        self.stdout.write(f'Close Day is {c.closeday_mode}.')
        if c.closeday_mode == 'soft' and c.closeday_soft_started_on:
            end = c.closeday_soft_started_on + timedelta(days=c.closeday_soft_days)
            self.stdout.write(f'Soft launch started {c.closeday_soft_started_on}, becomes hard on {end}.')
        self.stdout.write(f'Applies to {len(svc.gated_users())} salespeople (sales executive and telecaller roles).')
