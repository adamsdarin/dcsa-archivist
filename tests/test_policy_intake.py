"""Policy Watch intake (added 2026-11-18): plans from Librarian packages of DoD issuances,
Federal Register documents and oversight reports; supersession proposals and their
application; the third event consumer; the authority of the new collections.
Synthetic PDFs and a scratch library only.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dcsa_custodian.authority import classify_authority
from dcsa_custodian.common import read_json, sha256_file, write_json
from dcsa_custodian.events import CONSUMERS, event_consumers, relevant_to, same_event
from dcsa_custodian.intake import stage_intake
from dcsa_custodian.policy_intake import TAXONOMY, apply_supersession, build_policy_plan, identify, same_characters, split_glued_numbers
import test_custodian
from _workspace import workspace_root
from test_voi_intake import make_pdf

PSP_LISTING = {"number": "DoWI 5200.02", "subject": "DoD Personnel Security Program (PSP)", "issued": "2014-03-21",
               "change": "CH 4", "change_date": "2026-11-12", "url": "https://www.esd.whs.mil/Portals/54/x/520002p.pdf?ver=B"}
PSP_PAGES = [["Department of War", "INSTRUCTION", "NUMBER 5200.02", "DOD PERSONNEL SECURITY PROGRAM (PSP)",
              "Originating Component: Office of the Under Secretary for Intelligence and Security",
              "Effective: March 21, 2014", "Change 4 Effective: November 12, 2026"],
             ["TABLE OF CONTENTS", "SECTION 1: GENERAL ISSUANCE INFORMATION"]]
HELD_PSP = "DODI 5200.02 DoD Personnel Security Program PSP 2020-09-24"


class PolicyIntakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.base, self.library, self.quarantine = base, base / "library", base / "quarantine"
        self.library.mkdir()
        self.quarantine.mkdir()
        test_custodian.CustodianTests().make_library(self.library)
        self.manifest = self.library / "ROBOT_READABLE_DIRECTORY/MANIFESTS/documents.jsonl"
        self.add_record({"document_id": "dcsa-dodi-dodi-5200-02-personnel-security", "collection_id": "dodi", "domain": "authorities",
                         "authority_tier": 2, "current_status": "current", "title": HELD_PSP,
                         "human_source_path": f"HUMAN_READABLE_DIRECTORY/AUTHORITIES/DODI/{HELD_PSP}.pdf",
                         "robot_text_path": f"ROBOT_READABLE_DIRECTORY/TEXT/AUTHORITIES/DODI/{HELD_PSP}.txt"})

    def add_record(self, record: dict) -> None:
        with self.manifest.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record) + "\n")

    def package(self, pages, source_id, url, listing=None, name="document.pdf", **fields) -> Path:
        source = self.quarantine / name
        source.write_bytes(make_pdf(pages))
        package = {"producer_id": "dcsa-librarian", "approval_state": "quarantined_unreviewed", "source_filename": name,
                   "requested_source_uri": url, "resolved_source_uri": url, "retrieved_at": "2026-11-18T10:10:00Z",
                   "mime_type": "application/pdf", "source_sha256": sha256_file(source), "source_bytes": source.stat().st_size,
                   "publisher_claim": fields.pop("publisher_claim", ""), "source_id": source_id}
        if listing is not None:
            package["listing_row"] = listing
        package.update(fields)
        write_json(self.quarantine / f"{name}.intake.json", package)
        return self.quarantine / f"{name}.intake.json"

    def plan(self, package: Path, pages, out: str = "plan"):
        independent = lambda pdf: (["\n".join(lines) for lines in pages], "test extractor 1.0")
        return build_policy_plan(self.library, package, self.base / out, independent)

    def test_a_dod_issuance_is_filed_with_its_siblings_and_its_held_edition_is_proposed_superseded(self) -> None:
        package = self.package(PSP_PAGES, "dod-issuances-dodi", PSP_LISTING["url"], PSP_LISTING, "520002p.pdf")
        summary = self.plan(package, PSP_PAGES)
        item = read_json(self.base / "plan/plan.json")["items"][0]
        record = item["record"]
        self.assertEqual(record["title"], "DODI 5200.02 DoD Personnel Security Program PSP 2026-11-12")
        self.assertEqual((record["collection_id"], record["authority_tier"], record["current_status"]), ("dodi", 2, "current_or_verify"))
        self.assertEqual(record["official_number"], "DoWI 5200.02")
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/AUTHORITIES/DODI/"))
        self.assertIn("pages 1-2 state Change 4", item["review"]["identity"])
        proposals = read_json(Path(summary["supersession_proposals"]))
        [decision] = proposals["decisions"]
        self.assertEqual((decision["source_document_id"], decision["decision"]), ("dcsa-dodi-dodi-5200-02-personnel-security", "superseded"))
        self.assertTrue(decision["evidence"][0]["url"].startswith("https://www.esd.whs.mil/"))
        staged = self.base / "staged"
        self.assertIn(record["robot_text_path"], stage_intake(self.library, staged, self.base / "plan/plan.json"))
        self.assertFalse((self.library / record["robot_text_path"]).exists(), "the library itself was only read")

    def test_a_held_file_is_recognised_when_its_record_states_no_hash(self) -> None:
        package = self.package(PSP_PAGES, "dod-issuances-dodi", PSP_LISTING["url"], PSP_LISTING, "520002p.pdf")
        content = (self.quarantine / "520002p.pdf").read_bytes()
        path = "HUMAN_READABLE_DIRECTORY/TOOLS/Another Name.pdf"
        self.add_record({"document_id": "dcsa-job_aids-another-name", "collection_id": "job_aids", "title": "Another Name",
                         "human_source_path": path, "robot_text_path": "ROBOT_READABLE_DIRECTORY/TEXT/TOOLS/Another Name.txt"})
        self.plan(package, PSP_PAGES, "no-file")  # a record whose file is missing is no match
        held = self.library / path
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_bytes(bytes([content[0] ^ 1]) + content[1:])
        self.plan(package, PSP_PAGES, "same-size")  # the same size is not enough
        held.write_bytes(content)
        with self.assertRaisesRegex(ValueError, "exact bytes under another record: dcsa-job_aids-another-name"):
            self.plan(package, PSP_PAGES, "same-bytes")
        self.assertFalse((self.base / "same-bytes").exists())

    def test_the_document_must_say_what_the_listing_says(self) -> None:
        wrong_change = [[line.replace("Change 4", "Change 3") for line in PSP_PAGES[0]], PSP_PAGES[1]]
        with self.assertRaisesRegex(ValueError, "do not state Change 4"):
            self.plan(self.package(wrong_change, "dod-issuances-dodi", PSP_LISTING["url"], PSP_LISTING, "a.pdf"), wrong_change, "a")
        wrong_date = [[line.replace("November 12, 2026", "November 13, 2026") for line in PSP_PAGES[0]], PSP_PAGES[1]]
        with self.assertRaisesRegex(ValueError, "listing date 2026-11-12"):
            self.plan(self.package(wrong_date, "dod-issuances-dodi", PSP_LISTING["url"], PSP_LISTING, "b.pdf"), wrong_date, "b")
        manual = dict(PSP_LISTING, number="DoWM 5200.02")
        with self.assertRaisesRegex(ValueError, "DoD Manual"):
            self.plan(self.package(PSP_PAGES, "dod-issuances-dodm", PSP_LISTING["url"], manual, "c.pdf"), PSP_PAGES, "c")
        for folder in ("a", "b", "c"):
            self.assertFalse((self.base / folder / "plan.json").exists())

    def test_a_federal_register_rule_is_checked_by_number_and_date(self) -> None:
        listing = {"document_number": "2026-21234", "title": "National Industrial Security Program Operating Manual (NISPOM)", "type": "Rule",
                   "publication_date": "2026-11-02", "agencies": ["Defense Department"], "query": "Rules amending 32 CFR Part 117",
                   "url": "https://www.govinfo.gov/content/pkg/FR-2026-11-02/pdf/2026-21234.pdf"}
        pages = [["Federal Register / Vol. 91, No. 210 / Monday, November 2, 2026 / Rules and Regulations", "32 CFR Part 117", "NISPOM"],
                 ["[FR Doc. 2026-21234 Filed 10-30-26; 8:45 am]"]]
        summary = self.plan(self.package(pages, "federal-register-api", listing["url"], listing, "2026-21234.pdf"), pages)
        record = read_json(self.base / "plan/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["authority_tier"], record["document_type"]), ("federal_register", 3, "Rule"))
        self.assertTrue(record["title"].startswith("FR 2026-21234 National Industrial Security Program"))
        self.assertIsNone(summary["supersession_proposals"])
        wrong = [[pages[0][0].replace("November 2", "November 3")], pages[1]]
        with self.assertRaisesRegex(ValueError, "publication date"):
            self.plan(self.package(wrong, "federal-register-api", listing["url"], listing, "x.pdf"), wrong, "x")

    def test_a_federal_register_number_printed_with_a_dash_other_than_a_hyphen_is_the_same_number(self) -> None:
        listing = {"document_number": "2026-23044", "title": "Questionnaire for National Security Positions", "type": "Notice",
                   "publication_date": "2026-11-12", "url": "https://www.govinfo.gov/content/pkg/FR-2026-11-12/pdf/2026-23044.pdf"}
        header = "Federal Register / Vol. 91, No. 217 / Thursday, November 12, 2026 / Notices"
        # govinfo prints an en dash; the synthetic PDF cannot carry one, so the check is given the extracted text.
        for dash in "-‐‑‒–":
            identity = identify("federal_register", {"listing_row": listing}, [header, f"[FR Doc. 2026{dash}23044 Filed 11-10-26]"])
            self.assertIn("the text states FR document number 2026-23044", identity["evidence"])
        for other in ("2026–23045", "2026 23044", "2026—23044"):
            with self.assertRaisesRegex(ValueError, "never states Federal Register document number"):
                identify("federal_register", {"listing_row": listing}, [header, f"[FR Doc. {other} Filed 11-10-26]"])

    def test_an_oversight_report_needs_its_report_number_in_the_text(self) -> None:
        url = "https://www.gao.gov/assets/gao-27-109100.pdf"
        listing = {"title": "Personnel Vetting: DCSA Should Improve Its Investigation Timeliness Data", "url": url}
        pages = [["GAO-27-109100", "PERSONNEL VETTING", "DCSA Should Improve Its Investigation Timeliness Data"], ["What GAO Found"]]
        self.plan(self.package(pages, "gao-reports", url, listing, "gao-27-109100.pdf"), pages)
        record = read_json(self.base / "plan/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["authority_tier"], record["domain"]), ("oversight_reports", 7, "oversight"))
        self.assertTrue(record["title"].startswith("GAO-27-109100 Personnel Vetting"))
        other = [["GAO-27-100001", "Medicare"], ["What GAO Found"]]
        with self.assertRaisesRegex(ValueError, "GAO-27-109100"):
            self.plan(self.package(other, "gao-reports", url, listing, "y.pdf"), other, "y")

    def test_what_this_command_cannot_check_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "no filing rule"):
            self.plan(self.package(PSP_PAGES, "somewhere-else", PSP_LISTING["url"], PSP_LISTING, "d.pdf"), PSP_PAGES, "d")
        memo = self.package(PSP_PAGES, "opm-chcoc-memos", "https://www.opm.gov/chcoc/latest-memos/vetting-memo/", None, "e.html",
                            mime_type="text/html", publisher_claim="Vetting memo")
        with self.assertRaisesRegex(ValueError, "not a PDF"):
            self.plan(memo, PSP_PAGES, "e")
        short = self.package([["Fact sheet"]], "tw2-performance", "https://assets.performance.gov/files/x.pdf", None, "f.pdf", publisher_claim="fact sheet")
        with self.assertRaisesRegex(ValueError, "too short"):
            self.plan(short, [["Fact sheet"]], "f")

    def test_a_short_title_is_checked_word_for_word(self) -> None:
        # Owner, 2026-12-21: DCSA lists its CUI 101 slides as "DCSA CUI 101"; one long word is too few for the share test.
        claim = {"publisher_claim": "DCSA CUI 101"}
        identity = identify("generic", claim, ["DCSA CUI Program", "CUI is a category of unclassified information.", "CUI 101 | Version 2.0"])
        self.assertEqual(identity["stem"], "DCSA CUI 101")
        self.assertIn("every word of the short listing title (101, cui, dcsa) is printed as a word on pages 1-3", identity["evidence"])
        # A word inside another is not the word: 1010 is not 101, and "circuit" does not print CUI.
        for pages, missing in ((["DCSA CUI Program", "Room 1010"], "101"), (["DCSA circuit 101"], "cui"), (["CUI 101"], "dcsa")):
            with self.assertRaisesRegex(ValueError, f"do not print {missing} of the listing's short title"):
                identify("generic", claim, pages)
        # Two words are still too few, however short or long, and stop words do not count toward three.
        for title in ("CUI 101", "Fact sheet", "The CUI Guide", "DoD CUI PDF"):
            with self.assertRaisesRegex(ValueError, "too short"):
                identify("generic", {"publisher_claim": title}, [title, "DCSA CUI 101 fact sheet guide"])
        # A title with three long words still takes the share test, unchanged.
        with self.assertRaisesRegex(ValueError, "only 1 of 3 words"):
            identify("generic", {"publisher_claim": "Marking Controlled Information"}, ["Controlled", "something else"])

    def test_a_short_title_word_may_be_printed_in_its_long_form(self) -> None:
        # performance.gov lists "FY26-Q4 QPR"; the report prints "Quarterly Progress Report" and "FY2026-Q4".
        claim = {"publisher_claim": "FY26-Q4 QPR"}
        pages = ["Trusted Workforce 2.0 FY2026 Quarter 4", "TW 2.0 Quarterly Progress Report | 2", "In FY2026-Q4, the PAC"]
        evidence = identify("generic", claim, pages)["evidence"]
        self.assertIn("'fy26' of the title is printed as 'FY2026'", evidence)
        self.assertIn("'qpr' of the title is printed as 'Quarterly Progress Report'", evidence)
        for wrong, missing in ((["FY2025-Q4", pages[1]], "fy26"), (["FY2026-Q3", pages[1]], "q4"),
                               (["FY2026-Q4", "quickly put right"], "qpr"), (["FY2026-Q4", "Quarterly Report"], "qpr"),
                               (["FY2026-Q4", "Quarterly Progress Update Report"], "qpr")):
            with self.assertRaisesRegex(ValueError, f"do not print {missing} of the listing's short title"):
                identify("generic", claim, wrong)

    def test_numbers_run_together_are_split_only_where_the_other_extractor_prints_the_same_digits(self) -> None:
        self.assertEqual(split_glued_numbers("Days 1211903740", "Days 40 37 90 11 2 1 8"),
                         ("Days 1 2 11 90 37 40", [{"printed": "1211903740", "split": "1 2 11 90 37 40"}]))
        self.assertEqual(split_glued_numbers("Days 4037901121", "Days 40 37 90 11 2 1 x")[0], "Days 40 37 90 11 2 1")
        for page, other in (("Days 1211903741", "Days 40 37 90 11 2 1"),      # a digit differs
                            ("Days 1211903740", "Days 40 37 x 90 11 2 1"),    # not side by side
                            ("Call 18005551234", "Call 18005551234 1800 555 1234"),  # printed whole there too
                            ("Days 121190", "Days 90 11 2 1"),                # too short a run to judge
                            ("Days 12345678 ", "12 34 56 78 a 1 234 56 78")):  # two ways to split it
            self.assertEqual(split_glued_numbers(page, other), (page, []))

    def test_text_printed_over_text_agrees_only_when_the_characters_are_the_same(self) -> None:
        cover, mixed = "Page 1 of 2 Quarter 4 PERFORMANCE COUNCIL", "Quarter 4 PERFPOagRe 1MofA2NCE COUNCIL"
        self.assertTrue(same_characters(cover, mixed))
        self.assertFalse(same_characters(cover, mixed.replace("NCE", "NCEX")), "a character more")
        self.assertFalse(same_characters(cover, cover), "nothing to excuse")
        self.assertFalse(same_characters("Total 12 34", "Total 13 24"), "a number put together wrongly")
        self.assertFalse(same_characters("a" * 41, "a" * 20 + " " + "a" * 21), "too much text to excuse")
        pages = [["Quarterly Progress Report", "Page 1 of 2", "PERFORMANCE COUNCIL"]]
        package = self.package(pages, "tw2-performance", "https://www.performance.gov/assets/files/c.pdf", None, "c.pdf",
                               publisher_claim="Quarterly Progress Report")
        build_policy_plan(self.library, package, self.base / "c", lambda _: (["Quarterly Progress Report PERFPOagRe 1MofA2NCE COUNCIL"], "second"))
        self.assertEqual(read_json(self.base / "c/extraction-report.json")["parity"]["pages_with_the_same_characters"], [1])
        self.assertIn("printed over text", read_json(self.base / "c/plan.json")["items"][0]["review"]["parity"])
        with self.assertRaisesRegex(ValueError, "extraction parity failed"):
            build_policy_plan(self.library, package, self.base / "e", lambda _: (["Quarterly Progress Report PERFPOagRe 1MofA3NCE COUNCIL"], "second"))

    def test_a_plan_records_the_spaces_it_put_back_and_still_fails_on_a_real_disagreement(self) -> None:
        pages = [["Legacy Metrics Report", "Average days", "Days 1211903740"]]
        package = self.package(pages, "tw2-performance", "https://www.performance.gov/assets/files/m.pdf", None, "m.pdf",
                               publisher_claim="Legacy Metrics Report")
        build_policy_plan(self.library, package, self.base / "m", lambda _: (["Legacy Metrics Report Average days Days 40 37 90 11 2 1"], "second"))
        text = next((self.base / "m").glob("*.txt")).read_text(encoding="utf-8")
        self.assertIn("Days 1 2 11 90 37 40", text)
        self.assertIn("No digit was changed", text)
        self.assertEqual(read_json(self.base / "m/extraction-report.json")["numbers_split"][0]["page"], 1)
        with self.assertRaisesRegex(ValueError, "extraction parity failed"):
            build_policy_plan(self.library, package, self.base / "n", lambda _: (["Legacy Metrics Report Average days Days 41 37 90 11 2 1"], "second"))

    def test_a_cmmc_document_is_filed_with_the_cmmc_rule_and_reaches_policy_watch(self) -> None:
        pages = [["Department of War", "Chief Information Officer", "CMMC Assessment Guide", "Level 2", "Version 2.13 | September 2024"],
                 ["Introduction", "This guide supports the conduct of CMMC Level 2 assessments by certified assessors."]]
        package = self.package(pages, "dodcio-cmmc", "https://dodcio.defense.gov/Portals/0/Documents/CMMC/AssessmentGuideL2v2.pdf",
                               None, "AssessmentGuideL2v2.pdf", publisher_claim="CMMC Level 2 Assessment Guide")
        self.plan(package, pages, "cmmc")
        record = read_json(self.base / "cmmc/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["domain"], record["authority_tier"]), ("cmmc", "information_and_cybersecurity", 4))
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/INFORMATION_AND_CYBERSECURITY/CMMC/"))
        added = {"changes": [{"document_id": record["document_id"], "kind": "added", "before": None, "after": {"collection_id": "cmmc"}}]}
        self.assertTrue(relevant_to("fsotools-policy-watch", added))

    # Policy Watch R39 (owner, 2026-12-04): contractor cybersecurity, CUI, acquisition and insider threat sources
    def test_a_cybersecurity_issuance_from_its_own_source_is_filed_with_the_other_issuances(self) -> None:
        listing = {"number": "DoDI 8510.01", "subject": "Risk Management Framework for DoD Systems", "issued": "2022-07-19",
                   "change": None, "change_date": None, "url": "https://www.esd.whs.mil/Portals/54/x/851001p.pdf?ver=A"}
        pages = [["Department of Defense", "INSTRUCTION", "NUMBER 8510.01", "RISK MANAGEMENT FRAMEWORK FOR DOD SYSTEMS",
                  "Effective: July 19, 2022"], ["TABLE OF CONTENTS"]]
        self.plan(self.package(pages, "dod-issuances-dodi-cyber", listing["url"], listing, "851001p.pdf"), pages, "rmf")
        record = read_json(self.base / "rmf/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["authority_tier"]), ("dodi", 2))
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/AUTHORITIES/DODI/DODI 8510.01"))

    def test_an_executive_order_from_the_federal_register_is_filed_with_the_orders(self) -> None:
        listing = {"document_number": "2026-24001", "title": "Strengthening the Cybersecurity of the Defense Industrial Base",
                   "type": "Presidential Document", "publication_date": "2026-12-01", "agencies": ["Executive Office of the President"],
                   "query": "Executive orders: cybersecurity", "url": "https://www.govinfo.gov/content/pkg/FR-2026-12-01/pdf/2026-24001.pdf"}
        pages = [["Federal Register / Vol. 91, No. 230 / Tuesday, December 1, 2026 / Presidential Documents", "Executive Order 14999"],
                 ["[FR Doc. 2026-24001 Filed 11-27-26; 8:45 am]"]]
        summary = self.plan(self.package(pages, "federal-register-executive-orders", listing["url"], listing, "2026-24001.pdf"), pages, "eo")
        record = read_json(self.base / "eo/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["authority_tier"]), ("executive_orders", 2))
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/AUTHORITIES/EXECUTIVE_ORDERS/FR 2026-24001"))
        self.assertIsNone(summary["supersession_proposals"])
        self.assertEqual(classify_authority(record, {})[1], "government_direction_not_automatically_contractor_binding")

    def test_every_filing_rule_reaches_policy_watch_with_a_known_authority_role(self) -> None:
        for source, rule in TAXONOMY.items():
            change = {"changes": [{"document_id": "d", "kind": "added", "before": None, "after": {"collection_id": rule["collection_id"]}}]}
            self.assertTrue(relevant_to("fsotools-policy-watch", change), source)
            role, _ = classify_authority({"collection_id": rule["collection_id"], "current_status": "current_or_verify"}, {})
            self.assertNotEqual(role, "unclassified_role", source)
            self.assertIn(rule["authority_tier"], (1, 2, 3, 4, 6, 7), source)
        self.assertEqual(TAXONOMY["dpc-cyber-safeguarding"]["collection_id"], "dfars_guidance", "FAQs about a clause are not the clause")

    # Every source the Librarian scans for Policy watch can be filed (2026-12-05): the forms watch and three
    # Federal Register sources had no rule, so their first new document would have stopped at "no filing rule".
    def test_every_source_a_policy_watch_job_scans_has_a_filing_rule(self) -> None:
        """The eCFR sources are left out: they detect amendments only, and the Federal Register rule carrying
        an amendment's text is what is released (dcsa-librarian config/source_registry.json)."""
        schedule = read_json(workspace_root() / "dcsa-librarian/config/schedule.json")
        scanned = {(job["id"], source) for job in schedule["jobs"] if job["id"].startswith("policy-watch-")
                   for source in job.get("sources", []) if not source.startswith("ecfr-")}
        self.assertTrue({"policy-watch-forms", "policy-watch-nisp"} <= {job for job, _ in scanned}, "the schedule was not read")
        for job, source in sorted(scanned):
            with self.subTest(job=job, source=source):
                self.assertIn(source, TAXONOMY, f"{job} scans {source}, which has no filing rule")

    def test_a_rule_behind_a_followed_regulation_is_filed_as_a_federal_register_copy(self) -> None:
        for source in ("federal-register-security-parts", "federal-register-acquisition", "federal-register-export"):
            self.assertEqual(TAXONOMY[source], TAXONOMY["federal-register-api"], source)
        listing = {"document_number": "2026-23010", "title": "Industrial Personnel Security Clearance Program", "type": "Proposed Rule",
                   "publication_date": "2026-11-20", "agencies": ["Defense Department"], "query": "Rules amending 32 CFR Part 155",
                   "url": "https://www.govinfo.gov/content/pkg/FR-2026-11-20/pdf/2026-23010.pdf"}
        pages = [["Federal Register / Vol. 91, No. 223 / Friday, November 20, 2026 / Proposed Rules", "32 CFR Part 155"],
                 ["[FR Doc. 2026-23010 Filed 11-19-26; 8:45 am]"]]
        self.plan(self.package(pages, "federal-register-security-parts", listing["url"], listing, "2026-23010.pdf"), pages, "fr155")
        record = read_json(self.base / "fr155/plan.json")["items"][0]["record"]
        self.assertEqual((record["collection_id"], record["authority_tier"], record["document_type"]), ("federal_register", 6, "Proposed Rule"))
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/AUTHORITIES/FEDERAL_REGISTER/FR 2026-23010 Industrial"))

    def test_a_dod_form_is_checked_by_number_title_and_edition_and_filed_with_the_held_forms(self) -> None:
        listing = {"number": "DD254", "form": "DD 254", "title": "Contract Security Classification Specification", "edition": "4/1/2026",
                   "edition_date": "2026-04-01", "controlled": False, "page": "https://www.esd.whs.mil/Directives/forms/dd0001_0499/",
                   "url": "https://www.esd.whs.mil/Portals/54/Documents/DD/forms/dd/dd0254.pdf"}
        pages = [["DEPARTMENT OF DEFENSE", "CONTRACT SECURITY CLASSIFICATION SPECIFICATION", "1. CLEARANCE AND SAFEGUARDING"],
                 ["DD FORM 254, APR 2026", "PREVIOUS EDITION IS OBSOLETE."]]
        summary = self.plan(self.package(pages, "dod-forms-dd0001-0499", listing["url"], listing, "dd0254.pdf"), pages, "dd254")
        item = read_json(self.base / "dd254/plan.json")["items"][0]
        record = item["record"]
        self.assertEqual(record["title"], "DD 254 Contract Security Classification Specification 2026-04")
        self.assertEqual((record["collection_id"], record["domain"], record["authority_tier"], record["official_number"]),
                         ("forms", "industrial_security", 3, "DD 254"))
        self.assertTrue(record["human_source_path"].startswith("HUMAN_READABLE_DIRECTORY/INDUSTRIAL_SECURITY/FORMS/DD 254 "))
        self.assertIn("with the listing's edition 2026-04", item["review"]["identity"])
        self.assertIsNone(summary["supersession_proposals"])
        added = {"changes": [{"document_id": record["document_id"], "kind": "added", "before": None, "after": {"collection_id": "forms"}}]}
        self.assertTrue(relevant_to("fsotools-policy-watch", added))
        self.assertEqual(classify_authority(record, {})[0], "official_operational_guidance")
        # DD 441's row with DD 441-1's file: a suffix is a form of its own
        appendage = [["APPENDAGE TO DEPARTMENT OF DEFENSE SECURITY AGREEMENT"], ["DD FORM 441-1, MARCH 2020"]]
        dd441 = dict(listing, number="DD441", form="DD 441", title="DoD Security Agreement", edition="3/1/2020", edition_date="2020-03-01")
        with self.assertRaisesRegex(ValueError, "do not state form DD 441$"):
            self.plan(self.package(appendage, "dod-forms-dd0001-0499", listing["url"], dd441, "a.pdf"), appendage, "a")
        older = [pages[0], ["DD FORM 254, APR 2018"]]
        with self.assertRaisesRegex(ValueError, "edition 4/1/2026 but pages 1-3 print form DD 254 with 2018-04"):
            self.plan(self.package(older, "dod-forms-dd0001-0499", listing["url"], listing, "b.pdf"), older, "b")
        with self.assertRaisesRegex(ValueError, "'Obsolete' is not a date"):
            self.plan(self.package(pages, "dod-forms-dd0001-0499", listing["url"], dict(listing, edition="Obsolete", edition_date=None), "c.pdf"),
                      pages, "c")
        for folder in ("a", "b", "c"):
            self.assertFalse((self.base / folder / "plan.json").exists())

    def test_standard_forms_are_filed_where_the_library_keeps_them(self) -> None:
        cases = [  # (source, listing, pages, expected title, collection, tier)
            ("gsa-forms-library", {"number": "SF312", "form": "SF 312", "title": "Classified Information Nondisclosure Agreement",
                                   "edition": "12/2023", "edition_date": "2023-12", "url": "https://www.gsa.gov/system/files/SF312-23a.pdf"},
             [["CLASSIFIED INFORMATION NONDISCLOSURE AGREEMENT", "AN AGREEMENT BETWEEN AND THE UNITED STATES"],
              ["STANDARD FORM 312 (REV. 12/2023)", "Prescribed by ODNI"]],
             "SF 312 Classified Information Nondisclosure Agreement 2023-12", "forms", 3),
            ("gsa-forms-library", {"number": "SF701", "form": "SF 701", "title": "Activity Security Checklist", "edition": "8/1985",
                                   "edition_date": "1985-08", "url": "https://www.gsa.gov/system/files/SF701-85.pdf"},
             [["ACTIVITY SECURITY CHECKLIST", "STANDARD FORM 701 (8-85)"]], "SF 701 Activity Security Checklist 1985-08", "forms", 3),
            # OPM's table gives no revision: the one edition the form prints names it
            ("opm-standard-forms", {"number": "SF 86", "form": "SF 86", "title": "Questionnaire for National Security Positions",
                                    "page": None, "url": "https://www.opm.gov/forms/pdf_fill/sf86.pdf"},
             [["Standard Form 86", "Revised November 2016", "U.S. Office of Personnel Management",
               "QUESTIONNAIRE FOR NATIONAL SECURITY POSITIONS"], ["Section 1 - Full Name"]],
             "SF 86 Questionnaire for National Security Positions 2016-11", "personnel_vetting_forms", 4),
        ]
        for number, (source, listing, pages, title, collection, tier) in enumerate(cases):
            with self.subTest(form=listing["form"]):
                self.plan(self.package(pages, source, listing["url"], listing, f"form{number}.pdf"), pages, f"form{number}")
                record = read_json(self.base / f"form{number}/plan.json")["items"][0]["record"]
                self.assertEqual((record["title"], record["collection_id"], record["authority_tier"]), (title, collection, tier))
                self.assertTrue(record["human_source_path"].startswith(f"HUMAN_READABLE_DIRECTORY/{TAXONOMY[source]['folder']}/{title}"))
        self.assertEqual(TAXONOMY["opm-standard-forms"]["folder"], "PERSONNEL_VETTING/FORMS")

    def test_a_supersession_is_applied_only_after_the_new_edition_is_published(self) -> None:
        package = self.package(PSP_PAGES, "dod-issuances-dodi", PSP_LISTING["url"], PSP_LISTING, "520002p.pdf")
        summary = self.plan(package, PSP_PAGES)
        decisions = self.base / "metadata_decisions.json"
        decisions.write_text(json.dumps({"schema_version": "1.0", "decisions": [{"source_document_id": "other", "robot_text_path": "x",
                             "decision": "historical", "note": "Ünchanged"}]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        before = decisions.read_text(encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "publish .* first"):
            apply_supersession(decisions, Path(summary["supersession_proposals"]), self.library)
        self.assertEqual(before, decisions.read_text(encoding="utf-8"))
        record = read_json(self.base / "plan/plan.json")["items"][0]["record"]
        self.add_record(record)  # as the intake release would have published it
        result = apply_supersession(decisions, Path(summary["supersession_proposals"]), self.library)
        self.assertEqual(result["added"], ["dcsa-dodi-dodi-5200-02-personnel-security"])
        text = decisions.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(before[: before.index("\n  ]")]), "existing decisions are kept as they were written")
        self.assertIn("Ünchanged", text)
        with self.assertRaisesRegex(ValueError, "already has a metadata decision"):
            apply_supersession(decisions, Path(summary["supersession_proposals"]), self.library)


class PolicyWatchConsumerTests(unittest.TestCase):
    def test_the_consumer_exists_and_old_events_are_not_offered_to_it(self) -> None:
        self.assertIn("fsotools-policy-watch", CONSUMERS)
        old = {"event_id": "voi-rename-20261114", "changes_sha256": "a" * 64, "consumers": ["dcsa-compare", "fso-guidance-watch"]}
        self.assertNotIn("fsotools-policy-watch", event_consumers(old))
        self.assertTrue(same_event(old, {**old, "consumers": list(CONSUMERS)}), "a consumer added since is not a conflict")
        self.assertFalse(same_event(old, {**old, "changes_sha256": "b" * 64, "consumers": list(CONSUMERS)}))
        self.assertFalse(same_event({**old, "consumers": ["somebody-else"]}, old))

    def test_only_releases_touching_watched_collections_are_relevant(self) -> None:
        doha = {"changes": [{"document_id": "d", "kind": "added", "before": None, "after": {"collection_id": "doha_decisions"}}]}
        dodi = {"changes": [{"document_id": "i", "kind": "changed", "before": {"collection_id": "dodi"}, "after": {"collection_id": "dodi"}}]}
        self.assertFalse(relevant_to("fsotools-policy-watch", doha))
        self.assertTrue(relevant_to("fsotools-policy-watch", dodi))
        self.assertTrue(relevant_to("fso-guidance-watch", doha), "consumers without a filter receive every release")

    def test_reports_and_memos_can_never_be_cited_as_contractor_obligations(self) -> None:
        for collection in ("oversight_reports", "isoo_nisppac", "federal_register", "opm_memos", "omb_memos", "dib_cybersecurity"):
            role, binding = classify_authority({"collection_id": collection, "current_status": "current_or_verify"}, {})
            self.assertEqual(role, "training_or_context", collection)
            self.assertNotIn("binding_with", binding)
        self.assertEqual(classify_authority({"collection_id": "isoo", "current_status": "current"}, {})[0], "official_operational_guidance")


if __name__ == "__main__":
    unittest.main()
