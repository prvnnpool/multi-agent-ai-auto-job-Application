"""
ApplicantAgent — automates job application form submission using Playwright.

RAG-powered form filling:
  1. For each form field, embed the label and search past answers (pgvector).
  2. If a similar answer exists (similarity >= 0.75), use it.
  3. Fallback to rule-based fill (phone, numeric→"2", Yes/No, N/A).
  4. If a field can't be answered, collect it and set status → MANUAL_REQUIRED.
  5. Manual answers submitted via frontend are saved as embeddings for next time.
"""

from __future__ import annotations

import json
import time
from typing import Any

import structlog

from app.exceptions import ApplicantAgentException, ApplicationTimeoutException
from app.models.user import User

log = structlog.get_logger(__name__)    

_FORM_TIMEOUT_MS = 60_000
_APPLY_TIMEOUT_MS = 120_000

# Stealth browser args for both LinkedIn and Naukri
_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-setuid-sandbox",
]
_STEALTH_SCRIPT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
)


class ApplicantAgent:
    """
    Automates form submission for approved job applications.

    Args:
        user: The :class:`User` instance on whose behalf to apply.
        linkedin_state: Decrypted LinkedIn OAuth state dict (or None).
    """

    def __init__(self, user: User, linkedin_state: dict | None = None) -> None:
        self._user = user
        self._linkedin_state = linkedin_state

    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #

    def apply(
        self,
        application_id: str,
        job_url: str,
        source: str,
        manual_answers: dict[str, str] | None = None,
    ) -> bool | str:
        """
        Submit an application for the given job URL.

        Args:
            application_id: The Application ID (for logging and embedding save).
            job_url: The URL of the job posting.
            source: One of ``LINKEDIN``, ``NAUKRI``.
            manual_answers: Dict of {question_label: answer} provided by user
                            for a previous MANUAL_REQUIRED application.

        Returns:
            True if submitted successfully.
            "MANUAL_REQUIRED" if unanswerable questions were found (caller
            should store pending_questions from the exception data).

        Raises:
            ApplicantAgentException: On unrecoverable automation failure.
            ApplicationTimeoutException: If the form takes too long.
        """
        log.info(
            "apply_started",
            user_id=str(self._user.id),
            application_id=application_id,
            source=source,
            has_manual_answers=bool(manual_answers),
        )

        handlers = {
            "LINKEDIN": self.fill_linkedin_form,
            "NAUKRI": self.fill_naukri_form,
        }
        handler = handlers.get(source)

        if handler is None:
            raise ApplicantAgentException(
                f"Automated application is not supported for source '{source}'."
            )

        return handler(
            job_url,
            application_id=application_id,
            manual_answers=manual_answers or {},
        )

    # ------------------------------------------------------------------ #
    # Platform handlers
    # ------------------------------------------------------------------ #

    def fill_linkedin_form(
        self,
        job_url: str,
        application_id: str = "",
        manual_answers: dict[str, str] | None = None,
    ) -> bool | str:
        """
        Attempt LinkedIn Easy Apply with RAG-powered form filling.

        Returns:
            True on success.
            "MANUAL_REQUIRED" if unanswerable questions remain — the caller
            should read ``self.pending_questions`` to store them on the application.

        Raises:
            ApplicantAgentException / ApplicationTimeoutException on failure.
        """
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright

        if not self._linkedin_state:
            raise ApplicantAgentException(
                "LinkedIn credentials are not available. Please reconnect LinkedIn."
            )

        manual_answers = manual_answers or {}
        # Will be populated if any field can't be answered
        self.pending_questions: list[str] = []

        # Lazy-load embedding service (sentence-transformers model loads once)
        try:
            from app.services.embedding_service import EmbeddingService
            emb_svc: EmbeddingService | None = EmbeddingService()
        except Exception:
            emb_svc = None
            log.warning("embedding_service_unavailable")

        user_id = str(self._user.id)
        phone = self._linkedin_state.get("phone", "")

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=_STEALTH_ARGS)
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 800},
                )
                context.add_init_script(_STEALTH_SCRIPT)

                cookies = self._linkedin_state.get("cookies", [])
                if cookies:
                    context.add_cookies(cookies)

                page = context.new_page()

                # Normalise regional subdomains (e.g. in.linkedin.com) to
                # www.linkedin.com so cookies captured from www sessions apply
                import re as _re
                job_url = _re.sub(
                    r"https://[a-z]{2}\.linkedin\.com/",
                    "https://www.linkedin.com/",
                    job_url,
                )

                try:
                    page.goto(job_url, timeout=_APPLY_TIMEOUT_MS)
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                    # LinkedIn is a React SPA — wait for network to settle so
                    # the job detail panel and Easy Apply button are rendered
                    try:
                        page.wait_for_load_state("networkidle", timeout=15000)
                    except PlaywrightTimeout:
                        pass  # networkidle can stall on polling SPAs; proceed
                except PlaywrightTimeout as exc:
                    raise ApplicationTimeoutException(
                        "Timed out navigating to LinkedIn job page."
                    ) from exc

                # Verify we landed on the job page, not a login/CAPTCHA wall
                current_url = page.url
                if "linkedin.com/login" in current_url or "checkpoint" in current_url:
                    raise ApplicantAgentException(
                        "LinkedIn session expired or requires re-authentication."
                    )

                # Find Easy Apply button — try multiple selectors, waiting for
                # each to appear since React may still be rendering
                _EASY_APPLY_SELECTORS = [
                    "button.jobs-apply-button",
                    "button[aria-label*='Easy Apply']",
                    "button[aria-label*='easy apply']",
                    ".jobs-apply-button",
                    "button:has-text('Easy Apply')",
                ]
                easy_apply_btn = None
                for selector in _EASY_APPLY_SELECTORS:
                    try:
                        page.wait_for_selector(selector, timeout=5000)
                        easy_apply_btn = page.query_selector(selector)
                        if easy_apply_btn:
                            break
                    except PlaywrightTimeout:
                        continue

                if not easy_apply_btn:
                    log.warning("linkedin_no_easy_apply_button", job_url=job_url)
                    browser.close()
                    return False

                easy_apply_btn.click()
                page.wait_for_timeout(2000)

                max_steps = 10
                for step in range(max_steps):
                    unanswered_this_step: list[str] = []

                    # --- Phone field ---
                    phone_field = page.query_selector(
                        "input[id*='phoneNumber'], input[name*='phone'], input[autocomplete='tel']"
                    )
                    if phone_field and phone:
                        phone_field.fill(phone)
                        _maybe_save(emb_svc, user_id, application_id, "Phone number", phone, "AUTO")

                    # --- Generic text/number inputs ---
                    for inp in page.query_selector_all(
                        "input[type='text']:not([id*='phone']):not([name*='phone']), "
                        "input[type='number']"
                    ):
                        try:
                            if inp.input_value():
                                continue  # already filled
                            label = _get_label(page, inp)
                            answer = _resolve_answer(
                                label, "text" if inp.get_attribute("type") != "number" else "number",
                                user_id, emb_svc, manual_answers,
                            )
                            if answer is not None:
                                inp.fill(answer)
                                _maybe_save(emb_svc, user_id, application_id, label, answer, "AUTO")
                            elif label:
                                unanswered_this_step.append(label)
                        except Exception:
                            pass

                    # --- Textarea inputs ---
                    for ta in page.query_selector_all("textarea"):
                        try:
                            if ta.input_value():
                                continue
                            label = _get_label(page, ta)
                            answer = _resolve_answer(label, "text", user_id, emb_svc, manual_answers)
                            if answer is not None:
                                ta.fill(answer)
                                _maybe_save(emb_svc, user_id, application_id, label, answer, "AUTO")
                            elif label:
                                unanswered_this_step.append(label)
                        except Exception:
                            pass

                    # --- Dropdowns ---
                    for sel in page.query_selector_all("select"):
                        try:
                            label = _get_label(page, sel)
                            answer = _resolve_answer(label, "select", user_id, emb_svc, manual_answers)
                            if answer is not None:
                                sel.select_option(label=answer)
                                _maybe_save(emb_svc, user_id, application_id, label, answer, "AUTO")
                            else:
                                # Pick first non-empty option as fallback
                                options = sel.query_selector_all("option")
                                for opt in options:
                                    val = opt.get_attribute("value") or ""
                                    if val and val.lower() not in ("", "select an option", "select"):
                                        sel.select_option(value=val)
                                        _maybe_save(emb_svc, user_id, application_id, label, val, "AUTO")
                                        break
                        except Exception:
                            pass

                    # --- Yes/No radios — prefer "Yes" ---
                    for yes_sel in [
                        "label:has-text('Yes')",
                        "input[type='radio'][value='Yes']",
                        "input[type='radio'][value='yes']",
                    ]:
                        for btn in page.query_selector_all(yes_sel):
                            try:
                                btn.click()
                            except Exception:
                                pass

                    # Accumulate unanswered questions
                    self.pending_questions.extend(unanswered_this_step)

                    # --- Navigation ---
                    submit_btn = page.query_selector("button[aria-label='Submit application']")
                    next_btn = page.query_selector("button[aria-label='Continue to next step']")
                    review_btn = page.query_selector("button[aria-label='Review your application']")

                    if submit_btn:
                        if self.pending_questions:
                            # Can't submit with unanswered required fields
                            log.warning(
                                "linkedin_pending_questions",
                                count=len(self.pending_questions),
                                questions=self.pending_questions,
                            )
                            browser.close()
                            return "MANUAL_REQUIRED"

                        submit_btn.click()
                        page.wait_for_timeout(2000)
                        log.info("linkedin_application_submitted", job_url=job_url)
                        browser.close()
                        return True
                    elif review_btn:
                        review_btn.click()
                        page.wait_for_timeout(1500)
                    elif next_btn:
                        next_btn.click()
                        page.wait_for_timeout(1500)
                    else:
                        log.warning("linkedin_no_progress_button", job_url=job_url, step=step)
                        break

                browser.close()
                return False

        except (ApplicantAgentException, ApplicationTimeoutException):
            raise
        except Exception as exc:
            log.error("linkedin_apply_failed", job_url=job_url, error=str(exc))
            raise ApplicantAgentException(f"LinkedIn apply failed: {exc}") from exc

    def fill_naukri_form(
        self,
        job_url: str,
        application_id: str = "",
        manual_answers: dict[str, str] | None = None,
    ) -> bool:
        """Attempt one-click apply on Naukri.com."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=_STEALTH_ARGS)
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 800},
                )
                context.add_init_script(_STEALTH_SCRIPT)

                naukri_cookies = (self._linkedin_state or {}).get("naukri_cookies", [])
                if naukri_cookies:
                    context.add_cookies(naukri_cookies)

                page = context.new_page()

                try:
                    page.goto(job_url, timeout=_APPLY_TIMEOUT_MS)
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                except PlaywrightTimeout as exc:
                    raise ApplicationTimeoutException(
                        "Timed out navigating to Naukri job page."
                    ) from exc

                apply_btn = page.query_selector(
                    "button#apply-button, button.apply-button, a[href*='apply']"
                )
                if not apply_btn:
                    log.warning("naukri_no_apply_button", job_url=job_url)
                    browser.close()
                    return False

                apply_btn.click()
                page.wait_for_timeout(3000)

                page_text = page.inner_text("body")
                for indicator in ["Applied", "Application submitted", "Successfully applied"]:
                    if indicator.lower() in page_text.lower():
                        log.info("naukri_application_submitted", job_url=job_url)
                        browser.close()
                        return True

                browser.close()
                log.warning("naukri_apply_uncertain_outcome", job_url=job_url)
                return False

        except (ApplicantAgentException, ApplicationTimeoutException):
            raise
        except Exception as exc:
            log.error("naukri_apply_failed", job_url=job_url, error=str(exc))
            raise ApplicantAgentException(f"Naukri apply failed: {exc}") from exc


# ------------------------------------------------------------------ #
# Helpers
# ------------------------------------------------------------------ #

def _get_label(page: Any, element: Any) -> str:
    """Extract the visible label text for a form field."""
    try:
        el_id = element.get_attribute("id") or ""
        if el_id:
            label_el = page.query_selector(f"label[for='{el_id}']")
            if label_el:
                return label_el.inner_text().strip()
        # Try aria-label
        aria = element.get_attribute("aria-label") or ""
        if aria:
            return aria.strip()
        # Try placeholder
        ph = element.get_attribute("placeholder") or ""
        if ph:
            return ph.strip()
    except Exception:
        pass
    return ""


def _resolve_answer(
    label: str,
    field_type: str,
    user_id: str,
    emb_svc: Any,
    manual_answers: dict[str, str],
) -> str | None:
    """
    Determine the best answer for a form field.

    Priority:
      1. Manual answer provided by user (exact label match, case-insensitive)
      2. RAG: semantic similarity search in past answers
      3. Rule-based: numeric→"2", text→None (caller marks as unanswered)

    Returns the answer string or None if unknown.
    """
    if not label:
        return None

    # 1. Manual answer override
    label_lower = label.lower()
    for k, v in manual_answers.items():
        if k.lower() == label_lower:
            return v

    # 2. RAG lookup
    if emb_svc:
        past = emb_svc.find_similar_answer(user_id, label)
        if past is not None:
            return past

    # 3. Rule-based fallback
    if field_type == "number":
        return "2"

    return None  # unanswered


def _maybe_save(
    emb_svc: Any,
    user_id: str,
    application_id: str,
    label: str,
    answer: str,
    source: str,
) -> None:
    """Save a Q&A pair to the embedding store if service is available."""
    if emb_svc and label and answer:
        emb_svc.save_answer(
            user_id=user_id,
            question=label,
            answer=answer,
            application_id=application_id or None,
            source=source,
        )
