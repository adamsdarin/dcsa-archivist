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
from dcsa_custodian.policy_intake import TAXONOMY, apply_supersession, build_policy_plan
import test_custodian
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
