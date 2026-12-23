"""Celery task for slow Team Chat work (BEE replies), used when Celery is set up."""
from celery import shared_task


@shared_task(name='teamchat.tasks.run_job', ignore_result=True)
def run_job(path, args):
    from importlib import import_module
    module_path, func = path.rsplit('.', 1)
    return getattr(import_module(module_path), func)(*args)
