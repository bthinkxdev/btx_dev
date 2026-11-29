"""The one-time setting that lets a browser send a video or document straight to the studio's S3 bucket.

    python manage.py crm_studio_cors --origin https://crm.example.com          show the rule
    python manage.py crm_studio_cors --origin https://crm.example.com --apply  put it on the bucket

Without --apply nothing is changed: it prints the rule so it can be pasted into the bucket's Permissions > CORS box in the AWS
console. With --apply it adds the rule to what the bucket already has (it never removes another rule), using the credentials the
server already uses for the bucket. Credentials are never asked for or printed here."""
import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

MARK = 'btx-studio-direct-upload'


def rule(origins):
    return {
        'ID': MARK,
        'AllowedOrigins': origins,
        'AllowedMethods': ['POST', 'GET', 'HEAD'],
        'AllowedHeaders': ['*'],
        'ExposeHeaders': ['ETag'],
        'MaxAgeSeconds': 3600,
    }


class Command(BaseCommand):
    help = 'Print (or with --apply, add) the CORS rule that direct video and document uploads need on the studio S3 bucket.'

    def add_arguments(self, parser):
        parser.add_argument('--origin', action='append', default=[], help='The address people open the CRM at, e.g. https://crm.example.com. Repeat for more.')
        parser.add_argument('--apply', action='store_true', help='Add the rule to the bucket instead of only printing it.')

    def handle(self, *args, **opts):
        origins = [o.rstrip('/') for o in opts['origin']] or [o for o in getattr(settings, 'CSRF_TRUSTED_ORIGINS', []) if o.startswith('https://')]
        if not origins:
            raise CommandError('Say where the CRM is opened from, for example --origin https://crm.example.com')
        wanted = rule(origins)
        if not opts['apply']:
            self.stdout.write(json.dumps({'CORSRules': [wanted]}, indent=2))
            self.stdout.write(self.style.WARNING('\nNothing was changed. Paste this into the bucket (Permissions > Cross-origin resource sharing), or run again with --apply.'))
            return
        bucket = getattr(settings, 'CRM_IMAGE_BUCKET', '')
        if not bucket:
            raise CommandError('CRM_IMAGE_BUCKET is not set, so there is no bucket to change.')
        from crm.modules.studio import storage
        client = storage.get_storage().client
        try:
            current = client.get_bucket_cors(Bucket=bucket)['CORSRules']
        except Exception as exc:                       # no CORS yet is an error from S3, not an empty list
            current = [] if 'NoSuchCORSConfiguration' in str(exc) else None
            if current is None:
                raise CommandError(f'Could not read the bucket settings: {exc}') from exc
        kept = [r for r in current if r.get('ID') != MARK]
        client.put_bucket_cors(Bucket=bucket, CORSConfiguration={'CORSRules': kept + [wanted]})
        self.stdout.write(self.style.SUCCESS(f'Added the rule for {", ".join(origins)} to {bucket}. {len(kept)} other rule(s) were left as they were.'))
