"""Employer-hosted careers pages and their verified job data sources."""
import re
from urllib.parse import parse_qs, urlparse

import requests

from job_check_common import (
    CLOSED_PHRASES, JOB_UUID, CheckResult, JobPage, check_missing_page,
    fetch_job_page, greenhouse_board_exists,
)


# Eightfold aliases can redirect to a branded host. Only query verified tenants.
EIGHTFOLD_SITES = {
    "apply.careers.microsoft.com": ("apply.careers.microsoft.com", "microsoft.com"),
    "qualcomm.eightfold.ai": ("careers.qualcomm.com", "qualcomm.com"),
    "careers.qualcomm.com": ("careers.qualcomm.com", "qualcomm.com"),
}

# Board tokens and routes verified against the employers' public Greenhouse listings.
# A gh_jid parameter by itself does not identify the board or even the provider.
COMPANY_GREENHOUSE_BOARDS = {
    "alayacare.com": ("alayacare", "/open-positions"),
    "block.xyz": ("block", "/careers/jobs/{id}"),
    "careers.roblox.com": ("roblox", "/jobs/{id}"),
    "stripe.com": ("stripe", "/jobs/search"),
    "www.d2l.com": ("d2l", "/careers/jobs"),
    "www.globalrelay.com": ("globalrelay", "/careers/jobs"),
    "www.pinterestcareers.com": ("pinterest", r"/jobs(?:/{id}/[^/]+)?"),
    "www.tower-research.com": ("towerresearchcapital", "/open-positions"),
}
COMPANY_PAGE_ROUTES = {
    "amazon.jobs": r"/[a-z-]+/jobs/([0-9]+)(?:/[^/]+)?",
    "careers.acuityinc.com": r"/job/[^/]+/([0-9]+)",
    "careers.kpmg.ca": r"/jobs/([0-9]+)",
    "careers.trccompanies.com": r"/jobs/([0-9]+)",
    "higher.gs.com": r"/roles/([0-9]+)",
    "jobs.ea.com": r"/[a-zA-Z_]+/careers/JobDetail/[^/]+/([0-9]+)",
    "jobs.l3harris.com": r"/job/[^/]+/([0-9]+)",
    "www.google.com": r"/about/careers/applications/jobs/results/([0-9]+)(?:-[^/]+)?",
    "www.metacareers.com": r"/jobs/([0-9]+)",
    "www.shopify.com": rf"/careers/[^/]+_({JOB_UUID})",
}


def check_company_job(browser: requests.Session, api: requests.Session, url: str) -> CheckResult | None:
    """Return None for unrecognized hosts so the main checker can dispatch them."""
    host = urlparse(url).hostname
    if host in COMPANY_GREENHOUSE_BOARDS or host in EIGHTFOLD_SITES or host == "www.databricks.com":
        return check_company_api(api, url)
    if host in COMPANY_PAGE_ROUTES:
        response = fetch_job_page(browser, url)
        if isinstance(response, CheckResult):
            return response
        return check_company_page(url, response)
    return None


def check_company_api(session: requests.Session, url: str) -> CheckResult:
    """Check a company-branded URL against its verified, job-specific data source."""
    parsed = urlparse(url)
    host = parsed.hostname
    eightfold = host in EIGHTFOLD_SITES
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=True)
    unsupported = CheckResult("UNKNOWN", "Company URL does not identify a supported job")
    if eightfold:
        route = re.fullmatch(r"/careers/job/([0-9]+)", path)
        if not route:
            return unsupported
        job_id = route[1]
        api_host, domain = EIGHTFOLD_SITES[host]
        endpoint = (f"https://{api_host}/api/pcsx/position_details"
                    f"?position_id={job_id}&domain={domain}")
    else:
        if host == "www.databricks.com":
            route = re.fullmatch(r"/company/careers/[^/]+/[^/]+-([0-9]+)", path)
            if not route:
                return unsupported
            board, job_id = "databricks", route[1]
            if query.get("gh_jid", [job_id]) != [job_id]:
                return unsupported
        else:
            board, job_path = COMPANY_GREENHOUSE_BOARDS[host]
            ids = query.get("gh_jid", [])
            if len(ids) != 1 or not re.fullmatch(r"[0-9]+", ids[0]):
                return unsupported
            job_id = ids[0]
            if not re.fullmatch(job_path.format(id=job_id), path) or query.get("job_id", ids) != ids:
                return unsupported
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}"

    try:
        response = session.get(endpoint, allow_redirects=False, timeout=(10, 30))
        payload = response.json()
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"Company job API failed: {type(error).__name__}")
    if isinstance(payload, dict):
        if eightfold:
            job = payload.get("data")
            missing = payload.get("error") == {"message": "Position not found"}
        else:
            job = payload
            missing = payload.get("error") == "Job not found"
        if (response.status_code == 404 and payload.get("status") == 404 and missing
                and not (isinstance(job, dict) and (job.get("id") or job.get("title") or job.get("name")))):
            if not eightfold and not greenhouse_board_exists(session, endpoint):
                return CheckResult("UNKNOWN", "Could not confirm the employer's Greenhouse board")
            return CheckResult("CLOSED", "Company job API reports the requested posting is missing")
        if (response.status_code == 200 and (not eightfold or payload.get("status") == 200)
                and isinstance(job, dict) and str(job.get("id")) == job_id
                and (job.get("name") or job.get("title"))):
            return CheckResult("OPEN", "Company job API returned the requested posting")
    return CheckResult("UNKNOWN", f"Inconclusive company job API response (HTTP {response.status_code})")


def check_company_page(url: str, response: requests.Response) -> CheckResult:
    source, final = urlparse(url), urlparse(response.url)
    host, path = source.hostname, source.path.rstrip("/")
    route = re.fullmatch(COMPANY_PAGE_ROUTES[host], path)
    if not route or host != final.hostname:
        return CheckResult("UNKNOWN", "Company page did not return the requested job route")
    career_path = path.partition("/JobDetail/")[0]
    if final.path.rstrip("/") != path:
        return CheckResult("UNKNOWN", "Inconclusive company career site redirect")
    if response.status_code in {404, 410}:
        return check_missing_page(response)
    if response.status_code != 200:
        return CheckResult("UNKNOWN", f"Company job page HTTP {response.status_code}")

    page = JobPage()
    try:
        page.feed(response.text)
        page.close()
    except (ValueError, AssertionError):
        return CheckResult("UNKNOWN", "Could not parse the company job page")
    for posting in page.postings:
        if isinstance(posting, str):
            canonical = urlparse(posting)
            if canonical.hostname == host and canonical.path.rstrip("/") == path:
                return CheckResult("OPEN", "Company page returned JobPosting data for the requested job")
    job_id = route[1]
    messages = {part.strip().casefold() for part in page.parts}
    if host in {"jobs.l3harris.com", "careers.acuityinc.com"}:
        if any(link.partition("?")[0] == f"/talentcommunity/apply/{job_id}/" for link in page.links):
            return CheckResult("OPEN", "SuccessFactors returned the requested application link")
        if not page.postings and messages & {"sorry, this position has been filled.", "désolé, ce poste est déjà pourvu."}:
            return CheckResult("CLOSED", "SuccessFactors says this position has been filled")
    if host == "www.google.com":
        if any(link.startswith("./apply?jobId=") for link in page.links):
            return CheckResult("OPEN", "Google Careers returned an application link")
        if "job not found" in page.headings and "this job may have been taken down." in messages:
            return CheckResult("CLOSED", "Google Careers reports job not found")
    if ((host == "amazon.jobs" and f"https://www.amazon.jobs/applicant/jobs/{job_id}/apply" in page.links)
            or (host == "www.shopify.com" and "#apply" in page.links)
            or (host == "jobs.ea.com" and any(f"{prefix}{career_path}/ApplicationMethods?jobId={job_id}"
                                               in page.links for prefix in ("", f"https://{host}")))):
        return CheckResult("OPEN", "Company job page returned an application link")
    if (host == "jobs.ea.com" and not page.postings
            and "thank you for your interest! this position is no longer accepting applications." in messages):
        return CheckResult("CLOSED", "EA says this position is no longer accepting applications")
    if (not page.links and not page.postings and len(page.headings) == 1
            and " ".join(" ".join(page.parts).casefold().split()).rstrip(".!") == page.headings[0]
            and page.headings[0] in CLOSED_PHRASES["generic"]):
        return CheckResult("CLOSED", "Company job page displays an explicit closure heading")
    return CheckResult("UNKNOWN", "Company job page has no conclusive posting state")
