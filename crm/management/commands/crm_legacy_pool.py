"""Move the old overdue backlog into the legacy pool (or release a batch of it).

    python manage.py crm_legacy_pool                      # dry run: shows what would move, changes nothing
    python manage.py crm_legacy_pool --apply              # moves it
    python manage.py crm_legacy_pool --older-than-days 14 # how old the next follow-up date must be (default 7)
    python manage.py crm_legacy_pool --release            # release today's batch now (the daily job does this too)
    python manage.py crm_legacy_pool --undo               # put every legacy lead back in the active pool

Leads keep their owner, stage and history. Only the pool changes."""
from django.core.management.base import BaseCommand

from crm.models import Lead
from crm.modules.leads import pool


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--older-than-days', type=int, default=7)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--release', action='store_true')
        parser.add_argument('--undo', action='store_true')

    def handle(self, *args, **o):
        if o['release']:
            done = pool.release_all()
            self.stdout.write(f'Released legacy leads for {len(done)} people: {sum(done.values())} leads.')
            return
        if o['undo']:
            n = Lead.objects.filter(work_pool='legacy').update(work_pool='active')
            self.stdout.write(f'{n} leads are back in the active pool.')
            return
        qs = pool.legacy_candidates(o['older_than_days'])
        info = pool.summary(qs)
        self.stdout.write(f"{info['total']} open leads have a follow-up date more than {o['older_than_days']} days old.")
        for who, n in info['by_owner'].items():
            self.stdout.write(f'  {who}: {n}')
        self.stdout.write(f"  by stage: {info['by_stage']}")
        if not o['apply']:
            self.stdout.write('Dry run. Nothing was changed. Add --apply to move them.')
            return
        moved = pool.move_to_legacy(qs)
        self.stdout.write(self.style.SUCCESS(f'{moved} leads moved to the legacy pool.'))
