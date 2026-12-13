"""Exercise company-branded Apply links through the scheduled checker's entry point."""

import json
import unittest
from unittest.mock import Mock

import requests

import check_closed_jobs as checker


def reply(status, payload):
    result = Mock(status_code=status)
    result.json.return_value = payload
    return result


class CompanyApiTests(unittest.TestCase):
    stripe = "https://stripe.com/jobs/search?gh_jid=8328664"
    microsoft = "https://apply.careers.microsoft.com/careers/job/1970393557076203"

    def check(self, url, *responses):
        api, browser = Mock(), Mock()
        api.get.side_effect = responses
        status = checker.check_url(browser, url, public_api_session=api).status
        browser.get.assert_not_called()
        return status, [call.args[0] for call in api.get.call_args_list]

    def test_verified_board_and_matching_job_id(self):
        status, calls = self.check(self.stripe, reply(200, {"id": 8328664, "title": "Intern"}))
        self.assertEqual((status, calls), ("OPEN", ["https://boards-api.greenhouse.io/v1/boards/stripe/jobs/8328664"]))
        for url in ["https://www.pinterestcareers.com/jobs/8328664/intern/?gh_jid=8328664",
                    "https://www.databricks.com/company/careers/engineering/intern-8328664"]:
            self.assertEqual(self.check(url, reply(200, {"id": 8328664, "title": "Intern"}))[0], "OPEN")
        self.assertEqual(self.check(self.stripe, reply(200, {"id": 123, "title": "Other job"}))[0], "UNKNOWN")

    def test_missing_job_requires_a_live_board(self):
        missing = reply(404, {"status": 404, "error": "Job not found"})
        status, calls = self.check(self.stripe, missing, reply(200, {"name": "Stripe"}))
        self.assertEqual(status, "CLOSED")
        self.assertEqual(calls[-1], "https://boards-api.greenhouse.io/v1/boards/stripe")
        for board in [reply(404, {"status": 404, "error": "Job board not found"}), requests.Timeout()]:
            self.assertEqual(self.check(self.stripe, missing, board)[0], "UNKNOWN")

    def test_ambiguous_identifiers_never_reach_the_api(self):
        for url in [self.stripe + "&gh_jid=123", self.stripe.replace("/jobs/search", "/login"),
                    "https://block.xyz/careers/jobs/123?gh_jid=456",
                    "https://www.d2l.com/careers/jobs/?job_id=123&gh_jid=456"]:
            self.assertEqual(self.check(url), ("UNKNOWN", []))

    def test_qualcomm_alias_uses_branded_eightfold_api(self):
        for host in ("qualcomm.eightfold.ai", "careers.qualcomm.com"):
            url = f"https://{host}/careers/job/123"
            missing = {"status": 404, "error": {"message": "Position not found"}, "data": {}}
            status, calls = self.check(url, reply(404, missing))
            self.assertEqual(status, "CLOSED")
            self.assertEqual(calls, ["https://careers.qualcomm.com/api/pcsx/position_details"
                                     "?position_id=123&domain=qualcomm.com"])
            self.assertEqual(self.check(url, reply(404, {}))[0], "UNKNOWN")
            job = {"status": 200, "data": {"id": 123, "name": "Intern"}}
            self.assertEqual(self.check(url, reply(200, job))[0], "OPEN")

    def test_microsoft_open_and_missing_records(self):
        job = {"id": 1970393557076203, "name": "Research Intern"}
        missing = {"status": 404, "error": {"message": "Position not found"}, "data": {}}
        status, calls = self.check(self.microsoft + "?hl=en", reply(200, {"status": 200, "data": job}))
        self.assertEqual(status, "OPEN")
        self.assertEqual(calls, ["https://apply.careers.microsoft.com/api/pcsx/position_details"
                                 "?position_id=1970393557076203&domain=microsoft.com"])
        self.assertEqual(self.check(self.microsoft, reply(404, missing))[0], "CLOSED")
        self.assertEqual(self.check(self.microsoft, reply(200, missing))[0], "UNKNOWN")

    def test_access_and_transport_failures(self):
        invalid = reply(404, None)
        invalid.json.side_effect = requests.JSONDecodeError("invalid", "", 0)
        for url in [self.stripe, self.microsoft]:
            for response in [invalid, reply(404, {}), reply(429, {}), reply(503, {}), requests.Timeout()]:
                self.assertEqual(self.check(url, response)[0], "UNKNOWN")

    def test_error_and_job_data_in_the_same_response(self):
        for url, payload in [
            (self.microsoft, {"status": 404, "error": {"message": "Position not found"},
                              "data": {"id": 1970393557076203, "name": "Intern"}}),
            (self.stripe, {"status": 404, "error": "Job not found", "id": 8328664}),
        ]:
            self.assertEqual(self.check(url, reply(404, payload))[0], "UNKNOWN")


class CompanyPageTests(unittest.TestCase):
    kpmg = "https://careers.kpmg.ca/jobs/38148?icims=1&lang=en-us"
    ea = "https://jobs.ea.com/en_US/careers/JobDetail/Intern/216232"
    google = "https://www.google.com/about/careers/applications/jobs/results/104405499448828614"

    def check(self, url, status, html="", final=None):
        browser = Mock()
        browser.get.return_value = Mock(status_code=status, text=html, url=final or url)
        return checker.check_url(browser, url, public_api_session=Mock()).status

    def test_kpmg_requires_the_requested_posting(self):
        def schema(url):
            job = {"@type": "JobPosting", "title": "Junior Risk Analyst", "url": url}
            return '<script type="application/ld+json">' + json.dumps(job) + "</script>"

        self.assertEqual(self.check(self.kpmg, 200, schema(self.kpmg)), "OPEN")
        self.assertEqual(self.check(self.kpmg, 200, schema(self.kpmg.replace("38148", "34407"))), "UNKNOWN")
        self.assertEqual(self.check(self.kpmg.replace("38148", "34407"), 404), "CLOSED")
        for code in [404, 410]:
            for content in [schema(self.kpmg), "<h1>Access denied</h1>", '<a href="/apply">Apply</a>']:
                self.assertEqual(self.check(self.kpmg, code, content), "UNKNOWN")
        for code in [403, 429, 503]:
            self.assertEqual(self.check(self.kpmg, code, schema(self.kpmg)), "UNKNOWN")
        for final in ["https://careers.kpmg.ca/jobs", "https://careers.kpmg.ca/login",
                      "https://example.org/jobs/38148"]:
            self.assertEqual(self.check(self.kpmg, 404, final=final), "UNKNOWN")

    def test_ea_search_redirect_alone_is_inconclusive(self):
        search = "https://jobs.ea.com/en_US/careers/SearchJobs"
        listing = '<a href="https://jobs.ea.com/en_US/careers/JobDetail/Engineer/216301">Engineer</a>'
        self.assertEqual(self.check(self.ea, 200, listing, search), "UNKNOWN")
        self.assertEqual(self.check(self.ea, 200, "Maintenance", search), "UNKNOWN")
        self.assertEqual(self.check(self.ea, 403, listing, search), "UNKNOWN")
        self.assertEqual(self.check(self.ea, 200, listing, search.replace("en_US", "de_DE")), "UNKNOWN")
        self.assertEqual(self.check(self.ea, 200, '<a href="/en_US/careers/ApplicationMethods?jobId=216232">Apply</a>'),
                         "OPEN")

    def test_google_and_successfactors_soft_closures(self):
        missing = "<h2>Job not found.</h2><p>This job may have been taken down.</p>"
        self.assertEqual(self.check(self.google, 200, missing), "CLOSED")
        self.assertEqual(self.check(self.google, 200, "<template>" + missing + "</template>"), "UNKNOWN")
        sap = "https://jobs.l3harris.com/job/Waterdown-Intern/1430128900/?ats=successfactors"
        filled = "<p><strong>Sorry, this position has been filled.</strong></p>"
        self.assertEqual(self.check(sap, 200, filled), "CLOSED")
        self.assertEqual(self.check(sap, 200, filled + '<a href="/talentcommunity/apply/1430128900/">Apply</a>'),
                         "OPEN")

    def test_visible_ea_and_french_successfactors_notices(self):
        acuity = "https://careers.acuityinc.com/job/Brossard-Stage/1434107300/?ats=successfactors"
        for url, notice, apply in [
            (self.ea, "Thank you for your interest! This position is no longer accepting applications.",
             "/en_US/careers/ApplicationMethods?jobId=216232"),
            (acuity, "Désolé, ce poste est déjà pourvu.", "/talentcommunity/apply/1434107300/?locale=fr_CA"),
        ]:
            html = f'<h1>Intern</h1><div>{notice}</div><a href="/">Home</a>'
            self.assertEqual(self.check(url, 200, html), "CLOSED")
            self.assertEqual(self.check(url, 200, html.replace("<div>", "<div hidden>")), "UNKNOWN")
            self.assertEqual(self.check(url, 200, html + f'<a href="{apply}">Apply</a>'), "OPEN")

    def test_company_shell_and_errors_are_inconclusive(self):
        gs = "https://higher.gs.com/roles/171567"
        self.assertEqual(self.check(gs, 500, "<h1>Internal Server Error</h1>"), "UNKNOWN")
        self.assertEqual(self.check(gs, 200, "<title>Careers</title>"), "UNKNOWN")
        self.assertEqual(self.check(gs, 200, "<h1>This position has been filled.</h1>"), "CLOSED")
        self.assertEqual(self.check(gs, 200, "<p>This position has been filled.</p>"), "UNKNOWN")
        shopify = "https://www.shopify.com/careers/intern_7ebb28da-0f4a-40ae-b41f-f5de60f3ca2a"
        self.assertEqual(self.check(shopify, 410), "CLOSED")
        self.assertEqual(self.check(shopify, 200, '<a href="#apply">Apply</a>'), "OPEN")
