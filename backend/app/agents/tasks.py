"""
Celery tasks for the AutoJobApplication platform.

Tasks are defined here and imported by the Celery worker.  Each task
creates its own Flask application context so that SQLAlchemy and other
extensions are available.

Task hierarchy:
  scout_task     — run ScoutAgent, create Application rows
  apply_task     — run ApplicantAgent for a single application
  followup_task  — run FollowupAgent for a single application
  tailor_resume_task — run TailorAgent, update Application.tailored_resume_url
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import structlog

from app import create_app, celery
from app.utils.constants import ApplicationStatus, EventType

log = structlog.get_logger(__name__)


def _get_app():
    """Return a Flask app instance for use within a task."""
    config_name = os.environ.get("FLASK_ENV", "development")
    return create_app(config_name)


# ---------------------------------------------------------------------------
# Scout task
# ---------------------------------------------------------------------------


@celery.task(bind=True, max_retries=3, default_retry_delay=60)
def scout_task(self, user_id: str, sources: list | None = None, max_jobs: int = 50) -> dict:
    """
    Discover new jobs for *user_id* using the ScoutAgent.

    Creates an Application row for each new job found (deduplicating by URL).
    Enqueues ``tailor_resume_task`` for each application with score >= 60.

    Returns:
        A dict with keys: ``jobs_found``, ``applications_created``,
        ``errors`` (list of error messages).
    """
    app = _get_app()
    with app.app_context():
        from app.agents.scout_agent import ScoutAgent
        from app.models import db
        from app.repositories.application_repository import ApplicationRepository
        from app.repositories.event_repository import EventRepository
        from app.repositories.user_repository import UserRepository
        from app.services.resume_service import ResumeService

        user_repo = UserRepository()
        app_repo = ApplicationRepository()
        event_repo = EventRepository()

        user = user_repo.get_by_id(user_id)
        if user is None:
            return {"error": "User not found", "jobs_found": 0, "applications_created": 0}

        # Fetch resume text for scoring
        resume_text = ""
        if user.resume_s3_key:
            try:
                resume_svc = ResumeService(
                    bucket=app.config["AWS_S3_BUCKET"],
                    aws_access_key_id=app.config.get("AWS_ACCESS_KEY_ID", ""),
                    aws_secret_access_key=app.config.get("AWS_SECRET_ACCESS_KEY", ""),
                    aws_region=app.config.get("AWS_REGION", "us-east-1"),
                )
                resume_text = resume_svc.download_resume_content(user.resume_s3_key)
            except Exception as exc:
                log.warning("scout_task_resume_fetch_failed", user_id=user_id, error=str(exc))

        event_repo.create(
            user_id=user_id,
            event_type=EventType.SCOUT_STARTED,
        )
        db.session.commit()

        # Decrypt LinkedIn cookies if available
        linkedin_cookies = []
        if user.linkedin_state_encrypted and user.linkedin_state_iv:
            try:
                import json as _json
                from app.services.encryption_service import EncryptionService
                enc_svc = EncryptionService(app.config.get("FERNET_KEY", ""))
                plaintext = enc_svc.decrypt(user.linkedin_state_encrypted, user.linkedin_state_iv)
                state = _json.loads(plaintext)
                linkedin_cookies = state.get("cookies", [])
                log.info("scout_linkedin_cookies_loaded", count=len(linkedin_cookies))
            except Exception as exc:
                log.warning("scout_linkedin_cookies_failed", error=str(exc))

        try:
            agent = ScoutAgent(
                user=user,
                groq_api_key=app.config.get("GROQ_API_KEY", ""),
                resume_text=resume_text,
                linkedin_cookies=linkedin_cookies,
            )
            jobs = agent.run(sources=sources, max_jobs=max_jobs)
        except Exception as exc:
            log.error("scout_agent_failed", user_id=user_id, error=str(exc))
            try:
                raise self.retry(exc=exc)
            except self.MaxRetriesExceededError:
                return {"error": str(exc), "jobs_found": 0, "applications_created": 0}

        applications_created = 0
        errors = []
        for job in jobs:
            try:
                # Deduplicate
                existing = app_repo.get_by_job_url_and_user(user_id, job["job_url"])
                if existing:
                    continue

                application = app_repo.create(
                    user_id=user_id,
                    job_title=job["job_title"],
                    company=job["company"],
                    job_url=job["job_url"],
                    source=job["source"],
                    match_score=job.get("match_score"),
                    match_reason=job.get("match_reason"),
                    status=ApplicationStatus.PENDING,
                )
                db.session.commit()
                applications_created += 1

                # Enqueue tailoring for high-scoring jobs
                if job.get("match_score") and job["match_score"] >= 60:
                    tailor_resume_task.delay(user_id, str(application.id))

            except Exception as exc:
                db.session.rollback()
                errors.append(str(exc))
                log.error("scout_create_application_failed", error=str(exc))

        event_repo.create(
            user_id=user_id,
            event_type=EventType.SCOUT_COMPLETED,
            event_data={
                "jobs_found": len(jobs),
                "applications_created": applications_created,
            },
        )
        db.session.commit()

        return {
            "jobs_found": len(jobs),
            "applications_created": applications_created,
            "errors": errors,
        }


# ---------------------------------------------------------------------------
# Apply task
# ---------------------------------------------------------------------------


@celery.task(bind=True, max_retries=3, default_retry_delay=120)
def apply_task(self, user_id: str, application_id: str, _resume_manual: bool = False) -> dict:
    """
    Submit a job application for *application_id* using the ApplicantAgent.

    Updates the Application status to APPLIED or FAILED.

    Returns:
        A dict with keys: ``success`` (bool), ``error`` (str | None).
    """
    app = _get_app()
    with app.app_context():
        from app.agents.applicant_agent import ApplicantAgent
        from app.exceptions import ApplicantAgentException, ApplicationTimeoutException
        from app.models import db
        from app.repositories.application_repository import ApplicationRepository
        from app.repositories.event_repository import EventRepository
        from app.repositories.user_repository import UserRepository
        from app.services.encryption_service import EncryptionService
        from app.services.user_service import UserService

        user_repo = UserRepository()
        app_repo = ApplicationRepository()
        event_repo = EventRepository()

        user = user_repo.get_by_id(user_id)
        if user is None:
            return {"success": False, "error": "User not found"}

        application = app_repo.get_by_user_and_id(user_id, application_id)
        if application is None:
            return {"success": False, "error": "Application not found"}

        # Move to IN_PROGRESS
        application.status = ApplicationStatus.IN_PROGRESS
        app_repo.save(application)
        event_repo.create(
            user_id=user_id,
            application_id=application_id,
            event_type=EventType.APPLICATION_STARTED,
        )
        db.session.commit()

        # Decrypt LinkedIn state
        linkedin_state = None
        if user.linkedin_state_encrypted and user.linkedin_state_iv:
            try:
                import json as _json
                enc_svc = EncryptionService(app.config.get("FERNET_KEY", ""))
                plaintext = enc_svc.decrypt(
                    user.linkedin_state_encrypted, user.linkedin_state_iv
                )
                linkedin_state = _json.loads(plaintext)
            except Exception as exc:
                log.warning("apply_task_linkedin_decrypt_failed", error=str(exc))

        # Load manual answers if this is a retry after MANUAL_REQUIRED
        manual_answers: dict = {}
        if application.pending_questions and application.status == ApplicationStatus.MANUAL_REQUIRED:
            # manual_answers are stored in pending_questions as [{"question": q, "answer": a}, ...]
            for qa in (application.pending_questions or []):
                if isinstance(qa, dict) and "question" in qa and "answer" in qa:
                    manual_answers[qa["question"]] = qa["answer"]

        try:
            agent = ApplicantAgent(user=user, linkedin_state=linkedin_state)
            result = agent.apply(
                application_id=application_id,
                job_url=application.job_url,
                source=application.source,
                manual_answers=manual_answers,
            )

            if result is True:
                application.status = ApplicationStatus.APPLIED
                application.applied_at = datetime.now(timezone.utc)
                application.pending_questions = None
                event_repo.create(
                    user_id=user_id,
                    application_id=application_id,
                    event_type=EventType.APPLICATION_SUCCESS,
                )
            elif result == "MANUAL_REQUIRED":
                application.status = ApplicationStatus.MANUAL_REQUIRED
                # Store the unanswered question labels so frontend can prompt user
                application.pending_questions = [
                    {"question": q, "answer": ""} for q in agent.pending_questions
                ]
                log.info(
                    "apply_manual_required",
                    application_id=application_id,
                    questions=agent.pending_questions,
                )
            else:
                # Button not found / external redirect
                application.status = ApplicationStatus.FORM_REQUIRED
        except (ApplicantAgentException, ApplicationTimeoutException) as exc:
            application.status = ApplicationStatus.FAILED
            application.failed_at = datetime.now(timezone.utc)
            application.failure_reason = str(exc)
            event_repo.create(
                user_id=user_id,
                application_id=application_id,
                event_type=EventType.APPLICATION_FAILED,
                event_data={"reason": str(exc)},
            )
            app_repo.save(application)
            db.session.commit()
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            application.status = ApplicationStatus.FAILED
            application.failed_at = datetime.now(timezone.utc)
            application.failure_reason = str(exc)
            app_repo.save(application)
            db.session.commit()
            try:
                raise self.retry(exc=exc)
            except self.MaxRetriesExceededError:
                event_repo.create(
                    user_id=user_id,
                    application_id=application_id,
                    event_type=EventType.APPLICATION_FAILED,
                    event_data={"reason": str(exc)},
                )
                db.session.commit()
                return {"success": False, "error": str(exc)}

        app_repo.save(application)
        db.session.commit()
        return {"success": True, "error": None}


# ---------------------------------------------------------------------------
# Follow-up task
# ---------------------------------------------------------------------------


@celery.task(bind=True, max_retries=3, default_retry_delay=300)
def followup_task(self, user_id: str, application_id: str) -> dict:
    """
    Send a follow-up email for an applied application.

    Returns:
        A dict with keys: ``sent`` (bool), ``error`` (str | None).
    """
    app = _get_app()
    with app.app_context():
        from app.agents.followup_agent import FollowupAgent
        from app.repositories.application_repository import ApplicationRepository
        from app.repositories.event_repository import EventRepository
        from app.repositories.user_repository import UserRepository
        from app.services.email_service import EmailService

        user_repo = UserRepository()
        app_repo = ApplicationRepository()
        event_repo = EventRepository()

        email_svc = EmailService(
            api_key=app.config.get("SENDGRID_API_KEY", ""),
            from_email=app.config.get("SENDGRID_FROM_EMAIL", ""),
            from_name=app.config.get("SENDGRID_FROM_NAME", "AutoJobApp"),
            frontend_url=app.config.get("FRONTEND_URL", ""),
        )

        agent = FollowupAgent(
            user_repo=user_repo,
            app_repo=app_repo,
            event_repo=event_repo,
            email_service=email_svc,
        )

        try:
            sent = agent.send_followup(user_id=user_id, application_id=application_id)
            return {"sent": sent, "error": None}
        except Exception as exc:
            log.error("followup_task_failed", user_id=user_id, application_id=application_id, error=str(exc))
            try:
                raise self.retry(exc=exc)
            except self.MaxRetriesExceededError:
                return {"sent": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Tailor resume task
# ---------------------------------------------------------------------------


@celery.task
def tailor_resume_task(user_id: str, application_id: str) -> dict:
    """
    Tailor the user's resume for a specific application and upload it to S3.

    Updates ``Application.tailored_resume_url`` on success.

    Returns:
        A dict with keys: ``s3_key`` (str | None), ``error`` (str | None).
    """
    app = _get_app()
    with app.app_context():
        from app.agents.tailor_agent import TailorAgent
        from app.models import db
        from app.repositories.application_repository import ApplicationRepository
        from app.repositories.user_repository import UserRepository
        from app.services.resume_service import ResumeService

        user_repo = UserRepository()
        app_repo = ApplicationRepository()

        user = user_repo.get_by_id(user_id)
        if user is None or not user.resume_s3_key:
            return {"s3_key": None, "error": "User or resume not found"}

        application = app_repo.get_by_user_and_id(user_id, application_id)
        if application is None:
            return {"s3_key": None, "error": "Application not found"}

        resume_svc = ResumeService(
            bucket=app.config["AWS_S3_BUCKET"],
            aws_access_key_id=app.config.get("AWS_ACCESS_KEY_ID", ""),
            aws_secret_access_key=app.config.get("AWS_SECRET_ACCESS_KEY", ""),
            aws_region=app.config.get("AWS_REGION", "us-east-1"),
        )

        try:
            base_resume = resume_svc.download_resume_content(user.resume_s3_key)
        except Exception as exc:
            return {"s3_key": None, "error": f"Could not download resume: {exc}"}

        # Build job description from stored fields (may be sparse without scraping)
        job_description = (
            f"Job Title: {application.job_title}\n"
            f"Company: {application.company}\n"
            f"Source: {application.source}\n"
            f"URL: {application.job_url}"
        )

        try:
            agent = TailorAgent(
                user_id=user_id,
                groq_api_key=app.config.get("GROQ_API_KEY", ""),
                resume_service=resume_svc,
            )
            tailored_content = agent.tailor_resume(job_description, base_resume)
            s3_key = agent.upload_tailored_resume(user_id, application_id, tailored_content)

            application.tailored_resume_url = s3_key
            app_repo.save(application)
            db.session.commit()

            # Chain into the apply step now that the resume is tailored
            apply_task.delay(user_id, application_id)

            return {"s3_key": s3_key, "error": None}

        except Exception as exc:
            log.error(
                "tailor_task_failed",
                user_id=user_id,
                application_id=application_id,
                error=str(exc),
            )
            return {"s3_key": None, "error": str(exc)}
