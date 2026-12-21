"""Only mailbox UUIDs enter Celery; source bodies and cursors remain private."""

from time import monotonic

from billiard.exceptions import SoftTimeLimitExceeded
from celery import shared_task

from .mailbox_sync import due_mailbox_ids, run_mailbox_sync


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_mailbox_sync():
    dispatched, started = 0, monotonic()
    for connection_id in due_mailbox_ids():
        if monotonic() - started >= 20:
            break
        try:
            sync_mailbox.delay(str(connection_id))
            dispatched += 1
        except SoftTimeLimitExceeded:
            break
        except Exception:
            # The SQL due row remains available for the next Beat tick.
            break
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=120, time_limit=150)
def sync_mailbox(connection_id):
    return run_mailbox_sync(connection_id)


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_opportunity_workspaces():
    from .opportunity_workspace import due_workspace_ids
    dispatched, started = 0, monotonic()
    for workspace_id in due_workspace_ids():
        if monotonic() - started >= 20:
            break
        try:
            provision_opportunity_workspace.delay(str(workspace_id))
            dispatched += 1
        except Exception:
            break  # SQL rows remain due; no lost in-process-only callback.
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=300, time_limit=360)
def provision_opportunity_workspace(workspace_id):
    from .opportunity_workspace import run_workspace_setup
    return run_workspace_setup(workspace_id)


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_document_classifications():
    from .document_classification import due_classification_ids
    dispatched, started = 0, monotonic()
    for run_id in due_classification_ids():
        if monotonic() - started >= 20:
            break
        try:
            classify_opportunity_document.delay(str(run_id))
            dispatched += 1
        except Exception:
            break  # Durable SQL intents remain due for the next dispatch.
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=120, time_limit=150)
def classify_opportunity_document(run_id):
    from .document_classification import run_document_classification
    return run_document_classification(run_id)


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_opportunity_analyses():
    from .opportunity_analysis import due_analysis_ids
    for report_id in due_analysis_ids():
        try:
            analyze_opportunity_step.delay(str(report_id))
        except Exception:
            break  # SQL intent remains due even when the broker is unavailable.


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             # The final compile step reads every chunk: a ~1,450-file tender takes ~4 minutes,
             # which the former 180 s limit cut off as analysis_unavailable on every retry.
             # Keep below the step lease (ANALYSIS_LEASE in opportunity_analysis).
             soft_time_limit=600, time_limit=660)
def analyze_opportunity_step(report_id):
    from .opportunity_analysis import run_analysis_step, Report
    processed = run_analysis_step(report_id)
    # Continue incrementally without waiting for the next periodic dispatch.
    if processed:
        report = Report.objects.filter(pk=report_id, status='queued', lease_token__isnull=True).first()
        if report:
            try:
                analyze_opportunity_step.apply_async(args=[report_id], countdown=20 if report.error_code else 1)
            except Exception:
                pass
    return processed


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_opportunity_zip_imports():
    from .zip_import import due_zip_import_ids
    dispatched, started = 0, monotonic()
    for zip_import_id in due_zip_import_ids():
        if monotonic() - started >= 20:
            break
        try:
            import_opportunity_zip.delay(str(zip_import_id))
            dispatched += 1
        except Exception:
            break  # SQL intent remains due even when the broker is unavailable.
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=1500, time_limit=1740)  # large tender packages take minutes to extract
def import_opportunity_zip(zip_import_id):
    from .zip_import import run_zip_import
    return run_zip_import(zip_import_id)


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_proposal_builds():
    """Re-dispatch due standard proposal builds (DEC-TP-001); SQL rows are the source of truth."""
    from .proposal_engine_service import due_build_ids, engine_enabled, proposal_task
    if not engine_enabled():
        return {'dispatched': 0}
    dispatched, started = 0, monotonic()
    for job_id in due_build_ids():
        if monotonic() - started >= 20:
            break
        try:
            proposal_task(job_id).delay(str(job_id))
            dispatched += 1
        except Exception:
            break  # rows remain due for the next Beat tick
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=1500, time_limit=1740)
def build_technical_proposal(job_id):
    from .proposal_engine_service import run_build_job
    return run_build_job(job_id)


# A tender analysis job (DEC-TP-004) reads every selected tender PDF, with OCR for scanned tables:
# a large tender takes longer than a build, so it has its own time limit (below the analysis lease,
# ANALYSIS_LEASE_SECONDS in proposal_engine_service) and finishes without a retry.
@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=3600, time_limit=3780)
def analyse_tender_for_proposal(job_id):
    from .proposal_engine_service import run_build_job
    return run_build_job(job_id)


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def dispatch_planning_setups():
    """Re-dispatch due tender-to-Planning setups (DEC-TP-002); SQL rows are the source of truth."""
    from .planning_setup import due_setup_ids
    dispatched, started = 0, monotonic()
    for job_id in due_setup_ids():
        if monotonic() - started >= 20:
            break
        try:
            setup_planning_from_tender.delay(str(job_id))
            dispatched += 1
        except Exception:
            break  # rows remain due for the next Beat tick
    return {'dispatched': dispatched}


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=1500, time_limit=1740)   # copying up to 200 tender files
def setup_planning_from_tender(job_id):
    from .planning_setup import run_setup
    return run_setup(job_id)
