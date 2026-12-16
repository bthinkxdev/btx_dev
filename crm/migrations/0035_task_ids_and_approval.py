"""Short task ids (#111 onwards), approval of a new task by a supervisor, and who has opened which task."""
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

FIRST = 111


def forwards(apps, schema_editor):
    Task, Event, Seq, Seen = (apps.get_model('crm', m) for m in ('WorkTask', 'WorkEvent', 'DocumentSequence', 'WorkSeen'))
    now = django.utils.timezone.now()
    n = FIRST
    for task in Task.objects.filter(number__isnull=False).order_by('created_at', 'id'):
        old, new = task.number, f'#{n}'
        Task.objects.filter(pk=task.pk).update(number=new)
        Event.objects.create(requirement_id=task.requirement_id, task_id=task.pk, kind='renumbered', actor_name='The system', actor_role='System',
                             summary=f'Its number changed from {old} to {new}.', field='number', old_value=old, new_value=new, visibility='internal')
        n += 1
    Seq.objects.update_or_create(doc_type='TASKID', fiscal_year='ALL', defaults={'prefix': '#', 'padding': 1, 'next_number': n})
    for task in Task.objects.filter(assignee__isnull=False):
        last = Event.objects.filter(task_id=task.pk, kind='assignment').order_by('-created_at', '-id').first()
        Task.objects.filter(pk=task.pk).update(assigned_at=last.created_at if last else task.created_at,
                                               assigned_by_id=last.actor_id if last else task.coordinator_id)
        # work that was already going on is not news to the person doing it
        Seen.objects.get_or_create(task_id=task.pk, user_id=task.assignee_id, defaults={'opened_at': now, 'seen_at': now})


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('crm', '0034_task_centre'),
    ]

    operations = [
        migrations.AddField(model_name='worktask', name='awaiting_ok',
                            field=models.BooleanField(db_index=True, default=False, help_text='A supervisor has not approved the creation of this task yet. Work cannot start.')),
        migrations.AddField(model_name='worktask', name='assigned_by',
                            field=models.ForeignKey(blank=True, help_text='Who gave it to the person who has it now.', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
        migrations.AddField(model_name='worktask', name='assigned_at',
                            field=models.DateTimeField(blank=True, help_text='When the person who has it now was given it.', null=True)),
        migrations.CreateModel(
            name='WorkSeen',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('opened_at', models.DateTimeField(help_text='The first look since the task was last given to someone.')),
                ('seen_at', models.DateTimeField(help_text='The latest look.')),
                ('task', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='seen_by', to='crm.worktask')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('task', 'user'), name='crm_work_seen_once')]},
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
