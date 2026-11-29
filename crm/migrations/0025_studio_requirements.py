"""Studio, phase 2: structured requests, typed notes, a supervisor and specialists.

What changes for existing data:
  * the person doing the work is now called the assignee (a designer or an ads expert can hold a task, not only an editor);
    the column is renamed in place, so every task keeps its person;
  * the team-only instruction field becomes ordinary coordinator notes (one per task that had text), then the field is dropped;
  * the questions each kind of request asks are copied in once and edited by an administrator from then on;
  * three roles are added (supervisor, creative specialist, ads expert).
Nothing is deleted except the emptied instruction field. The migration can be run backwards."""
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

STATUSES = [
    ('new', 'New request'), ('coordinator_review', 'Under coordinator review'), ('clarification', 'Clarification required'),
    ('ready', 'Ready for assignment'), ('assigned', 'Assigned'), ('editing', 'In progress'), ('internal_review', 'Internal review'),
    ('changes_internal', 'Changes required (internal)'), ('client_review', 'Client review'),
    ('revision_requested', 'Revision requested'), ('revision_in_progress', 'Revision in progress'),
    ('approved', 'Client approved'), ('scheduled', 'Scheduled'), ('delivered', 'Published / delivered'),
    ('on_hold', 'On hold'), ('cancelled', 'Cancelled'),
]
CATEGORIES = [('photo_edit', 'Photo editing'), ('creative', 'Creative design'), ('video', 'Video'), ('advertisement', 'Advertising'),
              ('website', 'Website'), ('campaign', 'Campaign'), ('other', 'Other')]
PRIORITIES = [('low', 'Low'), ('normal', 'Normal'), ('high', 'High'), ('urgent', 'Urgent')]
SOURCES = [('portal', 'Client portal'), ('whatsapp', 'WhatsApp'), ('call', 'Phone call'), ('email', 'Email'), ('meeting', 'Meeting'), ('other', 'Other')]
FIELD_KINDS = [('text', 'Short answer'), ('textarea', 'Long answer'), ('choice', 'One choice'), ('multichoice', 'Several choices'),
               ('date', 'Date'), ('url', 'Web address'), ('number', 'Number')]
NOTE_KINDS = [('coordinator', 'Coordinator note'), ('supervisor', 'Supervisor instruction'), ('production', 'Production note')]


def seed_questions(apps, schema_editor):
    from crm.modules.studio.brief_defaults import DEFAULT_BRIEFS
    BriefField = apps.get_model('crm', 'BriefField')
    for category, fields in DEFAULT_BRIEFS.items():
        for i, f in enumerate(fields):
            BriefField.objects.get_or_create(category=category, key=f['key'], defaults={
                'label': f['label'], 'kind': f['kind'], 'choices': f['choices'], 'required': f['required'],
                'help_text': f['help_text'], 'sort': (i + 1) * 10})


def unseed_questions(apps, schema_editor):
    apps.get_model('crm', 'BriefField').objects.all().delete()


def seed_roles(apps, schema_editor):
    from crm.core.roles import ROLE_TEMPLATES
    Role = apps.get_model('crm', 'Role')
    for tpl in ROLE_TEMPLATES:
        if tpl['code'] in ('studio_supervisor', 'creative_specialist', 'ads_expert'):
            Role.objects.get_or_create(code=tpl['code'], defaults={
                'name': tpl['name'], 'description': tpl['description'], 'grants': tpl['grants'],
                'field_groups': tpl['field_groups'], 'home': tpl['home'], 'is_system': True})


def unseed_roles(apps, schema_editor):
    apps.get_model('crm', 'Role').objects.filter(code__in=('studio_supervisor', 'creative_specialist', 'ads_expert')).delete()


def instructions_to_notes(apps, schema_editor):
    WorkTask = apps.get_model('crm', 'WorkTask')
    WorkNote = apps.get_model('crm', 'WorkNote')
    for t in WorkTask.objects.exclude(internal_instructions=''):
        WorkNote.objects.create(task=t, kind='coordinator', body=t.internal_instructions, shared=False, author=t.coordinator,
                                author_name=(t.coordinator.get_full_name() or t.coordinator.get_username()) if t.coordinator_id else 'The team',
                                author_role='Coordinator', created_at=t.updated_at)


def notes_to_instructions(apps, schema_editor):
    WorkNote = apps.get_model('crm', 'WorkNote')
    for n in WorkNote.objects.filter(kind='coordinator', replaces__isnull=True, shared=False).order_by('id'):
        t = n.task
        if not t.internal_instructions:
            t.internal_instructions = n.body
            t.save(update_fields=['internal_instructions'])


class Migration(migrations.Migration):
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL), ('crm', '0024_retainer_stability')]

    operations = [
        # the person doing the work: editor -> assignee
        migrations.RemoveIndex(model_name='worktask', name='crm_worktas_editor__f34819_idx'),
        migrations.RenameField('WorkTask', 'editor', 'assignee'),
        migrations.AlterField(model_name='worktask', name='assignee', field=models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='assigned_tasks', to=settings.AUTH_USER_MODEL,
            help_text='The specialist doing the work: an editor, a designer or an ads expert.')),
        migrations.AddIndex(model_name='worktask', index=models.Index(fields=['assignee', 'status'], name='crm_worktas_assigne_6d2cec_idx')),

        # the task
        migrations.AddField('WorkTask', 'supervisor', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                                                       related_name='supervised_tasks', to=settings.AUTH_USER_MODEL)),
        migrations.AddField('WorkTask', 'client_deadline', models.DateField(blank=True, null=True, help_text='The date the client asked for.')),
        migrations.AlterField('WorkTask', 'deadline', models.DateField(blank=True, db_index=True, null=True, help_text='Our own deadline.')),
        migrations.AlterField('WorkTask', 'instructions', models.TextField(blank=True, help_text='What the client asked for. Visible to the client.')),

        # the request
        migrations.AddField('Requirement', 'source', models.CharField(choices=SOURCES, default='portal', max_length=10, help_text='Where the request first came from.')),
        migrations.AddField('Requirement', 'requested_by_name', models.CharField(blank=True, max_length=150, help_text='Who at the client asked, when someone else entered it.')),
        migrations.AddField('Requirement', 'title', models.CharField(blank=True, max_length=200)),
        migrations.AddField('Requirement', 'objective', models.TextField(blank=True, help_text='What the work is for.')),
        migrations.AddField('Requirement', 'platforms', models.CharField(blank=True, max_length=200, help_text='Where it will be used, separated by commas.')),
        migrations.AddField('Requirement', 'preferred_deadline', models.DateField(blank=True, null=True, help_text='The date the client asked for.')),
        migrations.AddField('Requirement', 'priority', models.CharField(choices=PRIORITIES, default='normal', max_length=8)),
        migrations.AddField('Requirement', 'reference_links', models.JSONField(blank=True, default=list)),
        migrations.AddField('Requirement', 'brief', models.JSONField(blank=True, default=list, help_text='The answers to the questions for this kind of request, with the question as it was asked.')),
        migrations.AddField('Requirement', 'coordinator', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                                                           related_name='coordinated_requirements', to=settings.AUTH_USER_MODEL)),

        # the two new steps, and the words used for the others
        migrations.AlterField('WorkTask', 'status', models.CharField(choices=STATUSES, db_index=True, default='new', max_length=24)),
        migrations.AlterField('WorkTask', 'resume_status', models.CharField(blank=True, max_length=24, help_text='Where it goes back to when taken off hold.')),
        migrations.AlterField('Requirement', 'on_behalf', models.BooleanField(default=False, help_text='Staff entered this for the client.')),

        migrations.CreateModel(name='BriefField', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('category', models.CharField(choices=CATEGORIES, db_index=True, max_length=20)),
            ('key', models.CharField(max_length=40)),
            ('label', models.CharField(max_length=200)),
            ('kind', models.CharField(choices=FIELD_KINDS, default='text', max_length=12)),
            ('choices', models.TextField(blank=True, help_text='One choice on each line, for the choice kinds.')),
            ('required', models.BooleanField(default=False)),
            ('help_text', models.CharField(blank=True, max_length=300)),
            ('sort', models.PositiveSmallIntegerField(default=0)),
            ('is_active', models.BooleanField(default=True)),
        ], options={'ordering': ['category', 'sort', 'id']}),
        migrations.AddConstraint('BriefField', models.UniqueConstraint(fields=('category', 'key'), name='crm_brief_field_once')),

        migrations.CreateModel(name='WorkNote', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('kind', models.CharField(choices=NOTE_KINDS, db_index=True, max_length=12)),
            ('body', models.TextField()),
            ('shared', models.BooleanField(default=False, help_text='Visible to the client.')),
            ('author_name', models.CharField(blank=True, max_length=150)),
            ('author_role', models.CharField(blank=True, max_length=60)),
            ('created_at', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
            ('author', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
            ('replaces', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='replaced_by', to='crm.worknote')),
            ('task', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='notes', to='crm.worktask')),
        ], options={'ordering': ['created_at', 'id']}),
        migrations.CreateModel(name='WorkNoteAck', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('response', models.CharField(blank=True, max_length=300)),
            ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
            ('note', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='acks', to='crm.worknote')),
            ('user', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
        ], options={'ordering': ['created_at', 'id']}),
        migrations.AddConstraint('WorkNoteAck', models.UniqueConstraint(fields=('note', 'user'), name='crm_note_ack_once')),

        migrations.RunPython(seed_questions, unseed_questions),
        migrations.RunPython(seed_roles, unseed_roles),
        migrations.RunPython(instructions_to_notes, notes_to_instructions),
        migrations.RemoveField('WorkTask', 'internal_instructions'),
    ]
