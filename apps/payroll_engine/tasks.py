"""Payroll engine background jobs. Schedule: apps.payroll.config.BEAT_SCHEDULE."""
from celery import shared_task


@shared_task(name='payroll_engine.start_due_compensation')
def start_due_compensation() -> int:
    from .services.compensation import start_due
    return start_due()
