"""Workstream B read-only integration-linkage counts (V-07, V-08, V-11, V-17, V-23).

Read-only: SELECT/COUNT only, inside a transaction that is rolled back.
Prints counts only; no names, identifiers or record content.
"""
import os

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from django.apps import apps  # noqa: E402
from django.db import connection, transaction  # noqa: E402

CORE_PROJECT = apps.get_model('core', 'Project')


def m(label):
    return apps.get_model(*label.split('.'))


def fk_to(model, target):
    return [f for f in model._meta.get_fields()
            if getattr(f, 'related_model', None) is target and f.concrete and (f.many_to_one or f.one_to_one)]


def line(key, value):
    print(f'{key:<62} {value}')


def check(name, fn):
    try:
        fn()
    except Exception as exc:  # report and continue: one bad check must not hide others
        line(name, f'ERROR {type(exc).__name__}: {str(exc)[:120]}')


def v07():
    line('V-07 core.Project total', CORE_PROJECT.objects.count())
    for label in ('procurement.Project', 'planning_intelligence.PlanningProject', 'project_organizer.Project',
                  'procurement.PurchaseRequisition', 'procurement.PurchaseOrder', 'project_control.WBSNode',
                  'project_control.CostLedgerEntry', 'project_control.CommercialEvent'):
        model = m(label)
        for f in fk_to(model, CORE_PROJECT):
            qs = model._default_manager.all()
            line(f'V-07 {label}.{f.name} null / total', f'{qs.filter(**{f.name + "__isnull": True}).count()} / {qs.count()}')


def v07_award():
    Deal = m('sales.Deal')
    fields = fk_to(Deal, CORE_PROJECT)
    won = [f.name for f in Deal._meta.fields if f.name in ('stage', 'status')]
    line('V-07 sales.Deal -> core.Project fields', ','.join(f.name for f in fields) or 'none')
    for f in fields:
        line(f'V-07 sales.Deal.{f.name} set', Deal._default_manager.filter(**{f.name + '__isnull': False}).count())
    for name in won:
        values = Deal._default_manager.values_list(name, flat=True).distinct()[:20]
        line(f'V-07 sales.Deal.{name} values', ','.join(sorted(str(v) for v in values)))


def v08():
    Emp = m('hr_core.EmployeeMaster')
    Profile = m('rbac.UserProfile')
    line('V-08 EmployeeMaster without user / total', f'{Emp.objects.filter(user__isnull=True).count()} / {Emp.objects.count()}')
    line('V-08 UserProfile without canonical_employee / total',
         f'{Profile.objects.filter(canonical_employee__isnull=True).count()} / {Profile.objects.count()}')


def v11():
    for label in ('project_control.WBSNode', 'project_control.WBSActivityLink',
                  'project_control.RequisitionWBSLink', 'project_control.IntegratedBaseline'):
        line(f'V-11 {label} rows', m(label)._default_manager.count())
    PR = m('procurement.PurchaseRequisition')
    pr_fk = fk_to(PR, CORE_PROJECT)
    if pr_fk:
        on_project = PR.objects.filter(**{pr_fk[0].name + '__isnull': False})
        linked = m('project_control.RequisitionWBSLink')
        rel = [f for f in linked._meta.fields if getattr(f, 'related_model', None) is PR]
        if rel:
            ids = linked.objects.values_list(rel[0].name, flat=True)
            line('V-11 PRs on enterprise project without WBS link / on project',
                 f'{on_project.exclude(pk__in=ids).count()} / {on_project.count()}')


def v17():
    CE = m('project_control.CommercialEvent')
    line('V-17 CommercialEvent total', CE.objects.count())
    for row in CE.objects.values('event_type').order_by('event_type').distinct():
        t = row['event_type']
        qs = CE.objects.filter(event_type=t)
        line(f'V-17   {t}: total / ledger_rebuilt / processing_error',
             f'{qs.count()} / {qs.filter(ledger_rebuilt=True).count()} / {qs.exclude(processing_error="").exclude(processing_error__isnull=True).count()}')
    PO = m('procurement.PurchaseOrder')
    approved = PO.objects.filter(approved_at__isnull=False)
    keys = set(CE.objects.filter(event_type='po_approved').values_list('source_id', flat=True))
    line('V-17 approved POs without po_approved event / approved',
         f'{sum(1 for pk in approved.values_list("pk", flat=True) if str(pk) not in keys)} / {approved.count()}')
    Alloc = m('finance.InvoicePurchaseOrderAllocation')
    verified = Alloc.objects.filter(match_status='verified')
    keys = set(CE.objects.filter(event_type='invoice_verified').values_list('source_id', flat=True))
    line('V-17 verified invoice allocations without event / verified',
         f'{sum(1 for pk in verified.values_list("pk", flat=True) if str(pk) not in keys)} / {verified.count()}')
    line('V-17 CostLedgerEntry rows', m('project_control.CostLedgerEntry')._default_manager.count())


def v23():
    """Per enterprise project: which stages of award->Planning->WBS->PR->PO->invoice->ledger exist."""
    stages = [('planning', 'planning_intelligence.PlanningProject'), ('wbs', 'project_control.WBSNode'),
              ('pr', 'procurement.PurchaseRequisition'), ('po', 'procurement.PurchaseOrder'),
              ('ledger', 'project_control.CostLedgerEntry')]
    present = {}
    for key, label in stages:
        model = m(label)
        f = fk_to(model, CORE_PROJECT)
        present[key] = set(model._default_manager.filter(**{f[0].name + '__isnull': False})
                           .values_list(f[0].name, flat=True).distinct()) if f else None
        line(f'V-23 projects with {key}', 'n/a (no FK)' if f == [] else len(present[key]))
    usable = [k for k, v in present.items() if v is not None]
    full = set.intersection(*(present[k] for k in usable)) if usable else set()
    line(f'V-23 projects with full chain ({"+".join(usable)})', len(full))


with transaction.atomic():
    with connection.cursor() as cur:
        cur.execute('SET TRANSACTION READ ONLY')
    for name, fn in (('V-07', v07), ('V-07 award', v07_award), ('V-08', v08), ('V-11', v11),
                     ('V-17', v17), ('V-23', v23)):
        check(name, fn)
    transaction.set_rollback(True)
