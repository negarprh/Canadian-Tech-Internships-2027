"""Find definitely closed internship postings without reformatting listing files.

The checker is deliberately conservative: an inaccessible or inconclusive page is
reported as UNKNOWN and is left untouched. Only the Apply cell is edited,
after two checks return the same job-specific closure signal.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from shutil import copymode
from tempfile import NamedTemporaryFile
import time
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from company_jobs import check_company_job
from job_check_common import (
    CLOSED_PHRASES, JOB_UUID, CheckResult, JobPage, PublicMarkup, check_missing_page,
    fetch_job_page, greenhouse_board_exists,
)
from format_table import APPLY_LINK, split_markdown_row


REPORT = Path("link-check-report.md")


@dataclass(frozen=True)
class ListingFile:
    """A README and the exact marker pair that bounds its listings table."""

    path: Path
    begin_marker: str
    end_marker: str


LISTING_FILES = (
    ListingFile(
        Path("README.md"),
        "<!-- BEGIN:INTERNSHIPS_TABLE -->",
        "<!-- END:INTERNSHIPS_TABLE -->",
    ),
    ListingFile(
        Path("README-2026.md"),
        "<!-- BEGIN:INTERNSHIPS_2026_TABLE -->",
        "<!-- END:INTERNSHIPS_2026_TABLE -->",
    ),
)

# The shared APPLY_LINK expression matches only the Apply control itself, so
# replacing it cannot reformat other table cells or listing-file content.

LOCALE_SEGMENT = re.compile(r"^[a-z]{2}-[a-z]{2}$", re.IGNORECASE)
# These boards return HTTP 200 with an explicit missing-job query parameter.
# The first capture is the board path, the second is the requested job ID.
MISSING_JOB_REDIRECTS = {
    "apply.workable.com": (r"(/[\w-]+)/j/([A-Za-z0-9]+)(?:/apply)?", "not_found", "true"),
    "ats.rippling.com": (rf"(/[\w-]+/jobs)/({JOB_UUID})(?:/apply)?", "rr_message", "job_not_found"),
    "app.careerpuck.com": (r"(/job-board/[\w-]+)/job/([0-9]+)", "notFound", None),
}

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-CA,en;q=0.9",
}


class VisibleText(HTMLParser):
    """Collect readable text while ignoring scripts and styles."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            self._ignored_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "template"} and self._ignored_depth:
            self._ignored_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.7,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(UA)
    return session


def make_workday_session() -> requests.Session:
    """Create a session for Workday's JSON API without browser headers.

    Workday's API may reject the browser Accept-Language profile even while its
    public SPA shell returns 200, so this session intentionally retains
    requests' default User-Agent and sends only the desired response type.
    """
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.7,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({"Accept": "application/json"})
    return session


def make_public_api_session() -> requests.Session:
    """Create a session for public ATS JSON endpoints."""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.7,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({"Accept": "application/json"})
    return session


def ats_name(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if re.fullmatch(r"recruiting[0-9]*\.ultipro\.(?:ca|com)", host):
        return "ultipro"
    if host.endswith(".bamboohr.com"):
        return "bamboohr"
    if host.endswith(".careers.hibob.com"):
        return "hibob"
    for domain, provider in (
        ("myworkdayjobs.com", "workday"), ("myworkdaysite.com", "workday"),
        ("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
        ("oraclecloud.com", "oracle"), ("eightfold.ai", "eightfold"), ("icims.com", "icims"),
        ("recruitee.com", "recruitee"), ("applytojob.com", "jazzhr"),
        ("smartrecruiters.com", "smartrecruiters"), ("successfactors.com", "successfactors"),
        ("successfactors.eu", "successfactors"), ("sapfioritalent.com", "successfactors"),
    ):
        if host == domain or host.endswith("." + domain):
            return provider
    return "generic"


def workday_api_url(url: str) -> str | None:
    """Convert supported public Workday URLs to their authoritative JSON URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]

    if host.endswith("myworkdaysite.com"):
        # /recruiting/{tenant}/{site}/job/{location}/{slug_and_id}
        if len(parts) < 5 or parts[0].casefold() != "recruiting" or parts[3].casefold() != "job":
            return None
        tenant, site, job_parts = parts[1], parts[2], parts[4:]
    else:
        # {tenant}.wdN.myworkdayjobs.com/[locale]/{site}/job/{location}/{slug_and_id}
        tenant = host.split(".")[0]
        if parts and LOCALE_SEGMENT.fullmatch(parts[0]):
            parts = parts[1:]
        if len(parts) < 3 or parts[1].casefold() != "job":
            return None
        site, job_parts = parts[0], parts[2:]

    api_path = f"/wday/cxs/{tenant}/{site}/job/" + "/".join(job_parts)
    return urlunparse((parsed.scheme, parsed.netloc, api_path, "", "", ""))


def check_workday_api(session: requests.Session, url: str) -> CheckResult | None:
    """Classify a Workday link using the data source used by its own frontend."""
    endpoint = workday_api_url(url)
    if endpoint is None:
        return None

    try:
        response = session.get(endpoint, allow_redirects=False, timeout=(10, 30))
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"Workday API failed: {type(error).__name__}")

    try:
        payload = response.json()
    except requests.JSONDecodeError:
        payload = None

    if response.status_code == 200:
        job = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
        if isinstance(job, dict) and job.get("id") and job.get("title"):
            return CheckResult("OPEN", "Workday API returned jobPostingInfo")
        return CheckResult("UNKNOWN", "Workday API returned 200 without a job posting")

    return CheckResult("UNKNOWN", f"Workday API HTTP {response.status_code} (inconclusive)")


def check_recruitee_redirect(session: requests.Session, url: str, response: requests.Response) -> CheckResult:
    """A removed offer can redirect to a completely different published job."""
    source, target = urlparse(url), urlparse(response.url)
    route = r"/o/([\w-]+)/?"
    original = re.fullmatch(route, source.path)
    replacement = re.fullmatch(route, target.path)
    unknown = CheckResult("UNKNOWN", "Unconfirmed Recruitee offer redirect")
    if (response.status_code != 200 or source.netloc != target.netloc or not original
            or not replacement or original[1] == replacement[1]):
        return unknown
    endpoint = f"https://{source.netloc}/api/offers/{original[1]}"
    try:
        reply = session.get(endpoint, allow_redirects=False, timeout=(10, 30))
        if reply.status_code == 404 and reply.json() == {"error": "Not Found"}:
            return CheckResult("CLOSED", "Recruitee redirected to another job and reports the original offer missing")
    except requests.RequestException:
        return unknown
    return unknown


def greenhouse_api_url(url: str) -> str | None:
    """Convert a public Greenhouse job URL to its public Job Board API URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host not in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        return None
    if len(parts) != 3 or parts[1].casefold() != "jobs" or not parts[2].isdigit():
        return None

    return urlunparse(
        ("https", "boards-api.greenhouse.io", f"/v1/boards/{parts[0]}/jobs/{parts[2]}", "", "", "")
    )


def smartrecruiters_api_url(url: str) -> str | None:
    """Convert a public SmartRecruiters job URL to its public Posting API URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host != "jobs.smartrecruiters.com" or len(parts) != 2:
        return None

    company, slug = parts
    match = re.fullmatch(r"([0-9]+)(?:-[^/]+)?", slug)
    if not match:
        return None
    posting = match[1]
    return urlunparse(
        ("https", "api.smartrecruiters.com", f"/v1/companies/{company}/postings/{posting}", "", "", "")
    )


def check_public_ats_api(session: requests.Session, url: str, provider: str) -> CheckResult | None:
    """Classify public Greenhouse and SmartRecruiters postings via their APIs.

    Confirm missing Greenhouse jobs against the board. SmartRecruiters can
    retain expired jobs or reject a derived URL, so also check its public page.
    """
    endpoint = {
        "greenhouse": greenhouse_api_url,
        "smartrecruiters": smartrecruiters_api_url,
    }.get(provider, lambda _: None)(url)
    if endpoint is None:
        return None

    try:
        response = session.get(endpoint, allow_redirects=False, timeout=(10, 30))
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"{provider} API failed: {type(error).__name__}")

    if provider == "greenhouse" and response.status_code == 404:
        try:
            missing = response.json()
        except requests.JSONDecodeError:
            missing = None
        if (isinstance(missing, dict) and not missing.get("id") and missing.get("error") == "Job not found"
                and missing.get("status") == 404 and greenhouse_board_exists(session, endpoint)):
            return CheckResult("CLOSED", "Greenhouse reports a missing job on a live board")
    if response.status_code != 200:
        return CheckResult("UNKNOWN", f"{provider} API HTTP {response.status_code} (inconclusive)")

    try:
        payload = response.json()
    except requests.JSONDecodeError:
        return CheckResult("UNKNOWN", f"{provider} API returned invalid JSON")

    if not isinstance(payload, dict):
        return CheckResult("UNKNOWN", f"{provider} API returned 200 without a job posting")

    # Greenhouse calls this field "title"; SmartRecruiters calls it "name".
    title = payload.get("title") or payload.get("name")
    if title and (payload.get("id") or payload.get("uuid")):
        return CheckResult("OPEN", f"{provider} API returned a published job")
    return CheckResult("UNKNOWN", f"{provider} API returned 200 without a job posting")


def check_careers_api(session: requests.Session, url: str, provider: str) -> CheckResult:
    """BambooHR and HiBob serve an HTML shell. Read the public posting behind it."""
    parsed = urlparse(url)
    path = parsed.path.rstrip("/").removesuffix("/apply")
    posting = f"https://{parsed.hostname}{path}"
    if provider == "bamboohr":
        if not re.fullmatch(r"/careers/[0-9]+", path):
            return CheckResult("UNKNOWN", "Unsupported BambooHR job route")
        endpoint = f"{posting}/detail"
    else:
        route = re.fullmatch(rf"/jobs/({JOB_UUID})", path)
        if route is None:
            return CheckResult("UNKNOWN", "Unsupported HiBob job route")
        endpoint = f"https://{parsed.hostname}/api/job-ad/{route[1]}/application-form"

    try:
        # HiBob expects the public job page as Referer. A redirect to a board
        # or login cannot confirm the state of this particular application.
        response = session.get(endpoint, headers={"Referer": posting},
                               allow_redirects=False, timeout=(10, 30))
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"{provider} API failed: {type(error).__name__}")
    if response.status_code not in {200, 404, 410}:
        return CheckResult("UNKNOWN", f"{provider} API HTTP {response.status_code}")
    try:
        payload = response.json()
    except requests.JSONDecodeError:
        payload = None
    unknown = CheckResult("UNKNOWN", f"{provider} API HTTP {response.status_code} without posting state")
    if not isinstance(payload, dict):
        return unknown
    if response.status_code in {404, 410}:
        if ((provider == "bamboohr" and payload.get("type") == "not_found" and not payload.get("result"))
                or (provider == "hibob" and payload.get("message") == "Could not find resource" and not payload.get("data"))):
            return CheckResult("CLOSED", f"{provider} API reports the requested posting is missing")
        return unknown

    if provider == "bamboohr":
        result = payload.get("result")
        job = result.get("jobOpening") if isinstance(result, dict) else None
        if isinstance(job, dict) and job.get("jobOpeningShareUrl") == posting:
            if job.get("jobOpeningStatus") == "Open" and job.get("jobOpeningName"):
                return CheckResult("OPEN", "BambooHR returned the requested open job")
            if job.get("jobOpeningStatus") in ("Filled", "Canceled"):
                return CheckResult("CLOSED", f"BambooHR job status: {job['jobOpeningStatus']}")
    else:
        data = payload.get("data")
        job = data.get("jobAd") if isinstance(data, dict) else None
        if isinstance(job, dict) and job.get("title"):
            form = job.get("applicationForm")
            if isinstance(form, dict) and form.get("id"):
                return CheckResult("OPEN", "HiBob returned the job ad and application form")
    return unknown


def check_oracle_api(session: requests.Session, url: str) -> CheckResult:
    """Oracle's UI treats an empty site-scoped detail result as job-expired."""
    parsed = urlparse(url)
    route = re.fullmatch(
        r"/hcmUI/CandidateExperience/[^/]+/sites/([\w-]+)/job/(\d+)(?:/apply)?/?",
        parsed.path,
    )
    if route is None:
        return CheckResult("UNKNOWN", "Unsupported Oracle job route")
    site, job_id = route.groups()
    query = urlencode({"onlyData": "true", "finder": f'ById;Id="{job_id}",siteNumber={site}'})
    endpoint = urlunparse(
        (parsed.scheme, parsed.netloc,
         "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails", "", query, "")
    )
    try:
        response = session.get(endpoint, allow_redirects=False, timeout=(10, 30))
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"Oracle API failed: {type(error).__name__}")
    if response.status_code != 200:
        return CheckResult("UNKNOWN", f"Oracle API HTTP {response.status_code} (inconclusive)")
    try:
        payload = response.json()
    except requests.JSONDecodeError:
        return CheckResult("UNKNOWN", "Oracle API returned invalid JSON")
    if isinstance(payload, dict):
        items = payload.get("items")
        if items == [] and payload.get("count") == 0 and payload.get("hasMore") is False:
            return CheckResult("CLOSED", "Oracle API returned no posting for this job and site")
        if isinstance(items, list) and any(
            isinstance(job, dict) and str(job.get("Id")) == job_id and job.get("Title")
            for job in items
        ):
            return CheckResult("OPEN", "Oracle API returned the requested job")
    return CheckResult("UNKNOWN", "Oracle API returned an unrecognized job response")


def check_ashby_page(url: str, html: str) -> CheckResult:
    """Check the posting directly: unlisted jobs can still accept applications."""
    parsed = urlparse(url)
    route = re.fullmatch(
        rf"/[^/]+/({JOB_UUID})(?:/application)?/?",
        parsed.path,
    )
    if parsed.hostname != "jobs.ashbyhq.com" or route is None:
        return CheckResult("UNKNOWN", "Unsupported Ashby job route")
    page = JobPage()
    page.feed(html)
    page.close()
    if len(page.ashby_states) == 1:
        payload = page.ashby_states[0]
        if isinstance(payload, dict) and payload.get("maintenanceMode") is False:
            if "posting" in payload and payload["posting"] is None:
                return CheckResult("CLOSED", "Ashby page explicitly returned posting: null")
            posting = payload.get("posting")
            if (
                isinstance(posting, dict)
                and str(posting.get("id", "")).casefold() == route[1].casefold()
                and posting.get("title")
            ):
                return CheckResult("OPEN", "Ashby page returned the requested posting")
    return CheckResult("UNKNOWN", "Ashby page has no conclusive posting data")


class UltiProPage(PublicMarkup):
    """Read the unavailable heading or the posting model on a UKG detail page."""

    def __init__(self) -> None:
        super().__init__()
        self.unavailable = False
        self.job = None
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        # UKG reveals its entire PageContent container after initialization.
        # Its actual unavailable heading and active posting model both live here.
        fields = dict(attrs)
        if (tag == "div" and fields.get("id") == "PageContent"
                and re.fullmatch(r"\s*visibility\s*:\s*hidden\s*;?\s*", fields.get("style") or "", re.I)):
            attrs = [(k, v) for k, v in attrs if k != "style"]
        super().handle_starttag(tag, attrs)

    def start(self, tag, attributes):
        if tag == "script":
            self.in_script = attributes.get("type") in (None, "text/javascript", "application/javascript")
        elif tag == "h3" and attributes.get("data-automation") == "opportunity-internal-only-message":
            self.unavailable |= attributes.get("data-i18n") in {
                "Opportunity.OpportunityError.OpportunityUnavailableMessage",
                "Opportunity.OpportunityError.NotFoundErrorMessage",
            }

    def end(self, tag):
        if tag == "script":
            self.in_script = False

    def data(self, data):
        if self.in_script:
            match = re.search(r"\bnew US\.Opportunity\.CandidateOpportunityDetail\(\s*", data)
            if match:
                try:
                    self.job, _ = json.JSONDecoder().raw_decode(data[match.end():])
                except ValueError:
                    pass


def ultipro_posting_key(url: str) -> tuple[str | None, str, str] | None:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/").casefold()
    ids = parse_qs(parsed.query, keep_blank_values=True).get("opportunityId", [])
    if (re.fullmatch(rf"/[\w-]+/jobboard/{JOB_UUID}/opportunitydetail", path)
            and len(ids) == 1 and re.fullmatch(JOB_UUID, ids[0])):
        return parsed.hostname, path, ids[0].lower()
    return None


def check_ultipro_page(url: str, response: requests.Response) -> CheckResult:
    key = ultipro_posting_key(url)
    if key is None or key != ultipro_posting_key(response.url):
        return CheckResult("UNKNOWN", "UltiPro did not return the requested opportunity route")
    if response.status_code in {404, 410}:
        return check_missing_page(response)
    if response.status_code != 200:
        return CheckResult("UNKNOWN", f"UltiPro HTTP {response.status_code}")

    page = UltiProPage()
    page.feed(response.text)
    page.close()
    if page.unavailable and page.job is None:
        return CheckResult("CLOSED", "UltiPro reports this public opportunity is unavailable")
    if not page.unavailable and isinstance(page.job, dict) and str(page.job.get("Id")).lower() == key[2]:
        if page.job.get("OpportunityIsClosed") is True:
            return CheckResult("CLOSED", "UltiPro marks the requested opportunity closed")
        if page.job.get("OpportunityIsClosed") is False and page.job.get("Title"):
            return CheckResult("OPEN", "UltiPro returned the requested open opportunity")
    return CheckResult("UNKNOWN", "UltiPro page has no conclusive posting state")


class SmartRecruitersExpiredButton(PublicMarkup):
    """Read the expired application control, not text in a job description."""

    def __init__(self) -> None:
        super().__init__()
        self.disabled = None
        self.parts: list[str] = []
        self.expired = False
        self.can_apply = False

    def start(self, tag, fields) -> None:
        if tag == "button":
            self.disabled = "disabled" in fields
            self.parts = []

    def data(self, data: str) -> None:
        if self.disabled is not None:
            self.parts.append(data)

    def end(self, tag: str) -> None:
        if tag == "button" and self.disabled is not None:
            label = re.sub(r"\s+", " ", "".join(self.parts)).strip().casefold()
            if self.disabled:
                self.expired |= label in {"sorry, this job has expired", "désolé, ce poste a expiré"}
            else:
                self.can_apply |= label in {"i'm interested", "i’m interested", "apply", "postuler"}
            self.disabled = None


def check_phenom_page(url: str, html: str) -> CheckResult | None:
    """Phenom pages include hidden expired-job text even for open postings."""
    match = re.search(r"\bphApp\.ddo\s*=\s*", html)
    if match is None:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(html[match.end():])
    except ValueError:
        payload = None
    detail = payload.get("jobDetail") if isinstance(payload, dict) else None
    if isinstance(detail, dict) and detail.get("status") == 200:
        data = detail.get("data")
        job = data.get("job") if isinstance(data, dict) else None
        route = re.search(r"/job/([^/]+)(?:/|$)", urlparse(url).path)
        if (
            isinstance(job, dict) and route
            and job.get("jobId") == route[1] and job.get("title")
            and str(job.get("postingStatus", "")).casefold() == "open"
        ):
            return CheckResult("OPEN", "Phenom returned the requested job with postingStatus OPEN")
    return CheckResult("UNKNOWN", "Phenom page has no conclusive posting state")


def check_missing_job_redirect(url: str, response: requests.Response) -> CheckResult | None:
    source = urlparse(url)
    rule = MISSING_JOB_REDIRECTS.get(source.hostname)
    if rule is None:
        return None

    pattern, parameter, value = rule
    target = urlparse(response.url)
    source_path = source.path.rstrip("/")
    target_path = target.path.rstrip("/")
    if source.hostname == "ats.rippling.com":
        # Rippling adds a locale to both active jobs and missing-job redirects.
        locale = r"^/[a-z]{2}-[A-Z]{2}(?=/[^/]+/jobs(?:/|$))"
        source_path = re.sub(locale, "", source_path)
        target_path = re.sub(locale, "", target_path)
    route = re.fullmatch(pattern, source_path)
    if not route or source.hostname != target.hostname:
        return CheckResult("UNKNOWN", "Unsupported job route or redirect to a different site")
    if target_path == source_path:
        return None
    if (response.status_code == 200 and target_path == route[1]
            and parameter not in parse_qs(source.query, keep_blank_values=True)
            and parse_qs(target.query).get(parameter) == [value or route[2]]):
        return CheckResult("CLOSED", f"Job board reported a missing posting: {response.url}")
    return CheckResult("UNKNOWN", f"Inconclusive job redirect: {response.url}")


def is_job_detail(url: str, provider: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if provider == "ashby":
        return bool(re.fullmatch(rf"/[^/]+/{JOB_UUID}(?:/application)?", path))
    if provider == "lever":
        return bool(re.fullmatch(rf"/[^/]+/{JOB_UUID}(?:/apply)?", path))
    if provider == "smartrecruiters":
        return smartrecruiters_api_url(url) is not None
    if provider == "workday":
        return workday_api_url(url) is not None
    if parsed.hostname in MISSING_JOB_REDIRECTS:
        # check_missing_job_redirect has already validated this route.
        return True
    if (parsed.hostname or "").endswith(".applytojob.com"):
        return bool(re.fullmatch(r"/apply/[A-Za-z0-9]+/[^/]+", path))
    if (parsed.hostname or "").endswith((".recruitee.com", ".breezy.hr")):
        return bool(re.fullmatch(r"/[op]/[^/]+", path))
    if (parsed.hostname or "").endswith(".taleo.net"):
        return path.endswith("/jobdetail.ftl") and bool(re.fullmatch(r"[0-9]+", parse_qs(parsed.query).get("job", [""])[0]))
    return bool(re.search(r"/jobs?/[^/]*[0-9][^/]*(?:/|$)", path, re.I))


def check_url(
    session: requests.Session,
    url: str,
    workday_session: requests.Session | None = None,
    public_api_session: requests.Session | None = None,
) -> CheckResult:
    """Return CLOSED only when there is a high-confidence closure signal."""
    api = public_api_session or make_public_api_session()
    company_result = check_company_job(session, api, url)
    if company_result is not None:
        return company_result
    provider = ats_name(url)
    host = urlparse(url).hostname
    if provider in {"bamboohr", "hibob"}:
        return check_careers_api(api, url, provider)
    if provider == "oracle":
        return check_oracle_api(api, url)
    workday_result = None
    if provider == "workday":
        workday_result = check_workday_api(workday_session or make_workday_session(), url)
        if workday_result is not None and workday_result.status != "UNKNOWN":
            return workday_result

    public_api_result = check_public_ats_api(
        api, url, provider
    )
    if public_api_result is not None and (
        public_api_result.status == "CLOSED"
        or (public_api_result.status == "OPEN" and provider != "smartrecruiters")
    ):
        return public_api_result

    response = fetch_job_page(session, url)
    if isinstance(response, CheckResult):
        return workday_result or response

    # iCIMS occasionally serves a CloudFront human-verification page (405) to
    # browser-like headers, even though its public job endpoint remains
    # available. Retrying only that provider with requests' default headers
    # distinguishes a real 410 closed posting from that verification page.
    if provider == "icims" and response.status_code == 405:
        try:
            response = requests.get(url, allow_redirects=True, timeout=(10, 30))
        except requests.RequestException as error:
            return CheckResult("UNKNOWN", f"iCIMS fallback failed: {type(error).__name__}")

    if provider == "ultipro":
        return check_ultipro_page(url, response)

    redirect_result = check_missing_job_redirect(url, response)
    if redirect_result is not None:
        return redirect_result

    source, target = urlparse(url), urlparse(response.url)
    source_path, target_path = source.path.rstrip("/"), target.path.rstrip("/")
    if provider == "recruitee" and source_path != target_path:
        return check_recruitee_redirect(api, url, response)
    if provider == "icims":
        # requests uppercases percent escapes, e.g. %2c in a job slug becomes %2C.
        def normalize_escapes(path):
            return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m[0].upper(), path)

        source_path, target_path = normalize_escapes(source_path), normalize_escapes(target_path)
    if provider == "ashby":
        source_path = source_path.removesuffix("/application")
        target_path = target_path.removesuffix("/application")
    if host == "ats.rippling.com":
        locale = r"^/[a-z]{2}-[A-Z]{2}(?=/[^/]+/jobs/)"
        source_path, target_path = re.sub(locale, "", source_path), re.sub(locale, "", target_path)
    if (source.netloc.casefold() != target.netloc.casefold() or source_path != target_path
            or not is_job_detail(url, provider)):
        return CheckResult("UNKNOWN", "Could not confirm the requested job detail route")
    if source.query != target.query and provider != "ashby":
        return CheckResult("UNKNOWN", "Redirect changed the job page query")
    if response.status_code in {404, 410}:
        return check_missing_page(response)
    if response.status_code in {401, 403, 408, 429} or response.status_code >= 500:
        return CheckResult("UNKNOWN", f"HTTP {response.status_code} (not treated as closed)")
    if response.status_code >= 400:
        return CheckResult("UNKNOWN", f"HTTP {response.status_code} (inconclusive)")

    if provider == "ashby":
        # Board/login pages can also have null posting data; validate the final route.
        return check_ashby_page(response.url, response.text)

    if provider == "smartrecruiters":
        parser = SmartRecruitersExpiredButton()
        parser.feed(response.text)
        parser.close()
        if parser.expired:
            if parser.can_apply:
                return CheckResult("UNKNOWN", "SmartRecruiters returned conflicting application controls")
            return CheckResult("CLOSED", "SmartRecruiters application button says this job has expired")
        # Generic closure phrases may occur in descriptions or hidden UI text.
        # Only the provider's explicit application control overrides its data.
        if public_api_result is not None:
            return public_api_result
        return CheckResult("UNKNOWN", "SmartRecruiters page has no conclusive posting state")

    phenom_result = check_phenom_page(url, response.text)
    if phenom_result is not None:
        return phenom_result

    # A closed phrase can appear in a description, FAQ, or example. Only use
    # it as a generic signal when it is the entire visible page message.
    page = JobPage()
    page.feed(response.text)
    page.close()
    message = " ".join(" ".join(page.parts).casefold().split()).rstrip(".!")
    if (provider == "jazzhr" and response.status_code == 200 and not page.postings
            and page.headings == ["this account is no longer active. learn more about jazzhr"]
            and message == "jazzhr - inactive career page " + page.headings[0]):
        return CheckResult("CLOSED", "JazzHR reports an inactive career page")
    if (not page.links and not page.postings
            and message in CLOSED_PHRASES["generic"] + CLOSED_PHRASES.get(provider, ())):
        return CheckResult("CLOSED", f"Job page displays only the closure message {message!r}")
    if workday_result is not None:
        # Workday embeds the posting state even when its JSON API is rate limited.
        if response.status_code == 200 and page.og_url == response.url.partition("?")[0]:
            if page.workday_availability == ["false"] and not page.postings and not page.job_title:
                return CheckResult("CLOSED", "Workday marks the requested posting unavailable")
            if page.workday_availability == ["true"] and page.postings:
                return CheckResult("OPEN", "Workday marks the requested posting available")
        # A Workday 200 HTML response is only its SPA shell, not proof that the
        # requisition exists. Preserve the API's inconclusive result instead.
        return workday_result
    if public_api_result is not None:
        return public_api_result
    references = list(page.postings)
    if host in MISSING_JOB_REDIRECTS and page.job_title:
        references.append(page.canonical_url)
    for reference in references:
        if isinstance(reference, str):
            link = urlparse(reference)
            if link.hostname == target.hostname and link.path.rstrip("/") in {source_path, target.path.rstrip("/")}:
                return CheckResult("OPEN", "Page identifies the requested job")
    return CheckResult("UNKNOWN", "No conclusive posting state")


def table_bounds(document: str, listing_file: ListingFile) -> tuple[int, int]:
    """Return the table-content bounds, failing safely on bad/missing markers."""
    begin_count = document.count(listing_file.begin_marker)
    end_count = document.count(listing_file.end_marker)
    if begin_count != 1 or end_count != 1:
        raise RuntimeError(
            f"{listing_file.path}: expected one begin and one end marker, "
            f"found {begin_count} begin and {end_count} end"
        )

    start = document.find(listing_file.begin_marker)
    content_start = start + len(listing_file.begin_marker)
    finish = document.find(listing_file.end_marker, content_start)
    if finish < content_start:
        raise RuntimeError(f"{listing_file.path}: end marker precedes begin marker")
    return content_start, finish


def apply_badges(document: str, listing_file: ListingFile):
    """Yield exact badge spans only inside the Apply cells of the listings table."""
    start, end = table_bounds(document, listing_file)
    header = ["Company", "Role", "Location", "Apply", "Date Posted"]
    lines = document[start:end].splitlines(keepends=True)
    offset = start
    in_table = False
    in_comment = False
    fence = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        cells = split_markdown_row(line)
        if not in_table:
            if fence:
                if len(stripped) >= len(fence) and not stripped.strip(fence[0]):
                    fence = ""
            elif in_comment or stripped.startswith("<!--"):
                in_comment = "-->" not in stripped
            elif match := re.match(r"^\s*(`{3,}|~{3,})", line):
                fence = match[1]
            elif cells and [c.strip() for c in cells] == header:
                divider = split_markdown_row(lines[index + 1]) if index + 1 < len(lines) else None
                if not divider or len(divider) != 5 or not all(re.fullmatch(r":?-{3,}:?", c.strip()) for c in divider):
                    raise RuntimeError(f"{listing_file.path}: invalid listing table divider")
                in_table = True
        elif cells is None:
            break
        elif len(cells) == 5 and all(c.strip() for c in cells):
            cell = cells[3]
            badge = APPLY_LINK.fullmatch(cell.strip())
            if badge:
                indent = len(line) - len(line.lstrip())
                pos = offset + indent + 1 + sum(len(c) + 1 for c in cells[:3]) + len(cell) - len(cell.lstrip())
                if not document.startswith(badge[0], pos):
                    raise RuntimeError(f"{listing_file.path}: Apply cell offset mismatch")
                yield pos, pos + len(badge[0]), badge[1]
        offset += len(line)
    if not in_table:
        raise RuntimeError(f"{listing_file.path}: missing listings table header")


def check_batch(urls):
    with make_session() as browser, make_workday_session() as workday, make_public_api_session() as api:
        results = {}
        for url in urls:
            time.sleep(0.5)
            try:
                results[url] = check_url(browser, url, workday, api)
            except (ValueError, AssertionError) as error:
                results[url] = CheckResult("UNKNOWN", f"Could not parse posting: {type(error).__name__}")
        return results


def main() -> None:
    snapshots = {}
    badges = {}
    for listing in LISTING_FILES:
        # Decode bytes directly so even mixed line endings survive a badge edit.
        snapshots[listing] = listing.path.read_bytes().decode("utf-8")
        badges[listing] = list(apply_badges(snapshots[listing], listing))
    urls = dict.fromkeys(url for matches in badges.values() for _, _, url in matches)
    results = check_batch(urls)
    candidates = [url for url in urls if results[url].status == "CLOSED"]
    for url, confirmation in check_batch(candidates).items():
        if confirmation != results[url]:
            results[url] = CheckResult("UNKNOWN", "Closure was not confirmed on the second check")

    report_lines = ["# Link Check Report", ""]
    total_changed = 0
    updates = {}
    for listing, matches in badges.items():
        report_lines.extend((f"## {listing.path}", ""))
        document = snapshots[listing]
        parts = []
        last = 0
        for start, end, url in matches:
            result = results[url]
            report_lines.append(f"- {url} → {result.status} ({result.reason})")
            if result.status == "CLOSED":
                parts.extend((document[last:start], "Closed🔒"))
                last = end
                total_changed += 1
        if parts:
            updates[listing] = "".join(parts) + document[last:]

    for listing in updates:
        if listing.path.read_bytes() != snapshots[listing].encode("utf-8"):
            raise RuntimeError(f"{listing.path} changed during the check; rerun on the current listings")
    for listing, updated in updates.items():
        tmp = NamedTemporaryFile(dir=listing.path.parent, delete=False)
        staged = Path(tmp.name)
        try:
            with tmp:
                tmp.write(updated.encode("utf-8"))
            copymode(listing.path, staged)
            if listing.path.read_bytes() != snapshots[listing].encode("utf-8"):
                raise RuntimeError(f"{listing.path} changed before writing; rerun on the current listings")
            staged.replace(listing.path)
        finally:
            staged.unlink(missing_ok=True)

    REPORT.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    if total_changed:
        print(f"Marked {total_changed} closed posting(s). See link-check-report.md.")
    else:
        print("No high-confidence closed postings found. See link-check-report.md.")


if __name__ == "__main__":
    main()
