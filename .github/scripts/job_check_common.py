"""Evidence and HTTP handling shared by company and ATS posting checks."""
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re
from typing import Literal

import requests


JOB_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


Status = Literal["CLOSED", "OPEN", "UNKNOWN"]

# These are explicit messages from ATS error/closed pages. Keep the phrases
# specific: generic words such as "closed" or "unavailable" create false
# positives on otherwise valid career pages.
CLOSED_PHRASES = {
    "generic": (
        "this position has been filled",
        "position has been filled",
        "this job posting is no longer active",
        "this job posting has expired",
        "this posting has closed",
        "this job is no longer available",
        "this job is no longer posted",
        "this job is closed",
        "this position is closed",
        "this position is no longer available",
        "this role is no longer available",
        "this vacancy is no longer available",
        "this opening is no longer available",
        "no longer accepting applications",
        "no longer accepting candidates",
        "requisition closed",
        "job requisition is no longer available",
        "job posting is no longer available",
        "the job you are looking for is no longer available",
        "the job you are trying to view is no longer available",
        "the requisition you are looking for is no longer available",
        "the job posting you are looking for does not exist",
        "this job posting does not exist",
        "this job no longer exists",
        "this position no longer exists",
        "this requisition no longer exists",
        "this requisition does not exist",
        "this opportunity no longer exists",
        "this opportunity does not exist",
        "the page you are looking for doesn't exist",
        "the page you are looking for does not exist",
        "looks like this job no longer exists",
    ),
    "workday": (
        "job closed",
        "job posting has closed",
        "job application is no longer available",
        "this job does not exist",
        "the job you are looking for does not exist",
    ),
    "greenhouse": ("this job is no longer available",),
    "lever": ("this job is no longer available",),
    "ashby": ("this job is no longer available",),
    "eightfold": ("this job is no longer available",),
    "successfactors": ("this job is no longer available",),
}


@dataclass(frozen=True)
class CheckResult:
    status: Status
    reason: str


def greenhouse_board_exists(session: requests.Session, endpoint: str) -> bool:
    # A deleted board produces the same job-level 404 as a deleted job.
    try:
        reply = session.get(endpoint.rsplit("/jobs/", 1)[0], allow_redirects=False, timeout=(10, 30))
        info = reply.json() if reply.status_code == 200 else None
    except requests.RequestException:
        return False
    return isinstance(info, dict) and bool(info.get("name"))


class PublicMarkup(HTMLParser):
    """Deliver only page elements outside hidden subtrees and inert templates."""

    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        hidden = (tag in {"template", "noscript", "style"} or "hidden" in fields
                  or (fields.get("aria-hidden") or "").lower() == "true"
                  or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                               fields.get("style") or "", re.I))
        if self.ignored or hidden:
            if tag not in self.void:
                self.ignored.append(tag)
        else:
            self.start(tag, fields)

    def handle_endtag(self, tag):
        if not self.ignored:
            self.end(tag)
        elif tag in self.ignored:
            while self.ignored.pop() != tag:
                pass

    def handle_data(self, data):
        if not self.ignored:
            self.data(data)


class JobPage(PublicMarkup):
    """Read application links, complete headings, and posting data."""

    def __init__(self):
        super().__init__()
        self.links = []
        self.postings = []
        self.headings = []
        self.parts = []
        self.heading = None
        self.script_type = None
        self.ashby_states = []
        self.canonical_url = None
        self.job_title = None
        self.og_url = None
        self.workday_availability = []

    def start(self, tag, fields):
        if tag in {"h1", "h2"}:
            self.heading = []
        elif tag == "a" and fields.get("href"):
            self.links.append(fields["href"])
        elif tag == "script":
            self.script_type = fields.get("type") or "text/javascript"
        elif tag == "link" and fields.get("rel") == "canonical":
            self.canonical_url = fields.get("href")
        elif tag == "meta" and fields.get("property") == "og:title":
            self.job_title = fields.get("content")
        elif tag == "meta" and fields.get("property") == "og:url":
            self.og_url = fields.get("content")

    def end(self, tag):
        if tag in {"h1", "h2"} and self.heading is not None:
            self.headings.append(" ".join("".join(self.heading).casefold().split()).rstrip(".!"))
            self.heading = None
        elif tag == "script":
            self.script_type = None

    def data(self, data):
        if self.script_type == "application/ld+json":
            try:
                obj = json.loads(data)
            except ValueError:
                return
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting" and obj.get("title"):
                self.postings.append(obj.get("url"))
        elif self.script_type in {"text/javascript", "application/javascript"}:
            config = re.match(r"\s*window\.workday\s*=\s*window\.workday\s*\|\|\s*\{(.*?)\}\s*;", data, re.S)
            if config:
                self.workday_availability.extend(re.findall(
                    r"^\s*postingAvailable:\s*(true|false)\s*,?\s*$", config[1], re.M
                ))
            match = re.match(r"\s*window\.__appData\s*=\s*", data)
            if match:
                try:
                    state, _ = json.JSONDecoder().raw_decode(data[match.end():])
                except ValueError:
                    state = None
                self.ashby_states.append(state)
        elif self.script_type is None:
            self.parts.append(data)
            if self.heading is not None:
                self.heading.append(data)


def check_missing_page(response: requests.Response) -> CheckResult:
    """A broken status code must not override a posting or an access challenge."""
    page = JobPage()
    page.feed(response.text)
    page.close()
    labels = {part.strip().casefold() for part in page.parts}
    if (page.postings or any(isinstance(s, dict) and s.get("posting") for s in page.ashby_states)
            or labels & {"apply now", "i'm interested", "access denied", "verify you are human", "just a moment..."}
            or any(re.search(r"(?:[/#]apply(?:[/#?]|$)|/applicationmethods\?)", link, re.I) for link in page.links)):
        return CheckResult("UNKNOWN", f"HTTP {response.status_code} conflicts with the page content")
    return CheckResult("CLOSED", f"Requested job page HTTP {response.status_code}")


def fetch_job_page(session: requests.Session, url: str) -> requests.Response | CheckResult:
    try:
        return session.get(url, allow_redirects=True, timeout=(10, 30))
    except requests.RequestException as error:
        return CheckResult("UNKNOWN", f"Request failed: {type(error).__name__}")
