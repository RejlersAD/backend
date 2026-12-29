"""Company project numbers (decision 2026-12-25).

A project number is 59 followed by five digits. The next number is the highest one in RADAI plus 1;
deleted projects count, so a number is never reused. Other code formats are ignored. People may still
type their own code (for example one reserved by Finance); the unique code check applies as before.
"""
from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

PATTERN = r'^59[0-9]{5}$'
FIRST, LAST = 5900001, 5999999
ATTEMPTS = 5


def next_project_code():
    from .project_models import Project

    # Every match has seven digits, so text order is number order. Project.objects includes deleted rows.
    highest = Project.objects.filter(code__regex=PATTERN).order_by('-code').values_list('code', flat=True).first()
    number = int(highest) + 1 if highest else FIRST
    if number > LAST:
        raise ValidationError({'code': 'The 59xxxxx project number range is full. Enter a project code.'})
    return str(number)


def save_with_next_code(save):
    """Call save(code) with the next number. If another person saved that number at the same moment,
    take the following one. Each try runs in its own savepoint."""
    from .project_models import Project

    for attempt in range(ATTEMPTS):
        code = next_project_code()
        try:
            with transaction.atomic():
                return save(code)
        except IntegrityError:
            if attempt == ATTEMPTS - 1 or not Project.objects.filter(code=code).exists():
                raise
