"""Client work: what a client asked for, and the tasks that deliver it.

A **Requirement** is one request from a client (a batch of photos to edit today; a video, a creative or a campaign brief as the
categories grow). It breaks into **WorkTasks**, the units people actually produce, and each task has its own status, people,
versions and timeline. Everything is linked to the existing Client, so there is one customer history. Versions and timeline rows
are append-only: an original is never overwritten, a removed task is archived, and an event can never be edited or deleted.

Photo editing is the first category. It was built as its own module and has been generalised in place, so the rows already
stored are the same rows, only renamed."""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .base import USER, MoneyField, TimeStamped

# What kind of work a requirement and its tasks are. Each category can have its own brief fields and number series.
CATEGORIES = [
    ('photo_edit', 'Photo editing'), ('creative', 'Creative design'), ('video', 'Video'), ('advertisement', 'Advertising'),
    ('website', 'Website'), ('campaign', 'Campaign'), ('development', 'Development'), ('bug', 'Bug'), ('qa', 'QA / testing'),
    ('meeting', 'Meeting'), ('other', 'Other'),
]
CATEGORY_LABELS = dict(CATEGORIES)
# The team's own engineering work. Never asked for by a client; a bug uses the task's priority as its severity.
ENGINEERING = ('development', 'bug', 'qa')
# What a client may ask for themselves, and what can have a brief, a package or a quality check. Meetings and engineering are the team's own.
CLIENT_CATEGORIES = [c for c in CATEGORIES if c[0] != 'meeting' and c[0] not in ENGINEERING]
# What to call one piece of work in a sentence. A client with a video must never read about their 'photo'. Each takes a plain 's'.
NOUNS = {'photo_edit': 'photo', 'creative': 'design', 'video': 'video', 'advertisement': 'ad', 'website': 'website update',
         'campaign': 'campaign', 'development': 'development task', 'bug': 'bug', 'qa': 'test', 'meeting': 'meeting', 'other': 'request'}
TEST_RESULTS = [('passed', 'Passed'), ('failed', 'Failed'), ('blocked', 'Blocked')]

# ---- the statuses. Order is the normal journey of a task.
STATUSES = [
    ('new', 'New request'), ('coordinator_review', 'Under coordinator review'), ('clarification', 'Clarification required'),
    ('ready', 'Ready for assignment'), ('assigned', 'Assigned'), ('editing', 'In progress'), ('internal_review', 'Internal review'),
    ('changes_internal', 'Changes required (internal)'), ('supervisor_review', 'Supervisor approval'), ('client_review', 'Client review'),
    ('revision_requested', 'Revision requested'), ('revision_in_progress', 'Revision in progress'),
    ('approved', 'Client approved'), ('scheduled', 'Scheduled'), ('delivered', 'Published / delivered'),
    ('on_hold', 'On hold'), ('cancelled', 'Cancelled'),
]
STATUS_LABELS = dict(STATUSES)
# Development, bug and QA tasks are named in the words developers use. The stages underneath are the same as every other task, so
# assigning, review, notifications, sign-off and reports all work unchanged: To do -> Developing -> Testing -> Completed, and Fix needed
# when testing sends it back.
ENGINEERING_STAGES = {
    'development': {'assigned': 'To do', 'editing': 'Developing', 'internal_review': 'Testing', 'changes_internal': 'Fix needed'},
    'bug': {'assigned': 'To do', 'editing': 'Fixing', 'internal_review': 'Testing', 'changes_internal': 'Fix needed'},
    'qa': {'assigned': 'To do', 'editing': 'Testing', 'internal_review': 'Results in review', 'changes_internal': 'Retest needed'},
}


def stage_name(category: str, status: str, client_step: bool) -> str:
    """What a stage is called on this kind of task, for the team. (Clients see CLIENT_LABELS.)"""
    if status == 'approved' and not client_step:
        return 'Completed'
    return ENGINEERING_STAGES.get(category, {}).get(status) or STATUS_LABELS.get(status, status)


# What a client sees. Clients never need to know our internal steps.
CLIENT_LABELS = {
    'new': 'Received', 'coordinator_review': 'Being checked', 'clarification': 'We have a question', 'ready': 'Being prepared', 'assigned': 'Being prepared',
    'editing': 'Being edited', 'internal_review': 'Being checked', 'changes_internal': 'Being checked', 'supervisor_review': 'Being checked',
    'client_review': 'Ready for your review', 'revision_requested': 'Revision requested',
    'revision_in_progress': 'Being revised', 'approved': 'Approved', 'scheduled': 'Scheduled', 'delivered': 'Delivered',
    'on_hold': 'On hold', 'cancelled': 'Cancelled',
}

TONES = {
    'new': 'blue', 'coordinator_review': 'amber', 'scheduled': 'blue', 'clarification': 'amber', 'ready': 'blue', 'assigned': 'blue', 'editing': 'purple',
    'internal_review': 'amber', 'changes_internal': 'red', 'supervisor_review': 'amber', 'client_review': 'brand', 'revision_requested': 'red',
    'revision_in_progress': 'purple', 'approved': 'green', 'delivered': 'green', 'on_hold': 'grey', 'cancelled': 'grey',
}
CLIENT_TONES = {**TONES, 'ready': 'purple', 'assigned': 'purple', 'internal_review': 'purple', 'changes_internal': 'purple', 'supervisor_review': 'purple', 'coordinator_review': 'purple'}

# Statuses where work is still moving. Used for overdue, workload and "needs attention".
ACTIVE = ['new', 'coordinator_review', 'clarification', 'ready', 'assigned', 'editing', 'internal_review', 'changes_internal', 'supervisor_review',
          'client_review', 'revision_requested', 'revision_in_progress', 'scheduled']
WORKING = ['assigned', 'editing', 'changes_internal', 'revision_requested', 'revision_in_progress']   # with an editor
DONE = ['approved', 'delivered', 'cancelled']

PRIORITIES = [('low', 'Low'), ('normal', 'Normal'), ('high', 'High'), ('urgent', 'Urgent')]
PRIORITY_RANK = {'low': 0, 'normal': 1, 'high': 2, 'urgent': 3}

SOURCES = [('portal', 'Client portal'), ('whatsapp', 'WhatsApp'), ('call', 'Phone call'), ('email', 'Email'), ('meeting', 'Meeting'), ('other', 'Other')]
SOURCE_LABELS = dict(SOURCES)

NOTE_KINDS = [('coordinator', 'Coordinator note'), ('supervisor', 'Supervisor instruction'), ('production', 'Production note')]
NOTE_LABELS = dict(NOTE_KINDS)

FIELD_KINDS = [('text', 'Short answer'), ('textarea', 'Long answer'), ('choice', 'One choice'), ('multichoice', 'Several choices'),
               ('date', 'Date'), ('url', 'Web address'), ('number', 'Number')]

VERSION_KINDS = [('original', 'Original photo'), ('reference', 'Reference'), ('edit', 'Draft'), ('final', 'Production file')]
SERIES = {'edit': 'V', 'final': 'V', 'reference': 'R', 'original': 'O'}     # drafts and production files are the versions of the work
# How many drafts the person doing the work may send before a supervisor has to allow more. Each draft is sent once and never again.
MAX_DRAFTS = 6
QUESTION_AUDIENCES = [('team', 'The team'), ('client', 'The client')]

# What a client's package covers, and what happens when work goes past it.
PUB_CHANNELS = [('instagram', 'Instagram'), ('facebook', 'Facebook'), ('youtube', 'YouTube'), ('linkedin', 'LinkedIn'), ('x', 'X'),
                ('website', 'Website'), ('google_ads', 'Google Ads'), ('meta_ads', 'Meta Ads'), ('email', 'Email'), ('whatsapp', 'WhatsApp'),
                ('print', 'Print'), ('other', 'Other')]
PUB_STATES = [('planned', 'Planned'), ('published', 'Published'), ('cancelled', 'Cancelled')]
APPROVAL_CHANNELS = [('portal', 'Client portal'), ('whatsapp', 'WhatsApp'), ('call', 'Phone call'), ('email', 'Email'), ('meeting', 'Meeting'), ('other', 'Other')]
APPROVAL_LABELS = dict(APPROVAL_CHANNELS)

# Ads and campaigns. Performance is judged with dropdowns, never typed numbers: it is quick on a phone and the same words mean the same thing
# every time, so check-ins can be compared across clients.
AD_PLATFORMS = [('meta', 'Facebook and Instagram'), ('google_search', 'Google Search'), ('google_display', 'Google Display'), ('youtube', 'YouTube'),
                ('linkedin', 'LinkedIn'), ('x', 'X'), ('whatsapp', 'WhatsApp'), ('other', 'Other')]
AD_OBJECTIVES = [('awareness', 'Be seen (awareness)'), ('traffic', 'Visits to the website'), ('leads', 'Enquiries and leads'), ('sales', 'Sales'),
                 ('engagement', 'Likes, comments and shares'), ('installs', 'App installs'), ('other', 'Other')]
AD_STATES = [('draft', 'Being set up'), ('live', 'Live'), ('paused', 'Paused'), ('ended', 'Ended')]
AD_BUDGETS = [('daily', 'A day'), ('total', 'In total')]
AD_RESULTS = [('far_below', 'Far below the target'), ('below', 'A little below the target'), ('on_target', 'On target'), ('above', 'Above the target'),
              ('far_above', 'Well above the target')]
AD_COSTS = [('much_higher', 'Much higher than planned'), ('higher', 'A little higher than planned'), ('as_planned', 'As planned'),
            ('lower', 'A little lower than planned'), ('much_lower', 'Much lower than planned')]
AD_REACH = [('very_low', 'Very few people'), ('low', 'Fewer than hoped'), ('good', 'About right'), ('high', 'More than hoped')]
AD_VERDICTS = [('continue', 'Carry on as it is'), ('adjust', 'Change something'), ('scale', 'Spend more'), ('pause', 'Pause it'), ('stop', 'End it')]
AD_BAD = ('far_below', 'below')

EXTRA_KINDS = [('quota', 'Over the monthly allowance'), ('revision', 'Beyond the included revisions'), ('no_package', 'Not in the package')]
EXTRA_LABELS = dict(EXTRA_KINDS)
EXTRA_STATES = [('pending', 'Needs a decision'), ('chargeable', 'Chargeable extra'), ('included', 'Done at no charge')]
EXTRA_STATE_LABELS = dict(EXTRA_STATES)


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('Timeline rows cannot be changed.')

    def delete(self):
        raise ValidationError('Timeline rows cannot be deleted.')


class ClientAccess(TimeStamped):
    """Links a login to an existing client. A person with this link is a client user: they sign in at the same place as
    staff, and see only their own client's work, because the permission scope follows this link."""
    user = models.OneToOneField(USER, on_delete=models.PROTECT, related_name='portal_access')
    client = models.ForeignKey('crm.Client', on_delete=models.PROTECT, related_name='portal_access')

    class Meta:
        ordering = ['client__display_name', 'user__username']

    def __str__(self):
        return f'{self.user} for {self.client}'


class Requirement(TimeStamped):
    """One request from a client, such as a batch of photos. Created as a draft while files are uploading; the number is only
    given when it is submitted, so abandoned drafts never leave gaps."""
    number = models.CharField(max_length=20, unique=True, null=True, blank=True, editable=False)
    category = models.CharField(max_length=20, choices=CATEGORIES, default='photo_edit', db_index=True)
    client = models.ForeignKey('crm.Client', null=True, blank=True, on_delete=models.PROTECT, related_name='work_requirements',
                               help_text='Empty for an internal task.')
    submitted_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='submitted_requirements')
    on_behalf = models.BooleanField(default=False, help_text='Staff entered this for the client.')
    source = models.CharField(max_length=10, choices=SOURCES, default='portal', help_text='Where the request first came from.')
    requested_by_name = models.CharField(max_length=150, blank=True, help_text='Who at the client asked, when someone else entered it.')
    title = models.CharField(max_length=200, blank=True)
    objective = models.TextField(blank=True, help_text='What the work is for.')
    platforms = models.CharField(max_length=200, blank=True, help_text='Where it will be used, separated by commas.')
    preferred_deadline = models.DateField(null=True, blank=True, help_text="The date the client asked for.")
    priority = models.CharField(max_length=8, choices=PRIORITIES, default='normal')
    reference_links = models.JSONField(default=list, blank=True)
    brief = models.JSONField(default=list, blank=True, help_text='The answers to the questions for this kind of request, with the question as it was asked.')
    coordinator = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='coordinated_requirements')
    batch_token = models.CharField(max_length=40, unique=True, editable=False)
    note = models.TextField(blank=True, help_text='What the client asked for, in their own words.')
    submitted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    auto_submitted = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ['-id']

    def __str__(self):
        return self.number or f'Draft {self.pk}'

    @property
    def is_draft(self):
        return self.submitted_at is None

    @property
    def noun(self) -> str:
        return NOUNS.get(self.category, 'request')


class WorkTask(TimeStamped):
    """One unit of work (one photo to edit, one video, one campaign), tracked on its own from request to delivery."""
    number = models.CharField(max_length=20, unique=True, null=True, blank=True, editable=False)
    category = models.CharField(max_length=20, choices=CATEGORIES, default='photo_edit', db_index=True)
    requirement = models.ForeignKey(Requirement, on_delete=models.PROTECT, related_name='tasks')
    client = models.ForeignKey('crm.Client', null=True, blank=True, on_delete=models.PROTECT, related_name='work_tasks',
                               help_text='Empty for an internal task.')
    title = models.CharField(max_length=255, help_text='What this task is. For a photo, the file name the client sent.')
    status = models.CharField(max_length=24, choices=STATUSES, default='new', db_index=True)
    resume_status = models.CharField(max_length=24, blank=True, help_text='Where it goes back to when taken off hold.')
    priority = models.CharField(max_length=8, choices=PRIORITIES, default='normal', db_index=True)
    deadline = models.DateField(null=True, blank=True, db_index=True, help_text='Our own deadline.')
    client_deadline = models.DateField(null=True, blank=True, help_text='The date the client asked for.')
    deliverable = models.ForeignKey('crm.Deliverable', null=True, blank=True, on_delete=models.SET_NULL, related_name='studio_tasks',
                                    help_text='The monthly promise this work is part of.')
    coordinator = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='coordinated_tasks')
    supervisor = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='supervised_tasks')
    assignee = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='assigned_tasks',
                                 help_text='The specialist doing the work: an editor, a designer or an ads expert.')
    instructions = models.TextField(blank=True, help_text='What the client asked for. Visible to the client.')
    needs_approval = models.BooleanField(default=False, help_text='A supervisor must approve the work before it goes to the client or is completed.')
    awaiting_ok = models.BooleanField(default=False, db_index=True, help_text='A supervisor has not approved the creation of this task yet. Work cannot start.')
    assigned_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', help_text='Who gave it to the person who has it now.')
    assigned_at = models.DateTimeField(null=True, blank=True, help_text='When the person who has it now was given it.')
    meeting_at = models.DateTimeField(null=True, blank=True)
    meeting_place = models.CharField(max_length=300, blank=True, help_text='An address, a room or a video call link.')
    status_changed_at = models.DateTimeField(default=timezone.now)
    last_activity_at = models.DateTimeField(default=timezone.now, db_index=True)
    revision_count = models.PositiveSmallIntegerField(default=0)
    drafts_sent = models.PositiveSmallIntegerField(default=0, help_text='How many drafts have been sent for review. The next files uploaded belong to the next draft.')
    draft_limit = models.PositiveSmallIntegerField(default=MAX_DRAFTS, help_text='The most drafts allowed. A supervisor can allow more.')
    client_wait_since = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True, db_index=True)
    archived_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    archive_reason = models.CharField(max_length=300, blank=True)
    test_result = models.CharField(max_length=8, choices=TEST_RESULTS, blank=True, help_text='A QA task: the latest test run.')

    class Meta:
        ordering = ['-id']
        indexes = [models.Index(fields=['assignee', 'status']), models.Index(fields=['client', 'status'])]

    def __str__(self):
        return self.number or f'Task {self.pk}'

    @property
    def tone(self):
        return TONES.get(self.status, 'grey')

    @property
    def is_meeting(self) -> bool:
        return self.category == 'meeting'

    @property
    def has_client_step(self) -> bool:
        """Does a client look at this at the end? Internal tasks and meetings never reach one, and a client never sees either."""
        return self.client_id is not None and self.category != 'meeting'

    @property
    def client_name(self) -> str:
        return self.client.display_name if self.client_id else 'Internal task'

    @property
    def is_engineering(self) -> bool:
        return self.category in ENGINEERING

    @property
    def status_label(self) -> str:
        return stage_name(self.category, self.status, self.has_client_step)

    def stage(self, status: str) -> str:
        """Any stage's name on this task, such as the one it came from."""
        return stage_name(self.category, status, self.has_client_step)

    @property
    def client_tone(self):
        return CLIENT_TONES.get(self.status, 'grey')

    @property
    def client_label(self):
        if self.status == 'editing' and self.category != 'photo_edit':
            return 'In progress'
        return CLIENT_LABELS.get(self.status, self.get_status_display())

    @property
    def noun(self) -> str:
        if self.client_id is None and self.category != 'meeting':
            return 'task'
        return NOUNS.get(self.category, 'request')

    @property
    def is_overdue(self):
        from crm.core import india
        return bool(self.deadline and self.status in ACTIVE and self.deadline < india.today() and not self.archived_at)

    @property
    def is_active(self):
        return self.status in ACTIVE and not self.archived_at

    def original(self):
        return self.versions.filter(kind='original', superseded_at__isnull=True).order_by('-number').first()

    def latest_edit(self):
        return self.versions.filter(kind='edit').order_by('-number').first()

    @property
    def open_draft(self) -> int:
        """The draft that files uploaded now belong to."""
        return self.drafts_sent + 1

    def draft_files(self, n: int | None = None):
        """The files of one draft (the latest one sent, by default)."""
        return self.versions.filter(kind='edit', draft=self.drafts_sent if n is None else n).order_by('number')


class WorkSeen(models.Model):
    """When a person last looked at a task. It is what tells them a task is new or has changed, and tells whoever gave it out
    whether it has been opened."""
    task = models.ForeignKey(WorkTask, on_delete=models.CASCADE, related_name='seen_by')
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='+')
    opened_at = models.DateTimeField(help_text='The first look since the task was last given to someone.')
    seen_at = models.DateTimeField(help_text='The latest look.')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['task', 'user'], name='crm_work_seen_once')]


class WorkVersion(models.Model):
    """One stored file of an image. Rows are only ever added; a replaced original is marked superseded, never removed."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='versions')
    kind = models.CharField(max_length=10, choices=VERSION_KINDS, db_index=True)
    number = models.PositiveIntegerField(help_text='1, 2, 3... within the image')
    serial = models.PositiveIntegerField(null=True, blank=True, help_text='The number people see: the work (drafts and production files) is V1, V2...; references are R1, R2...; the client\'s own photos O1, O2...')
    label = models.CharField(max_length=60, blank=True, help_text='Original, First edit, Revision 1, Final')
    storage_key = models.CharField(max_length=400)
    thumb_key = models.CharField(max_length=400, blank=True)
    preview_key = models.CharField(max_length=400, blank=True, help_text='A JPEG copy for screens, for formats a browser cannot show.')
    proof_key = models.CharField(max_length=400, blank=True, help_text='A watermarked copy of a draft picture: what the client sees until it is delivered.')
    draft = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True, help_text='Which draft this file belongs to.')
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=60)
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    note = models.CharField(max_length=500, blank=True)
    client_visible = models.BooleanField(default=False, help_text='Edits become visible to the client when sent for review.')
    shared_at = models.DateTimeField(null=True, blank=True)
    is_final = models.BooleanField(default=False)
    superseded_at = models.DateTimeField(null=True, blank=True)
    # The client's decision on this one picture of a draft: approved, or changes asked with a reason and suggestions.
    decision = models.CharField(max_length=10, blank=True, choices=[('approved', 'Approved'), ('rejected', 'Changes asked')])
    decision_reason = models.TextField(blank=True)
    decision_suggestion = models.TextField(blank=True)
    decided_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    share_token = models.CharField(max_length=40, null=True, blank=True, unique=True, help_text='The private link that shows this picture, watermarked, to anyone who has it.')
    post = models.ForeignKey('crm.WorkEvent', null=True, blank=True, on_delete=models.PROTECT, related_name='attachments',
                             help_text='The message this file was sent with, when it came with one.')
    uploaded_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['number']
        constraints = [models.UniqueConstraint(fields=['task', 'number'], name='crm_work_version_once')]

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        if self.serial is None:          # files are only ever added, under the task's lock, so the next number in the series is free
            same = [k for k, prefix in SERIES.items() if prefix == SERIES[self.kind]]
            last = WorkVersion.objects.filter(task_id=self.task_id, kind__in=same).aggregate(m=models.Max('serial'))['m']
            self.serial = (last or 0) + 1
        super().save(*args, **kwargs)

    @property
    def short(self) -> str:
        """V3 for the work itself, R2 for a reference, O1 for the client's own photo."""
        return f'{SERIES[self.kind]}{self.serial}'

    @property
    def code(self) -> str:
        """Task number and version: #125-V3. Only the work itself is a version; references are #125-R1 and the client's own photos
        #125-O1. The same on the screen, in the link and in the downloaded file name."""
        return f'{self.task.number or "#" + str(self.task_id)}-{self.short}'

    @property
    def download_name(self) -> str:
        import mimetypes
        name = (self.original_name or '').replace('/', '-').replace('\\', '-').strip() or 'file'
        if '.' not in name[-6:]:
            name += mimetypes.guess_extension(self.mime_type or '') or ''
        return f'{self.code.lstrip("#")}-{name}'[:200]

    @property
    def media(self) -> str:
        """image, video, audio or document: decides how the file is shown. Only images have a picture to show."""
        mime = (self.mime_type or '').lower()
        for prefix in ('image', 'video', 'audio'):
            if mime.startswith(prefix + '/'):
                return prefix
        return 'document'

    @property
    def is_image(self) -> bool:
        return self.media == 'image'


class WorkPackage(TimeStamped):
    """What one client's agreement covers for one kind of work: how many a month, and how many revisions each one includes.
    A client with no package at all is not checked. Once they have one, work that goes past it is flagged for a person to decide;
    the client is never refused."""
    client = models.ForeignKey('crm.Client', on_delete=models.PROTECT, related_name='work_packages')
    contract = models.ForeignKey('crm.Contract', null=True, blank=True, on_delete=models.SET_NULL, related_name='work_packages',
                                 help_text='If set, the package follows this agreement: it moves to the renewal and ends when the agreement ends.')
    category = models.CharField(max_length=20, choices=CATEGORIES)
    title = models.CharField(max_length=120, blank=True, help_text='For example Gold social media plan.')
    monthly_quantity = models.PositiveSmallIntegerField(default=0, help_text='How many requests of this kind a month are included. 0 means no limit.')
    revisions_included = models.PositiveSmallIntegerField(null=True, blank=True, default=2,
                                                          help_text='How many rounds of changes each request includes. Empty means unlimited.')
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['client__display_name', 'category']
        constraints = [models.UniqueConstraint(fields=['client', 'category'], condition=models.Q(is_active=True), name='crm_work_package_once')]

    def __str__(self):
        return f'{self.client}: {self.get_category_display()}'

    @property
    def unlimited_revisions(self) -> bool:
        return self.revisions_included is None


class WorkExtra(models.Model):
    """Work that went past a client's package. Raised by the system, decided by a person: it is either a chargeable extra or done at
    no charge. Nothing here is billed automatically."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='extras')
    kind = models.CharField(max_length=12, choices=EXTRA_KINDS)
    sequence = models.PositiveSmallIntegerField(default=0, help_text='Which revision, for a revision extra.')
    detail = models.CharField(max_length=300)
    status = models.CharField(max_length=12, choices=EXTRA_STATES, default='pending', db_index=True)
    decided_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-id']
        constraints = [models.UniqueConstraint(fields=['task', 'kind', 'sequence'], name='crm_work_extra_once')]

    def __str__(self):
        return f'{self.task}: {self.get_kind_display()}'


class WorkPublication(models.Model):
    """Where and when finished work goes out: one row for each channel. Planned first, then marked published with the live link."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='publications')
    channel = models.CharField(max_length=12, choices=PUB_CHANNELS)
    status = models.CharField(max_length=10, choices=PUB_STATES, default='planned', db_index=True)
    planned_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    url = models.URLField(max_length=500, blank=True)
    note = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    published_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['planned_at', 'id']

    def __str__(self):
        return f'{self.task}: {self.get_channel_display()}'


class QaItem(models.Model):
    """One thing the team checks before work goes to the client. Administrators edit the list for each kind of work."""
    category = models.CharField(max_length=20, choices=CATEGORIES, db_index=True)
    label = models.CharField(max_length=200)
    sort = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['category', 'sort', 'id']

    def __str__(self):
        return f'{self.get_category_display()}: {self.label}'


class QaCheck(models.Model):
    """The result of one check on one version of the work. Rows are only added, so the record of what was checked and by whom stays."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='qa_checks')
    version = models.ForeignKey(WorkVersion, on_delete=models.PROTECT, related_name='qa_checks')
    label = models.CharField(max_length=200, help_text='The check as it was worded at the time.')
    passed = models.BooleanField(default=False)
    note = models.CharField(max_length=300, blank=True)
    checked_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    checked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['id']
        indexes = [models.Index(fields=['task', 'version'])]


class WorkApproval(models.Model):
    """How the client decided: who, by which route, when, and the proof when a team member recorded it for them."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='approvals')
    version = models.ForeignKey(WorkVersion, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    draft = models.PositiveSmallIntegerField(null=True, blank=True, help_text='The draft that was decided on.')
    decision = models.CharField(max_length=10, choices=[('approved', 'Approved'), ('revision', 'Asked for changes')])
    channel = models.CharField(max_length=10, choices=APPROVAL_CHANNELS, default='portal')
    given_by_name = models.CharField(max_length=150, blank=True, help_text='The person at the client who decided.')
    recorded_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    on_behalf = models.BooleanField(default=False, help_text='A team member recorded this for the client.')
    note = models.TextField(blank=True)
    evidence_key = models.CharField(max_length=400, blank=True)
    evidence_name = models.CharField(max_length=255, blank=True)
    evidence_mime = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-id']


class AdRecord(TimeStamped):
    """One ad or campaign running for a client: where, why, for how much and when. Performance is added as check-ins."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='ad_records')
    name = models.CharField(max_length=200)
    platform = models.CharField(max_length=14, choices=AD_PLATFORMS)
    objective = models.CharField(max_length=10, choices=AD_OBJECTIVES)
    status = models.CharField(max_length=8, choices=AD_STATES, default='draft', db_index=True)
    budget = MoneyField('Budget')
    budget_type = models.CharField(max_length=6, choices=AD_BUDGETS, default='total')
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    audience = models.CharField(max_length=300, blank=True)
    manager_url = models.URLField(max_length=500, blank=True, help_text='The address of this ad in the ad platform.')
    note = models.CharField(max_length=300, blank=True)
    went_live_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-id']

    def __str__(self):
        return f'{self.name} ({self.get_platform_display()})'

    @property
    def is_open(self) -> bool:
        return self.status != 'ended'

    def latest_checkin(self):
        return self.checkins.order_by('-id').first()


class AdCheckin(models.Model):
    """A look at how an ad is doing, judged with dropdowns. Rows are only added, so the trend is a true record."""
    ad = models.ForeignKey(AdRecord, on_delete=models.PROTECT, related_name='checkins')
    results = models.CharField(max_length=10, choices=AD_RESULTS)
    cost = models.CharField(max_length=12, choices=AD_COSTS)
    reach = models.CharField(max_length=9, choices=AD_REACH)
    verdict = models.CharField(max_length=8, choices=AD_VERDICTS)
    note = models.CharField(max_length=300, blank=True)
    checked_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-id']

    @property
    def is_bad(self) -> bool:
        return self.results in AD_BAD


class BriefField(models.Model):
    """One question asked for one kind of request. Administrators add, reword, reorder and switch off questions without a developer."""
    category = models.CharField(max_length=20, choices=CATEGORIES, db_index=True)
    key = models.CharField(max_length=40)
    label = models.CharField(max_length=200)
    kind = models.CharField(max_length=12, choices=FIELD_KINDS, default='text')
    choices = models.TextField(blank=True, help_text='One choice on each line, for the choice kinds.')
    required = models.BooleanField(default=False)
    help_text = models.CharField(max_length=300, blank=True)
    sort = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['category', 'sort', 'id']
        constraints = [models.UniqueConstraint(fields=['category', 'key'], name='crm_brief_field_once')]

    def __str__(self):
        return f'{self.get_category_display()}: {self.label}'

    @property
    def choice_list(self) -> list[str]:
        return [c.strip() for c in self.choices.splitlines() if c.strip()]


class WorkNote(models.Model):
    """What the team says about a task, kept apart by who says it: the coordinator, the supervisor or the specialist doing the work.
    A note is never edited or deleted. Changing one adds a new note that replaces it, and the old one stays on record.
    Only a coordinator note can be shared with the client, and only by choice."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='notes')
    kind = models.CharField(max_length=12, choices=NOTE_KINDS, db_index=True)
    body = models.TextField()
    shared = models.BooleanField(default=False, help_text='Visible to the client.')
    author = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    author_name = models.CharField(max_length=150, blank=True)
    author_role = models.CharField(max_length=60, blank=True)
    replaces = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='replaced_by')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.get_kind_display()}: {self.body[:50]}'

    def save(self, *args, **kwargs):
        if self.pk and WorkNote.objects.filter(pk=self.pk).exists():
            raise ValidationError('Notes cannot be changed. Add a new note that replaces it.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Notes cannot be deleted.')


class WorkNoteAck(models.Model):
    """A person on the task saying they have read an instruction, optionally with an answer. One each."""
    note = models.ForeignKey(WorkNote, on_delete=models.PROTECT, related_name='acks')
    user = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+')
    response = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [models.UniqueConstraint(fields=['note', 'user'], name='crm_note_ack_once')]


class WorkVoice(models.Model):
    """A short voice message, kept exactly as the phone recorded it. The server never converts or analyses it, so it costs
    almost nothing: a minute is roughly 100 to 200 KB."""
    requirement = models.ForeignKey(Requirement, on_delete=models.PROTECT, related_name='voices')
    task = models.ForeignKey(WorkTask, null=True, blank=True, on_delete=models.PROTECT, related_name='voices',
                              help_text='Empty means it is the client brief for the whole submission.')
    author = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    storage_key = models.CharField(max_length=400)
    mime_type = models.CharField(max_length=60)
    size = models.PositiveIntegerField()
    seconds = models.PositiveSmallIntegerField(default=0)
    visibility = models.CharField(max_length=10, default='client', choices=[('client', 'Client and team'), ('internal', 'Team only')])
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'Voice {self.pk} ({self.seconds}s)'


class WorkQuestion(models.Model):
    """A question from the person doing the work (or a coordinator) to the team or to the client. It stays open until someone answers,
    and the answer can bring reference files with it. Asking never stops the work. Answered once; the question and answer stay on record."""
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='questions')
    audience = models.CharField(max_length=10, choices=QUESTION_AUDIENCES, default='team')
    body = models.TextField()
    asked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    answer = models.TextField(blank=True)
    answered_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    answered_at = models.DateTimeField(null=True, blank=True, db_index=True)
    closed_without_answer = models.BooleanField(default=False, help_text='The person who asked said it is no longer needed.')

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.task}: {self.body[:50]}'

    @property
    def is_open(self) -> bool:
        return self.answered_at is None


class WorkTime(models.Model):
    """Time spent on a task. A session starts by itself when the person doing the work starts or resumes it and stops when the work
    leaves their hands; one person has one running session at a time. Time can also be added by hand. Sessions are never edited."""
    SOURCES = [('auto', 'Timer'), ('manual', 'Added by hand')]
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='times')
    user = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+')
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    minutes = models.PositiveIntegerField(default=0)
    source = models.CharField(max_length=10, choices=SOURCES, default='auto')
    note = models.CharField(max_length=300, blank=True)
    added_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')

    class Meta:
        ordering = ['-started_at', '-id']
        constraints = [models.UniqueConstraint(fields=['user'], condition=models.Q(ended_at__isnull=True, source='auto'), name='crm_work_time_one_running')]

    def __str__(self):
        return f'{self.task}: {self.user} {self.minutes} min'

    @property
    def running(self) -> bool:
        return self.source == 'auto' and self.ended_at is None


class WorkPin(models.Model):
    """A comment pinned to a spot on a picture: where (as a share of its width and height) and what should change there. A client's
    pin is seen by the team; a team pin stays inside the team. Resolved pins stay on record."""
    version = models.ForeignKey(WorkVersion, on_delete=models.PROTECT, related_name='pins')
    number = models.PositiveSmallIntegerField()
    x = models.FloatField()
    y = models.FloatField()
    body = models.TextField()
    author = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+')
    client_visible = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')

    class Meta:
        ordering = ['number']
        constraints = [models.UniqueConstraint(fields=['version', 'number'], name='crm_work_pin_number')]

    def __str__(self):
        return f'{self.version.code} pin {self.number}'


class WorkEvent(models.Model):
    """The timeline. Every action on a photo or a submission writes one row here: who, what, before and after, and when.
    Rows can be added and never changed or removed."""
    VISIBILITY = [('client', 'Client and team'), ('internal', 'Team only')]
    requirement = models.ForeignKey(Requirement, on_delete=models.PROTECT, related_name='events')
    task = models.ForeignKey(WorkTask, null=True, blank=True, on_delete=models.PROTECT, related_name='events')
    version = models.ForeignKey(WorkVersion, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    voice = models.ForeignKey(WorkVoice, null=True, blank=True, on_delete=models.PROTECT, related_name='events')
    kind = models.CharField(max_length=30, db_index=True)
    actor = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    actor_name = models.CharField(max_length=150, blank=True)
    actor_role = models.CharField(max_length=60, blank=True)
    summary = models.TextField(help_text='What happened, as the team reads it.')
    client_summary = models.TextField(blank=True, help_text='How the client reads it. Blank means the same as summary.')
    field = models.CharField(max_length=40, blank=True)
    old_value = models.TextField(blank=True)
    new_value = models.TextField(blank=True)
    reason = models.TextField(blank=True)
    visibility = models.CharField(max_length=10, choices=VISIBILITY, default='internal', db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [models.Index(fields=['task', 'created_at']), models.Index(fields=['visibility'])]

    def __str__(self):
        return f'{self.kind}: {self.summary[:60]}'

    def save(self, *args, **kwargs):
        if self.pk and WorkEvent.objects.filter(pk=self.pk).exists():
            raise ValidationError('Timeline rows cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Timeline rows cannot be deleted.')

    @property
    def text_for_client(self):
        return self.client_summary or self.summary
