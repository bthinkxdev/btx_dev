"""Studio becomes the Task Centre: tasks with no client, meetings and a supervisor's approval. Roles that already exist get the new
access; anything an administrator has already set for the studio on a role is left exactly as it is."""
import django.db.models.deletion
from django.db import migrations, models

CATEGORIES = [
    ('photo_edit', 'Photo editing'), ('creative', 'Creative design'), ('video', 'Video'), ('advertisement', 'Advertising'),
    ('website', 'Website'), ('campaign', 'Campaign'), ('meeting', 'Meeting'), ('other', 'Other'),
]
STATUSES = [
    ('new', 'New request'), ('coordinator_review', 'Under coordinator review'), ('clarification', 'Clarification required'),
    ('ready', 'Ready for assignment'), ('assigned', 'Assigned'), ('editing', 'In progress'), ('internal_review', 'Internal review'),
    ('changes_internal', 'Changes required (internal)'), ('supervisor_review', 'Supervisor approval'), ('client_review', 'Client review'),
    ('revision_requested', 'Revision requested'), ('revision_in_progress', 'Revision in progress'),
    ('approved', 'Client approved'), ('scheduled', 'Scheduled'), ('delivered', 'Published / delivered'),
    ('on_hold', 'On hold'), ('cancelled', 'Cancelled'),
]

GRANTS = {
    'team_member': {'view': 'own', 'edit': 'own'},
    'project_manager': {'view': 'team', 'create': 'team', 'edit': 'team', 'assign': 'team', 'approve': 'team'},
}


def give_access(apps, schema_editor):
    Role = apps.get_model('crm', 'Role')
    for code, grant in GRANTS.items():
        role = Role.objects.filter(code=code).first()
        if role is None or not isinstance(role.grants, dict) or role.grants.get('studio'):
            continue
        role.grants = {**role.grants, 'studio': dict(grant)}
        role.save(update_fields=['grants'])
    role = Role.objects.filter(code='studio_supervisor', name='Studio Supervisor').first()
    if role is not None and not Role.objects.filter(name='Supervisor').exists():
        role.name = 'Supervisor'
        role.description = ('Sees every task in the Task Centre and approves finished work. Can create tasks, leave instructions for the team, '
                            'reassign anyone and step in at any stage with a reason.')
        role.save(update_fields=['name', 'description'])


def take_access(apps, schema_editor):
    Role = apps.get_model('crm', 'Role')
    for code, grant in GRANTS.items():
        role = Role.objects.filter(code=code).first()
        if role is not None and isinstance(role.grants, dict) and role.grants.get('studio') == grant:
            role.grants = {k: v for k, v in role.grants.items() if k != 'studio'}
            role.save(update_fields=['grants'])
    Role.objects.filter(code='studio_supervisor', name='Supervisor').update(name='Studio Supervisor')


class Migration(migrations.Migration):

    dependencies = [('crm', '0033_attendance_rules')]

    operations = [
        migrations.AddField(
            model_name='worktask', name='needs_approval',
            field=models.BooleanField(default=False, help_text="A supervisor must approve the work before it goes to the client or is completed.")),
        migrations.AddField(model_name='worktask', name='meeting_at', field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(
            model_name='worktask', name='meeting_place',
            field=models.CharField(blank=True, help_text='An address, a room or a video call link.', max_length=300)),
        migrations.AlterField(
            model_name='requirement', name='client',
            field=models.ForeignKey(blank=True, help_text='Empty for an internal task.', null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='work_requirements', to='crm.client')),
        migrations.AlterField(
            model_name='worktask', name='client',
            field=models.ForeignKey(blank=True, help_text='Empty for an internal task.', null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='work_tasks', to='crm.client')),
        migrations.AlterField(model_name='requirement', name='category',
                              field=models.CharField(choices=CATEGORIES, db_index=True, default='photo_edit', max_length=20)),
        migrations.AlterField(model_name='worktask', name='category',
                              field=models.CharField(choices=CATEGORIES, db_index=True, default='photo_edit', max_length=20)),
        migrations.AlterField(model_name='worktask', name='status',
                              field=models.CharField(choices=STATUSES, db_index=True, default='new', max_length=24)),
        migrations.AlterField(model_name='workpackage', name='category', field=models.CharField(choices=CATEGORIES, max_length=20)),
        migrations.AlterField(model_name='qaitem', name='category', field=models.CharField(choices=CATEGORIES, db_index=True, max_length=20)),
        migrations.AlterField(model_name='brieffield', name='category', field=models.CharField(choices=CATEGORIES, db_index=True, max_length=20)),
        migrations.RunPython(give_access, take_access),
    ]
