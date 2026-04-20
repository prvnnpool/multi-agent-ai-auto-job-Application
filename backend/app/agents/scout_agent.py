"""
ScoutAgent — discovers new job postings from LinkedIn, Naukri, and Indeed.

Uses Playwright for browser automation and Groq API (llama-3.1-8b-instant)
to score each job against the user's resume and preferences.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import structlog
from groq import Groq

from app.exceptions import ScoutAgentException
from app.models.user import User

log = structlog.get_logger(__name__)

_GROQ_MODEL = "llama-3.1-8b-instant"
_SCORING_PROMPT = """You are a job-fit evaluator. Given a candidate's resume and a job description,
return a JSON object with exactly two keys:
  "score": integer from 0 to 100 (100 = perfect fit)
  "reason": one sentence explaining the score

Resume:
{resume}

Job Title: {job_title}
Company: {company}
Job Description:
{job_description}

Respond ONLY with valid JSON. No markdown, no explanation outside JSON."""


class ScoutAgent:
    """
    Discovers and scores job listings for a specific user.

    Args:
        user: The :class:`User` instance to scout for.
        groq_api_key: Groq API key for LLM scoring.
        resume_text: The user's base resume text (fetched by the calling task).
    """

    def __init__(
        self,
        user: User,
        groq_api_key: str,
        resume_text: str = "",
        linkedin_cookies: list | None = None,
        # Kept for backward-compat with new callers; ignored
        gemini_api_key: str = "",
        gemini_model: str = "",
    ) -> None:
        self._user = user
        self._groq = Groq(api_key=groq_api_key)
        self._resume_text = resume_text
        self._linkedin_cookies = linkedin_cookies or []

    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #

    def run(
        self,
        sources: list[str] | None = None,
        max_jobs: int = 5,
        min_score: int = 50,
    ) -> list[dict]:
        """
        Run the scout against all configured sources.

        Extracts targeted search keywords from the resume (via Gemini) before
        scraping so that only relevant jobs are fetched.  After scoring, jobs
        below *min_score* are dropped.

        Args:
            sources: List of source names to search (defaults to all three).
            max_jobs: Maximum number of jobs to return.
            min_score: Minimum match score (0-100) to keep a job.

        Returns:
            A list of job dicts, each containing job_title, company, job_url,
            source, match_score, and match_reason.

        Raises:
            ScoutAgentException: On unrecoverable errors.
        """
        if sources is None:
            sources = ["LINKEDIN"]  # NAUKRI and INDEED disabled for now

        # Build targeted search queries from the resume
        resume_keywords: list[str] = []
        if self._resume_text:
            resume_keywords = self._extract_resume_keywords(self._resume_text)
            log.info("resume_keywords_extracted", keywords=resume_keywords)

        log.info(
            "scout_started",
            user_id=str(self._user.id),
            sources=sources,
            max_jobs=max_jobs,
            min_score=min_score,
            resume_keywords=resume_keywords,
        )

        all_jobs: list[dict] = []
        search_fns = {
            "LINKEDIN": self.search_linkedin,
            "NAUKRI": self.search_naukri,
            "INDEED": self.search_indeed,
        }

        for source in sources:
            fn = search_fns.get(source)
            if fn is None:
                log.warning("unknown_source", source=source)
                continue
            try:
                if resume_keywords and source == "LINKEDIN":
                    # Only Easy Apply jobs — non-Easy Apply redirects to external sites
                    for kw in resume_keywords:
                        kw_jobs = fn(keywords_override=kw, easy_apply=True)
                        log.info("source_scraped", source=source, keywords=kw,
                                 easy_apply=True, count=len(kw_jobs))
                        all_jobs.extend(kw_jobs)
                elif source == "LINKEDIN":
                    jobs = fn(easy_apply=True)
                    log.info("source_scraped", source=source, easy_apply=True, count=len(jobs))
                    all_jobs.extend(jobs)
                else:
                    jobs = fn()
                    log.info("source_scraped", source=source, count=len(jobs))
                    all_jobs.extend(jobs)
            except Exception as exc:
                log.error("source_scrape_failed", source=source, error=str(exc))

        # Deduplicate by URL
        seen_urls: set[str] = set()
        unique_jobs: list[dict] = []
        for job in all_jobs:
            url = job.get("job_url", "")
            if url not in seen_urls:
                seen_urls.add(url)
                unique_jobs.append(job)

        # Score each job against the user's resume
        # Groq free tier: 30 RPM → wait 3 s between calls (≈20 RPM, safe margin)
        # Extra headroom left for concurrent tailor_resume_task calls
        scored_jobs: list[dict] = []
        for i, job in enumerate(unique_jobs[:max_jobs]):
            if i > 0:
                time.sleep(3)
            try:
                score, reason = self.score_job(job, self._resume_text)
                job["match_score"] = score
                job["match_reason"] = reason
            except Exception as exc:
                log.warning("job_scoring_failed", job_url=job.get("job_url"), error=str(exc))
                job["match_score"] = None
                job["match_reason"] = None
            scored_jobs.append(job)

        # Keep only relevant jobs
        relevant_jobs = [
            j for j in scored_jobs
            if j.get("match_score") is None or j["match_score"] >= min_score
        ]

        log.info(
            "scout_completed",
            user_id=str(self._user.id),
            total_scraped=len(scored_jobs),
            total_relevant=len(relevant_jobs),
            min_score=min_score,
        )
        return relevant_jobs

    # ------------------------------------------------------------------ #
    # Resume keyword extraction
    # ------------------------------------------------------------------ #

    def _extract_resume_keywords(self, resume: str) -> list[str]:
        """
        Use Groq to extract 2-3 targeted LinkedIn search queries from resume.

        Returns a list of keyword strings such as
        ["Python Django REST API", "React TypeScript", "Machine Learning Engineer"].
        Falls back to an empty list on any error so the caller uses the default
        target_job_title instead.
        """
        prompt = (
            "Analyze this resume and return exactly 3 LinkedIn job search keyword strings "
            "that would find the most relevant jobs for this candidate.\n"
            "Rules:\n"
            "- Each string should be 2-4 words combining a skill/technology with a role\n"
            "- Focus on the candidate's strongest and most specific technical skills\n"
            "- Do NOT include experience levels like 'junior', 'senior', 'fresher'\n"
            "- Return ONLY a JSON array of 3 strings, no explanation\n\n"
            "Example output: [\"Python Django Backend Developer\", \"React TypeScript Engineer\", \"AWS Cloud DevOps\"]\n\n"
            f"Resume:\n{resume[:3000]}\n\n"
            "Respond ONLY with a JSON array of 3 strings."
        )
        try:
            response = self._groq.chat.completions.create(
                model=_GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=200,
                temperature=0.1,
            )
            content = response.choices[0].message.content.strip()
            content = re.sub(r"```(?:json)?\s*", "", content).strip().rstrip("`").strip()
            keywords = json.loads(content)
            if isinstance(keywords, list) and keywords:
                return [str(k) for k in keywords[:3]]
        except Exception as exc:
            log.warning("resume_keyword_extraction_failed", error=str(exc))
        return []

    # ------------------------------------------------------------------ #
    # Source scrapers
    # ------------------------------------------------------------------ #

    def search_linkedin(self, keywords_override: str | None = None, easy_apply: bool = False) -> list[dict]:
        """
        Search LinkedIn Jobs for postings matching the user's preferences.

        Uses Playwright to navigate the public LinkedIn job search page.
        Returns a list of raw job dicts with keys: job_title, company,
        job_url, source.
        """
        from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

        jobs: list[dict] = []
        location = self._user.target_location or ""

        # Use resume-derived keywords if provided, else fall back to target_job_title
        if keywords_override:
            raw_keywords = keywords_override
        else:
            job_title = self._user.target_job_title or "Software Engineer"
            _noise = {"fresher", "junior", "senior", "lead", "entry", "level", "entry-level"}
            raw_keywords = " ".join(w for w in job_title.split() if w.lower() not in _noise)

        keywords = raw_keywords.replace(" ", "%20")
        location_enc = location.replace(" ", "%20")
        easy_apply_param = "&f_LF=f_AL" if easy_apply else ""
        url = (
            f"https://www.linkedin.com/jobs/search/"
            f"?keywords={keywords}&location={location_enc}&f_TPR=r86400{easy_apply_param}"
        )

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                )
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                    timezone_id="Asia/Kolkata",
                )
                # Inject LinkedIn cookies if available
                if self._linkedin_cookies:
                    valid = []
                    for c in self._linkedin_cookies:
                        if not c.get("name") or not c.get("value"):
                            continue
                        cookie = {
                            "name": c["name"],
                            "value": c["value"],
                            "domain": c.get("domain", ".linkedin.com"),
                            "path": c.get("path", "/"),
                            "secure": c.get("secure", True),
                            "httpOnly": c.get("httpOnly", False),
                        }
                        exp = c.get("expires")
                        if exp and exp > 0:
                            cookie["expires"] = int(exp)
                        valid.append(cookie)
                    if valid:
                        context.add_cookies(valid)
                        log.info("linkedin_cookies_injected", count=len(valid))

                page = context.new_page()
                # Hide webdriver flag
                page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                page.goto(url, timeout=30000)
                page.wait_for_timeout(5000)
                log.info("linkedin_page_loaded", title=page.title(), current_url=page.url)

                # Scroll to load more results
                for _ in range(5):
                    page.keyboard.press("End")
                    page.wait_for_timeout(1000)

                # Try multiple selector patterns (LinkedIn changes frequently)
                cards = (
                    page.query_selector_all("div.base-card") or
                    page.query_selector_all("li.jobs-search-results__list-item") or
                    page.query_selector_all("div.job-search-card") or
                    page.query_selector_all("[data-entity-urn]")
                )

                log.info("linkedin_cards_found", count=len(cards), url=url)

                if len(cards) == 0:
                    page_html = page.content()
                    log.warning(
                        "linkedin_zero_cards",
                        url=url,
                        page_title=page.title(),
                        page_html_length=len(page_html),
                        hint="LinkedIn may have changed selectors, or the page requires login / returned a CAPTCHA.",
                    )

                for card in cards[:5]:
                    try:
                        # Title selectors
                        title_el = (
                            card.query_selector("h3.base-search-card__title") or
                            card.query_selector("h3.job-search-card__title") or
                            card.query_selector("a.job-card-list__title") or
                            card.query_selector("span.sr-only") or
                            card.query_selector("h3")
                        )
                        # Company selectors
                        company_el = (
                            card.query_selector("h4.base-search-card__subtitle") or
                            card.query_selector("h4.job-search-card__company-name") or
                            card.query_selector("a.job-card-container__company-name") or
                            card.query_selector("h4")
                        )
                        # Link selectors
                        link_el = (
                            card.query_selector("a.base-card__full-link") or
                            card.query_selector("a.job-card-list__title") or
                            card.query_selector("a.job-card-container__link") or
                            card.query_selector("a[href*='/jobs/view/']")
                        )

                        if not title_el or not link_el:
                            continue

                        job_url = link_el.get_attribute("href") or ""
                        job_url = job_url.split("?")[0]

                        jobs.append({
                            "job_title": title_el.inner_text().strip(),
                            "company": company_el.inner_text().strip() if company_el else "Unknown",
                            "job_url": job_url,
                            "source": "LINKEDIN",
                            "description": "",
                        })
                    except Exception:
                        continue

                browser.close()
        except PlaywrightTimeout as exc:
            log.warning("linkedin_timeout", error=str(exc))
        except Exception as exc:
            log.error("linkedin_scrape_error", error=str(exc))
            raise ScoutAgentException(f"LinkedIn scrape failed: {exc}") from exc

        return jobs

    def search_naukri(self) -> list[dict]:
        """
        Search Naukri.com for matching job postings.

        Uses Playwright to navigate the Naukri job search page.
        """
        from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

        jobs: list[dict] = []
        job_title = self._user.target_job_title or "Software Engineer"
        location = self._user.target_location or ""
        keywords_enc = job_title.replace(" ", "-").lower()
        location_enc = location.replace(" ", "-").lower()
        url = f"https://www.naukri.com/{keywords_enc}-jobs-in-{location_enc}" if location_enc else f"https://www.naukri.com/{keywords_enc}-jobs"

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    )
                )
                page = context.new_page()
                page.goto(url, timeout=30000)
                page.wait_for_timeout(2000)

                job_cards = page.query_selector_all("article.jobTuple")
                for card in job_cards[:5]:
                    try:
                        title_el = card.query_selector("a.title")
                        company_el = card.query_selector("a.subTitle")

                        if not title_el:
                            continue

                        job_url = title_el.get_attribute("href") or ""
                        jobs.append(
                            {
                                "job_title": title_el.inner_text().strip(),
                                "company": company_el.inner_text().strip() if company_el else "Unknown",
                                "job_url": job_url,
                                "source": "NAUKRI",
                                "description": "",
                            }
                        )
                    except Exception:
                        continue

                browser.close()
        except PlaywrightTimeout as exc:
            log.warning("naukri_timeout", error=str(exc))
        except Exception as exc:
            log.error("naukri_scrape_error", error=str(exc))

        return jobs

    def search_indeed(self) -> list[dict]:
        """
        Search Indeed for matching job postings.

        Uses Playwright to navigate Indeed's job search page.
        """
        from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

        jobs: list[dict] = []
        job_title = self._user.target_job_title or "Software Engineer"
        location = self._user.target_location or ""
        keywords_enc = job_title.replace(" ", "+")
        location_enc = location.replace(" ", "+")
        url = f"https://www.indeed.com/jobs?q={keywords_enc}&l={location_enc}&fromage=1"

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    )
                )
                page = context.new_page()
                page.goto(url, timeout=30000)
                page.wait_for_timeout(2000)

                job_cards = page.query_selector_all("div.job_seen_beacon")
                for card in job_cards[:5]:
                    try:
                        title_el = card.query_selector("h2.jobTitle a")
                        company_el = card.query_selector("span.companyName")

                        if not title_el:
                            continue

                        href = title_el.get_attribute("href") or ""
                        job_url = (
                            f"https://www.indeed.com{href}" if href.startswith("/") else href
                        )

                        jobs.append(
                            {
                                "job_title": title_el.inner_text().strip(),
                                "company": company_el.inner_text().strip() if company_el else "Unknown",
                                "job_url": job_url,
                                "source": "INDEED",
                                "description": "",
                            }
                        )
                    except Exception:
                        continue

                browser.close()
        except PlaywrightTimeout as exc:
            log.warning("indeed_timeout", error=str(exc))
        except Exception as exc:
            log.error("indeed_scrape_error", error=str(exc))

        return jobs

    # ------------------------------------------------------------------ #
    # Job scoring
    # ------------------------------------------------------------------ #

    def score_job(self, job: dict, resume: str) -> tuple[int, str]:
        """
        Score a job against the user's resume using Groq LLM.

        Args:
            job: A job dict with at least ``job_title``, ``company``, and
                 optionally ``description``.
            resume: The user's resume text.

        Returns:
            A tuple of ``(score, reason)`` where score is 0-100.
        """
        if not resume:
            return 50, "No resume available for scoring; default score assigned."

        prompt = _SCORING_PROMPT.format(
            resume=resume[:3000],  # Trim to fit context window
            job_title=job.get("job_title", ""),
            company=job.get("company", ""),
            job_description=job.get("description", "No description available.")[:2000],
        )

        try:
            response = self._groq.chat.completions.create(
                model=_GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=200,
                temperature=0.1,
            )
            content = response.choices[0].message.content.strip()

            # Parse JSON response
            data = _extract_json(content)
            score = int(data.get("score", 50))
            reason = str(data.get("reason", "No reason provided."))
            # Clamp score
            score = max(0, min(100, score))
            return score, reason

        except Exception as exc:
            log.warning("groq_scoring_failed", error=str(exc))
            return 50, "Scoring unavailable."


def _extract_json(text: str) -> dict:
    """Extract a JSON object from LLM output, handling markdown fences."""
    # Strip markdown code blocks if present
    text = re.sub(r"```(?:json)?\s*", "", text).strip()
    text = text.rstrip("`").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Try to find JSON object within the text
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            return json.loads(match.group())
        raise
