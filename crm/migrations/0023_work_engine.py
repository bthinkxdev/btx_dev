"""Generalise the photo module into the work engine.

Nothing is copied and nothing is dropped: the five photo tables are renamed in place, so every row already stored is the same row
under a new name, with the same id. Then each gets a category (everything so far is photo editing), and the places that remembered
the old names are brought along: the permission grants on roles, the landing page of the two photo roles, and the one kind of
timeline entry that carried the old word. The migration can be run backwards."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

CATEGORIES = [('photo_edit', 'Photo editing'), ('creative', 'Creative design'), ('video', 'Video'), ('advertisement', 'Advertising'),
              ('website', 'Website'), ('campaign', 'Campaign'), ('other', 'Other')]


def grants_to_work(apps, schema_editor):
    Role = apps.get_model('crm', 'Role')
    for role in Role.objects.all():
        grants = dict(role.grants or {})
        changed = False
        if 'images' in grants:
            if 'studio' not in grants:
                grants['studio'] = grants['images']
            del grants['images']
            changed = True
        home = role.home
        if home.startswith('crm:image_'):
            role.home = 'crm:studio_' + home[len('crm:image_'):]
            changed = True
        if changed:
            role.grants = grants
            role.save(update_fields=['grants', 'home'])


def grants_to_images(apps, schema_editor):
    Role = apps.get_model('crm', 'Role')
    for role in Role.objects.all():
        grants = dict(role.grants or {})
        changed = False
        if 'studio' in grants:
            if 'images' not in grants:
                grants['images'] = grants['studio']
            del grants['studio']
            changed = True
        if role.home.startswith('crm:studio_'):
            role.home = 'crm:image_' + role.home[len('crm:studio_'):]
            changed = True
        if changed:
            role.grants = grants
            role.save(update_fields=['grants', 'home'])


def kinds_to_task(apps, schema_editor):
    WorkEvent = apps.get_model('crm', 'WorkEvent')
    WorkEvent.objects.filter(kind='image_added').update(kind='task_added')


def kinds_to_image(apps, schema_editor):
    WorkEvent = apps.get_model('crm', 'WorkEvent')
    WorkEvent.objects.filter(kind='task_added').update(kind='image_added')


class Migration(migrations.Migration):
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL), ('crm', '0022_image_voice')]

    operations = [
        migrations.RenameModel('ImageSubmission', 'Requirement'),
        migrations.RenameModel('ImageAsset', 'WorkTask'),
        migrations.RenameModel('ImageVersion', 'WorkVersion'),
        migrations.RenameModel('ImageEvent', 'WorkEvent'),
        migrations.RenameModel('ImageVoice', 'WorkVoice'),
        # these two name the field that is about to be renamed, so they go first and come back under the new name below
        migrations.RemoveConstraint(model_name='workversion', name='crm_image_version_once'),
        migrations.RemoveIndex(model_name='workevent', name='crm_imageev_asset_i_399a97_idx'),
        migrations.RenameField('WorkTask', 'submission', 'requirement'),
        migrations.RenameField('WorkEvent', 'submission', 'requirement'),
        migrations.RenameField('WorkVoice', 'submission', 'requirement'),
        migrations.RenameField('WorkVersion', 'asset', 'task'),
        migrations.RenameField('WorkEvent', 'asset', 'task'),
        migrations.RenameField('WorkVoice', 'asset', 'task'),
        # names the old module left behind: its indexes and the related names on people and clients
        migrations.RenameIndex(model_name='workevent', new_name='crm_workeve_visibil_e5a693_idx', old_name='crm_imageev_visibil_f80fed_idx'),
        migrations.RenameIndex(model_name='worktask', new_name='crm_worktas_editor__f34819_idx', old_name='crm_imageas_editor__b6531c_idx'),
        migrations.RenameIndex(model_name='worktask', new_name='crm_worktas_client__c8527b_idx', old_name='crm_imageas_client__43fb87_idx'),
        migrations.AddIndex(model_name='workevent', index=models.Index(fields=['task', 'created_at'], name='crm_workeve_task_id_634a60_idx')),
        migrations.AddConstraint(model_name='workversion', constraint=models.UniqueConstraint(fields=('task', 'number'), name='crm_work_version_once')),
        # every row so far is photo editing
        migrations.AddField(model_name='requirement', name='category',
                            field=models.CharField(choices=CATEGORIES, db_index=True, default='photo_edit', max_length=20)),
        migrations.AddField(model_name='worktask', name='category',
                            field=models.CharField(choices=CATEGORIES, db_index=True, default='photo_edit', max_length=20)),
        migrations.AlterField(model_name='clientaccess', name='client',
                              field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='portal_access', to='crm.client')),
        migrations.AlterField(model_name='clientaccess', name='user',
                              field=models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='portal_access', to=settings.AUTH_USER_MODEL)),
        migrations.AlterField(model_name='requirement', name='client',
                              field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='work_requirements', to='crm.client')),
        migrations.AlterField(model_name='requirement', name='submitted_by',
                              field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='submitted_requirements', to=settings.AUTH_USER_MODEL)),
        migrations.AlterField(model_name='worktask', name='client',
                              field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='work_tasks', to='crm.client')),
        migrations.AlterField(model_name='worktask', name='coordinator',
                              field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='coordinated_tasks', to=settings.AUTH_USER_MODEL)),
        migrations.AlterField(model_name='worktask', name='editor',
                              field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='edited_tasks', to=settings.AUTH_USER_MODEL)),
        migrations.AlterField(model_name='worktask', name='requirement',
                              field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='tasks', to='crm.requirement')),
        migrations.AlterField(model_name='worktask', name='title',
                              field=models.CharField(help_text='What this task is. For a photo, the file name the client sent.', max_length=255)),
        # the places that remembered the old names
        migrations.RunPython(grants_to_work, grants_to_images),
        migrations.RunPython(kinds_to_task, kinds_to_image),
    ]
