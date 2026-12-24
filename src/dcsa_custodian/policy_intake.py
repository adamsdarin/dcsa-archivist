"""A Librarian quarantine package from a Policy Watch source becomes a reviewed intake plan.

Added 2026-11-18 for Policy Watch (fsotools-website docs/policy-watch/REQUIREMENTS.md
R12-R13). Works like voi-intake-plan, whose extractor, parity check and safety rules it
reuses: it reads the package and, read-only, the library manifest, and writes only the
new plan folder (a copy of the package and its source, the robot text, an extraction
report, `plan.json` for `build-candidate --intake-plan`, and, when the new document
replaces a held edition, `supersession-proposals.json`). Nothing here writes the library.

Where the document goes is decided by the Librarian source that found it (TAXONOMY), not
by a guess. What the document is, is read from its own pages and checked against what the
publisher's listing said (the package's `listing_row` or `publisher_claim`); any
disagreement stops the command, and so does anything this command cannot check (a scan
with no text, a memo published as a web page). Those need a reviewer's plan
(docs/INTAKE-AND-EVENTS.md).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .common import iter_jsonl, norm, read_json, sha256_file, utc_now, write_json
from .naming import check_collection_name
from .release_contract import bounded_path
from .voi_intake import EXTRACTOR, MIN_PAGE_AGREEMENT, PYPDF_VERSION, _words, extract_pages, parity

PLAN_NAME = "plan.json"
REPORT_NAME = "extraction-report.json"
PROPOSALS_NAME = "supersession-proposals.json"

# Librarian source id -> where its documents are filed. Kinds decide the identity check.
TAXONOMY: dict[str, dict[str, Any]] = {
    **{f"dod-issuances-{slug}": {"kind": "dod_issuance", "collection_id": "dodi", "domain": "authorities", "authority_tier": 2,
                                 "folder": "AUTHORITIES/DODI"} for slug in ("dodd", "dodi", "dodm", "dtm")},
    "odni-icd-policies": {"kind": "policy_document", "collection_id": "icd", "domain": "authorities", "authority_tier": 2,
                          "folder": "INDUSTRIAL_SECURITY/ADJACENT_AGENCY_POLICIES/ODNI"},
    "odni-secea-personnel-vetting-policy": {"kind": "policy_document", "collection_id": "sead", "domain": "personnel_vetting", "authority_tier": 2,
                                            "folder": "PERSONNEL_VETTING/SECURITY_EXECUTIVE_AGENT_DIRECTIVES_SEAD"},
    "odni-ncsc-resources": {"kind": "policy_document", "collection_id": "ncsc_resources", "domain": "insider_threat", "authority_tier": 6,
                            "folder": "INSIDER_THREAT/NCSC"},
    "dcsa-niss-isls": {"kind": "policy_document", "collection_id": "isl_current", "domain": "industrial_security", "authority_tier": 3,
                       "folder": "INDUSTRIAL_SECURITY/INDUSTRIAL_SECURITY_LETTERS_ISL/CURRENT"},
    # The rest of DCSA's NISP Resources page (owner, 2026-12-13): job aids, forms, handbooks, NAO
    # guidance and memos DCSA posts there. The Librarian leaves the ISLs on that page to
    # dcsa-niss-isls, so nothing here is filed as an ISL. Operational guidance from the CSA.
    "dcsa-nisp-resources": {"kind": "policy_document", "collection_id": "nisp_tools", "domain": "industrial_security", "authority_tier": 4,
                            "folder": "INDUSTRIAL_SECURITY/TOOLS/NISP_TOOLS_AND_RESOURCES"},
    "dcsa-ncso": {"kind": "policy_document", "collection_id": "nisp_cybersecurity", "domain": "information_and_cybersecurity", "authority_tier": 4,
                  "folder": "INFORMATION_AND_CYBERSECURITY/NISP_CYBERSECURITY"},
    "dcsa-personnel-vetting": {"kind": "policy_document", "collection_id": "personnel_vetting_guidance", "domain": "personnel_vetting", "authority_tier": 4,
                               "folder": "PERSONNEL_VETTING/DCSA_PERSONNEL_VETTING"},
    "isoo-notices": {"kind": "policy_document", "collection_id": "isoo", "domain": "authorities", "authority_tier": 3,
                     "folder": "AUTHORITIES/ISOO_NOTICES"},
    "isoo-nisppac": {"kind": "policy_document", "collection_id": "isoo_nisppac", "domain": "industrial_security", "authority_tier": 7,
                     "folder": "INDUSTRIAL_SECURITY/NISPPAC"},
    "tw2-performance": {"kind": "policy_document", "collection_id": "trusted_workforce_2_0", "domain": "personnel_vetting", "authority_tier": 4,
                        "folder": "PERSONNEL_VETTING/TRUSTED_WORKFORCE_2.0"},
    "opm-chcoc-memos": {"kind": "policy_document", "collection_id": "opm_memos", "domain": "personnel_vetting", "authority_tier": 6,
                        "folder": "PERSONNEL_VETTING/OPM_MEMOS"},
    # DoD CIO CMMC program pages (Policy Watch CMMC watch, owner 2026-12-04): memos, guides, FAQs,
    # filed with the CMMC rule already in the library. Program guidance, not the rule: tier 4.
    "dodcio-cmmc": {"kind": "policy_document", "collection_id": "cmmc", "domain": "information_and_cybersecurity", "authority_tier": 4,
                    "folder": "INFORMATION_AND_CYBERSECURITY/CMMC"},
    "federal-register-api": {"kind": "federal_register", "collection_id": "federal_register", "domain": "authorities", "authority_tier": 6,
                             "folder": "AUTHORITIES/FEDERAL_REGISTER"},
    # Policy Watch R39 (owner, 2026-12-04, "add all of them"): contractor cybersecurity, CUI,
    # acquisition and insider threat sources. Existing collections where the library has one.
    **{f"dod-issuances-{slug}-cyber": {"kind": "dod_issuance", "collection_id": "dodi", "domain": "authorities", "authority_tier": 2,
                                       "folder": "AUTHORITIES/DODI"} for slug in ("dodd", "dodi", "dodm")},
    # DFARS class deviations (signed memos): government issuances that bind a contractor only
    # through a contract, filed with the DFARS documents already in the library.
    **{source: {"kind": "policy_document", "collection_id": "dfars", "domain": "information_and_cybersecurity", "authority_tier": 2,
                "folder": "AUTHORITIES/FAR_DFARS"} for source in ("dpcap-rfo-deviations", "dpcap-class-deviations")},
    # DPC's DFARS 252.204-7012 safeguarding page: FAQs and guidance about the clause, not the clause,
    # so a collection of its own (operational guidance), never read as a contract clause.
    "dpc-cyber-safeguarding": {"kind": "policy_document", "collection_id": "dfars_guidance", "domain": "information_and_cybersecurity",
                               "authority_tier": 4, "folder": "INFORMATION_AND_CYBERSECURITY/FAR_DFARS"},
    **{source: {"kind": "policy_document", "collection_id": "cui", "domain": "information_and_cybersecurity", "authority_tier": 3,
                "folder": "INFORMATION_AND_CYBERSECURITY/CUI"} for source in ("dodcui-policy-memoranda", "dodcui-whats-new")},
    # DCSA's CUI job aids and training pages: operational guidance from the CSA.
    **{source: {"kind": "policy_document", "collection_id": "cui", "domain": "information_and_cybersecurity", "authority_tier": 4,
                "folder": "INFORMATION_AND_CYBERSECURITY/CUI"} for source in ("dcsa-cui-resources", "dcsa-cui-policy-training")},
    # NSA's Evaluated Products Lists and Policy Manual 9-12 (media sanitization and destruction).
    "nsa-media-destruction-epl": {"kind": "policy_document", "collection_id": "information_security", "domain": "information_and_cybersecurity",
                                  "authority_tier": 4, "folder": "INFORMATION_AND_CYBERSECURITY/INFORMATION_SECURITY"},
    **{source: {"kind": "policy_document", "collection_id": "nist", "domain": "authorities", "authority_tier": 6,
                "folder": "AUTHORITIES/NIST"} for source in ("nist-sp800-171-family", "nist-sp800-88")},
    # DoD CIO library (FedRAMP equivalency, DIB and supply chain memos): a new collection beside CMMC.
    "dodcio-library": {"kind": "policy_document", "collection_id": "dod_cio", "domain": "information_and_cybersecurity", "authority_tier": 4,
                       "folder": "INFORMATION_AND_CYBERSECURITY/DOD_CIO"},
    **{f"cdse-job-aids-{slug}": {"kind": "policy_document", "collection_id": "cdse_resources", "domain": "training_and_awareness",
                                 "authority_tier": 6, "folder": "TRAINING_AND_AWARENESS"}
       for slug in ("industrial", "insider-threat", "cybersecurity", "counterintelligence", "information", "personnel-vetting",
                    "physical", "sap", "industrial-flyers")},
    # CDSE's toolkit pages and annual reports (owner, 2026-12-18): the same kind of material, filed with the job aids.
    **{source: {"kind": "policy_document", "collection_id": "cdse_resources", "domain": "training_and_awareness", "authority_tier": 6,
                "folder": "TRAINING_AND_AWARENESS"} for source in ("cdse-toolkits", "cdse-annual-reports")},
    # OMB memoranda direct executive agencies, not contractors: context, as OPM's memos are.
    "omb-memoranda": {"kind": "policy_document", "collection_id": "omb_memos", "domain": "authorities", "authority_tier": 6,
                      "folder": "AUTHORITIES/OMB_MEMOS"},
    "dc3-dcise": {"kind": "policy_document", "collection_id": "dib_cybersecurity", "domain": "information_and_cybersecurity", "authority_tier": 6,
                  "folder": "INFORMATION_AND_CYBERSECURITY/DIB_CYBERSECURITY"},
    **{source: {"kind": "federal_register", "collection_id": "federal_register", "domain": "authorities", "authority_tier": 6,
                "folder": "AUTHORITIES/FEDERAL_REGISTER"} for source in ("federal-register-far-overhaul", "federal-register-circia")},
    # Executive orders as the Federal Register prints them, filed with the orders already held.
    "federal-register-executive-orders": {"kind": "federal_register", "collection_id": "executive_orders", "domain": "authorities",
                                          "authority_tier": 2, "folder": "AUTHORITIES/EXECUTIVE_ORDERS"},
    # The rules behind the regulations Policy watch follows (owner, 2026-12-02): 32 CFR 155, 170 and 236,
    # 5 CFR 731, 732 and 1400, the FAR and DFARS, the ITAR and EAR. Copies, filed as federal-register-api's are.
    **{source: {"kind": "federal_register", "collection_id": "federal_register", "domain": "authorities", "authority_tier": 6,
                "folder": "AUTHORITIES/FEDERAL_REGISTER"}
       for source in ("federal-register-security-parts", "federal-register-acquisition", "federal-register-export")},
    # Forms watch (owner, 2026-12-01): where the library already keeps the forms it holds. DD forms and
    # GSA's Standard Forms beside DD 254, DD 441 and SF 312; OPM's SF 86 beside the SF 85, 85P and 86.
    **{source: {"kind": "form", "collection_id": "forms", "domain": "industrial_security", "authority_tier": 3,
                "folder": "INDUSTRIAL_SECURITY/FORMS"}
       for source in ("dod-forms-dd0001-0499", "dod-forms-dd1500-1999", "dod-forms-dd2000-2499", "dod-forms-dd2500-2999",
                      "dod-forms-dd3000-3499", "gsa-forms-library")},
    "opm-standard-forms": {"kind": "form", "collection_id": "personnel_vetting_forms", "domain": "personnel_vetting", "authority_tier": 4,
                           "folder": "PERSONNEL_VETTING/FORMS"},
    "gao-reports": {"kind": "oversight_report", "collection_id": "oversight_reports", "domain": "oversight", "authority_tier": 7,
                    "folder": "OVERSIGHT/GAO"},
    "dodig-reports": {"kind": "oversight_report", "collection_id": "oversight_reports", "domain": "oversight", "authority_tier": 7,
                      "folder": "OVERSIGHT/DOD_INSPECTOR_GENERAL"},
}
AUTHORITY_TEXT = {
    1: "controlling regulation", 2: "government issuance; scope-dependent, not automatically contractor binding",
    3: "official interpretation or notice; not independently binding", 4: "official operational guidance",
    6: "context; not independently binding", 7: "oversight or advisory context; it recommends, it never requires",
}
DOD_TYPES = {"I": ("DODI", "INSTRUCTION"), "D": ("DODD", "DIRECTIVE"), "M": ("DODM", "MANUAL"), "DTM": ("DTM", "MEMORANDUM")}
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
PRINTED_HYPHENS = str.maketrans(dict.fromkeys("‐‑‒–", "-"))
STOP = {"the","and", "for", "with", "from", "that", "this", "into", "under", "dod", "dow", "department", "guide", "version", "pdf"}
# A form number as the Librarian's listing gives it (form_key: "DD 254", "DD 441-1", "SF 85P", "DD 2962V2"),
# and the ways the forms print it: "DD FORM 254", "STANDARD FORM 312", "SF-86", "OPTIONAL FORM 89".
FORM_NUMBER = re.compile(r"(DD|SF|OF)\s*-?\s*0*(\d+)([A-Z0-9-]*)", re.IGNORECASE)
FORM_PRINTED = {"DD": r"DD[\s-]*(?:FORM[\s-]*)?", "SF": r"(?:SF|STANDARD[\s-]*FORM)[\s-]*", "OF": r"(?:OF|OPTIONAL[\s-]*FORM)[\s-]*"}
# The edition printed right after the number: "DD FORM 254, APR 2018", "STANDARD FORM 312 (REV. 12/2023)",
# "Standard Form 901 (11-18)", "Standard Form 86 Revised November 2016".
FORM_EDITION = (r"(?:\s*\(BACK\))?\s*[,(]?\s*(?:REV(?:ISED|\.)?\s*)?"
                r"(?:(?P<month>JAN|FEB|MAR|APR|MAY|JUNE?|JULY?|AUG|SEPT?|OCT|NOV|DEC)[A-Z]*\.?,?\s*(?P<year>\d{4})"
                r"|(?P<month_number>\d{1,2})\s*[/-]\s*(?P<short_year>\d{4}|\d{2}))\b")


def long_date(iso: str | None) -> str | None:
    if not iso:
        return None
    day = date.fromisoformat(iso)
    return f"{MONTH_NAMES[day.month - 1]} {day.day}, {day.year}"


def clean_name(text: str, limit: int = 110) -> str:
    """A filename-safe display name: letters, digits, spaces and . , & - only."""
    value = re.sub(r"[^A-Za-z0-9.,&\- ]+", " ", text)
    value = re.sub(r"\s+", " ", value).strip(" .,-")
    return value[:limit].rstrip(" .,-")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _significant(text: str) -> list[str]:
    return [word for word in re.findall(r"[a-z0-9]+", text.casefold()) if len(word) >= 4 and word not in STOP]


def _title_words(text: str) -> list[str]:
    """Every distinct word of a title, short ones included ("cui", "101"); single characters and stop words are not words to check."""
    return sorted({word for word in re.findall(r"[a-z0-9]+", text.casefold()) if len(word) >= 2 and word not in STOP})


def _printed_word(word: str, text: str) -> str | None:
    """How the text prints a title word: as itself, or as the same thing in another notation.

    Only two other notations count (Policy watch, 2026-12-24, "FY26-Q4 QPR"): a fiscal year printed with its
    century ("FY26", "FY2026"), and an acronym of three or more letters spelled out as consecutive capitalised
    words with exactly its initials ("QPR", "Quarterly Progress Report").
    """
    def whole(value: str) -> bool:
        return re.search(rf"(?<![a-z0-9]){re.escape(value)}(?![a-z0-9])", text.casefold()) is not None
    if whole(word):
        return word
    year = re.fullmatch(r"fy(\d{2})", word)
    if year and whole(f"fy20{year[1]}"):
        return f"FY20{year[1]}"
    if re.fullmatch(r"[a-z]{3,}", word):
        spelled = re.search(r"(?<![A-Za-z0-9])" + " ".join(rf"{letter.upper()}[a-z]{{2,}}" for letter in word) + r"(?![A-Za-z0-9])", text)
        if spelled:
            return spelled[0]
    return None


def split_glued_numbers(page: str, independent: str) -> tuple[str, list[dict[str, str]]]:
    """Put back the spaces the pinned extractor lost between a chart's values.

    pypdf can print a row of data labels as one run of digits ("1211...3740" for 1 2 1 1 ... 37 40). Such a run is
    split only where the independent extractor prints, side by side, separate numbers that spell exactly the same
    digits, in the same or the opposite order. Only spaces are added: no digit comes from the other extractor. A run
    it does not confirm, or could split in two ways, stays as it is and the parity check judges it.
    """
    numbers = [match[0] for match in re.finditer(r"\S+", independent)]
    changes: list[dict[str, str]] = []

    def split(match: re.Match[str]) -> str:
        run, found = match[0], set()
        if run in numbers:
            return run
        for order in (numbers, numbers[::-1]):
            for start in range(len(order)):
                joined, end = "", start
                while end < len(order) and order[end].isdigit() and len(joined) < len(run):
                    joined += order[end]
                    end += 1
                if joined == run and end - start >= 3:
                    found.add(" ".join(order[start:end]))
        if len(found) != 1:
            return run
        changes.append({"printed": run, "split": found.pop()})
        return changes[-1]["split"]
    return re.sub(r"(?<!\S)[0-9]{8,}(?!\S)", split, page), changes


def same_characters(page: str, independent: str) -> bool:
    """Whether the words two extractors disagree on are the same few characters, assembled differently.

    Text printed over other text (a "Page 1 of 2" footer across a cover's "PERFORMANCE", performance.gov
    2026-12-24) comes out interleaved from one extractor and whole from the other. That counts as agreement only
    when what is left over on each side is exactly the same letters and digits, at most 40 of them, and holds no
    number of two or more digits: a number put together wrongly is never excused here.
    """
    mine, theirs = _words(page), _words(independent)
    left, right = list((mine - theirs).elements()), list((theirs - mine).elements())
    if not left or any(word.isdigit() and len(word) > 1 for word in left + right):
        return False
    return sorted("".join(left)) == sorted("".join(right)) and len("".join(left)) <= 40


def _dod_identity(listing: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    number = str(listing.get("number") or "")
    text = flat(" ".join(pages[:2]))
    dtm = re.search(r"DTM[-\s]?(\d{2})-(\d{3})", number, re.IGNORECASE)
    core = re.search(r"(\d{4})\.(\d{2})", number)
    if dtm:
        letter, ident = "DTM", f"{dtm[1]}-{dtm[2]}"
        if not re.search(rf"DTM[-\s]?{dtm[1]}-{dtm[2]}", text, re.IGNORECASE):
            raise ValueError(f"pages 1-2 do not state {number}")
    elif core:
        kind = re.search(r"\bDo[DW]\s*([DIM])\b|\bDo[DW]([DIM])\b", number, re.IGNORECASE)
        letter = ((kind[1] or kind[2]) if kind else ("M" if re.search(r"-M\b", number) else "")).upper()
        if letter not in DOD_TYPES:
            raise ValueError(f"cannot tell the issuance type of {number!r}")
        ident = f"{core[1]}.{core[2]}"
        if ident not in text:
            raise ValueError(f"pages 1-2 do not state issuance number {ident} ({number})")
        if DOD_TYPES[letter][1] not in text.upper():
            raise ValueError(f"pages 1-2 do not say this is a DoD {DOD_TYPES[letter][1].title()} ({number})")
    else:
        raise ValueError(f"the listing number {number!r} is not a DoD issuance number")
    volume = re.search(r"(?:\bV|\bVol\.?|\bVolume)\s*(\d+)", number[(core.end() if core else 0):], re.IGNORECASE)
    if volume and not re.search(rf"\bVolume\s*{int(volume[1])}\b", text, re.IGNORECASE):
        raise ValueError(f"pages 1-2 do not state Volume {int(volume[1])} ({number})")
    change = re.search(r"(\d+)", str(listing.get("change") or ""))
    if change and not re.search(rf"\bChange\s*{int(change[1])}\b", text, re.IGNORECASE):
        raise ValueError(f"the listing says {listing.get('change')} but pages 1-2 do not state Change {int(change[1])}")
    dated = listing.get("change_date") or listing.get("issued")
    if not dated:
        raise ValueError(f"the listing gives no date for {number}; the date is never guessed")
    if long_date(dated) not in text:
        raise ValueError(f"the listing date {dated} ({long_date(dated)}) is not stated on pages 1-2 of {number}")
    prefix = DOD_TYPES[letter][0]
    base = f"{prefix} {ident}" + (f" Volume {int(volume[1])}" if volume else "")
    subject = clean_name(str(listing.get("subject") or ""), 90)
    return {"stem": clean_name(f"{base} {subject} {dated}", 150), "family": base, "effective_date": dated,
            "official_number": number,
            "evidence": [f"pages 1-2 state {DOD_TYPES[letter][1].title()} {ident}" + (f", Volume {int(volume[1])}" if volume else ""),
                         *([f"pages 1-2 state Change {int(change[1])}"] if change else []),
                         f"pages 1-2 state the listing date {long_date(dated)}",
                         f"listing row: {number}, issued {listing.get('issued')}, {listing.get('change') or 'no change'}"
                         f"{', ' + str(listing.get('change_date')) if listing.get('change_date') else ''}"]}


def _federal_register_identity(listing: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    number = str(listing.get("document_number") or "")
    # govinfo prints the number with an en dash where the listing has a hyphen.
    if not number or number not in flat(" ".join(pages)).translate(PRINTED_HYPHENS):
        raise ValueError(f"the document never states Federal Register document number {number!r}")
    published = listing.get("publication_date")
    if not published or long_date(published) not in flat(pages[0]):
        raise ValueError(f"page 1 does not carry the publication date {published} the listing states")
    kind = str(listing.get("type") or "Document")
    title = clean_name(str(listing.get("title") or ""), 90)
    return {"stem": clean_name(f"FR {number} {title} {published}", 150), "effective_date": published, "document_type": kind,
            "evidence": [f"the text states FR document number {number}", f"page 1 header states {long_date(published)}",
                         f"listing: {kind}, {listing.get('agencies')}, query {listing.get('query')!r}"]}


def _form_editions(text: str, printed: str) -> set[str]:
    """Every edition (YYYY-MM) the text prints right after the form number."""
    editions = set()
    for match in re.finditer(printed + FORM_EDITION, text, re.IGNORECASE):
        if match["month"]:
            month, year = [name[:3].casefold() for name in MONTH_NAMES].index(match["month"][:3].casefold()) + 1, int(match["year"])
        else:
            month, year = int(match["month_number"]), int(match["short_year"])
            if year < 100:  # "(8-85)", "(11-18)": the century is the one that does not put the edition in the future
                year += 2000 if 2000 + year <= date.today().year + 1 else 1900
        if 1 <= month <= 12:
            editions.add(f"{year:04d}-{month:02d}")
    return editions


def _form_identity(listing: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    """A form must print the listed form number, most of the listed title's words, and the listed edition.

    The edition is read where forms print it, beside the number; a listing that gives none (OPM)
    takes the one edition the form prints, and a form that prints none is named without one.
    """
    form = flat(str(listing.get("form") or listing.get("number") or ""))
    parts = FORM_NUMBER.fullmatch(form)
    if not parts:
        raise ValueError(f"the listing's form number {form!r} is not a DD, SF or OF number")
    prefix, suffix = parts[1].upper(), parts[3].upper()
    form = f"{prefix} {int(parts[2])}{suffix}"
    printed = rf"\b{FORM_PRINTED[prefix]}0*{int(parts[2])}{re.escape(suffix)}(?!-?[A-Za-z0-9])"
    text = flat(" ".join(pages[:3]))
    if not re.search(printed, text, re.IGNORECASE):
        raise ValueError(f"pages 1-3 do not state form {form}")
    title = flat(str(listing.get("title") or ""))
    words = sorted(set(_significant(title)))
    found = [word for word in words if word in text.casefold()]
    if words and len(found) / len(words) < 0.6:
        raise ValueError(f"only {len(found)} of {len(words)} words of the listing's title {title!r} appear on pages 1-3")
    editions = _form_editions(text, printed)
    if listing.get("edition") and not listing.get("edition_date"):
        raise ValueError(f"the listing's edition {listing['edition']!r} is not a date; write its plan by hand")
    if listing.get("edition_date"):
        edition = str(listing["edition_date"])[:7]
        if edition not in editions:
            raise ValueError(f"the listing gives edition {listing.get('edition') or edition} but pages 1-3 print form {form} with "
                             f"{', '.join(sorted(editions)) or 'no edition'}")
        read = f"pages 1-3 print form {form} with the listing's edition {edition}"
    elif len(editions) > 1:
        raise ValueError(f"pages 1-3 print form {form} with more than one edition ({', '.join(sorted(editions))}) and the listing gives none")
    else:
        edition = next(iter(editions), None)
        read = f"pages 1-3 print form {form} with edition {edition}; the listing gives none" if edition else \
               f"neither the listing nor pages 1-3 give an edition of form {form}"
    named = title if title.casefold().startswith(form.casefold()) else f"{form} {title}"
    return {"stem": clean_name(f"{named} {edition or ''}", 150), "official_number": form,
            "evidence": [f"pages 1-3 state form {form}", f"{len(found)} of {len(words)} words of the listing title appear on pages 1-3", read,
                         f"listing row: {listing.get('number')}, {title!r}, edition {listing.get('edition') or 'not given'}"]}


def _report_number(package: dict[str, Any]) -> str | None:
    name = Path(urlparse(str(package.get("resolved_source_uri") or "")).path).stem
    match = re.fullmatch(r"(gao-\d{2}-\d+)|(dodig-\d{4}-\d+)|(dod-?oig-\d{4}-\d+)", name, re.IGNORECASE)
    return match.group(0).upper() if match else None


def _claimed_identity(package: dict[str, Any], pages: list[str], number: str | None = None) -> dict[str, Any]:
    """Generic: an identifier the claim names must be in the text, or most of its words must be."""
    claim = flat(str((package.get("listing_row") or {}).get("title") or package.get("publisher_claim") or ""))
    text = flat(" ".join(pages[:3]))
    evidence = []
    identifiers = [number] if number else []
    identifiers += [flat(m.group(0)) for m in re.finditer(r"\b(?:ICD|ICS|ICPG|SEAD|ISL|EO)\s*\d+(?:[.-]\d+)*|\b\d{4}-\d{2,3}\b", claim)]
    for identifier in identifiers:
        if not re.search(re.escape(identifier).replace(r"\ ", r"[\s-]*"), text, re.IGNORECASE):
            raise ValueError(f"the listing names {identifier} but pages 1-3 do not")
        evidence.append(f"pages 1-3 state {identifier}")
    words = sorted(set(_significant(claim)))
    found = [word for word in words if word in text.casefold()]
    if not identifiers and len(words) < 3:
        # A title of short words ("DCSA CUI 101": an acronym and a number, owner 2026-12-21) has too few long
        # words for the share test below, so it is held to a stricter one: at least three distinct words,
        # every one of them printed on pages 1-3 as a word of its own, not inside another.
        short = _title_words(claim)
        if len(short) < 3:
            raise ValueError(f"the listing's title {claim!r} is too short to check against the document; write its plan by hand")
        printed = {word: _printed_word(word, text) for word in short}
        missing = [word for word in short if printed[word] is None]
        if missing:
            raise ValueError(f"pages 1-3 do not print {', '.join(missing)} of the listing's short title {claim!r}")
        evidence.append(f"every word of the short listing title ({', '.join(short)}) is printed as a word on pages 1-3")
        evidence += [f"{word!r} of the title is printed as {form!r}" for word, form in printed.items() if form != word]
    elif not identifiers:
        if len(found) / len(words) < 0.6:
            raise ValueError(f"only {len(found)} of {len(words)} words of the listing's title {claim!r} appear on pages 1-3")
    evidence.append(f"{len(found)} of {len(words)} words of the listing title appear on pages 1-3")
    stem = clean_name(f"{number} {claim}" if number and number.casefold() not in claim.casefold() else claim, 150)
    if not stem:
        raise ValueError("the listing gives no title to name the document by")
    return {"stem": stem, "evidence": [*evidence, f"publisher's title: {claim!r}"]}


def identify(kind: str, package: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    listing = package.get("listing_row") or {}
    if kind == "dod_issuance":
        if not listing:
            raise ValueError("a DoD issuance package needs the Librarian's listing_row (number, dates)")
        return _dod_identity(listing, pages)
    if kind == "federal_register":
        if not listing:
            raise ValueError("a Federal Register package needs the Librarian's listing_row")
        return _federal_register_identity(listing, pages)
    if kind == "form":
        if not listing:
            raise ValueError("a form package needs the Librarian's listing_row (form number, title, edition)")
        return _form_identity(listing, pages)
    if kind == "oversight_report":
        number = _report_number(package)
        if not number:
            raise ValueError("the report's file name carries no GAO or Inspector General report number")
        return _claimed_identity(package, pages, number)
    return _claimed_identity(package, pages)


def robot_text(pages: list[str], stem: str, folder: str, source_sha256: str, tier: int, collection: str,
               splits: list[dict[str, Any]] | None = None) -> str:
    """The library's page-locator convention (a form feed, then `===== SOURCE PAGE n =====`)."""
    body = ["MACHINE-READABLE TEXT COPY", f"Source PDF: {stem}.pdf", f"Source path: HUMAN_READABLE_DIRECTORY/{folder}/{stem}.pdf",
            f"Source SHA-256: {source_sha256}",
            f"Method: embedded PDF text extraction using pypdf {PYPDF_VERSION} (pinned); the same source bytes always give this same text.",
            "Use: search, retrieval, and analysis aid. Consult the source PDF for authoritative visual formatting and any extraction ambiguity.",
            f"Source page count: {len(pages)}",
            f"Authority: Tier {tier} {collection}; {AUTHORITY_TEXT.get(tier, 'see the manifest')}.", ""]
    if splits:
        listed = ", ".join(str(number) for number in sorted({change["page"] for change in splits}))
        body.insert(5, f"Spacing: on page {listed} the extraction ran a chart's numbers together; spaces were put back between them "
                       "where a second extractor printed the same digits as separate numbers. No digit was changed.")
    for number, text in enumerate(pages, 1):
        body.extend(["\f", f"===== SOURCE PAGE {number} =====", "", text, ""])
    return "\n".join(body).rstrip() + "\n"


def supersession_proposals(held: list[dict[str, Any]], record: dict[str, Any], identity: dict[str, Any], package: dict[str, Any]) -> list[dict[str, Any]]:
    """Metadata decisions marking the held editions of the same issuance superseded (R13).

    Only for DoD issuances, only for editions of the same number, type and volume that
    are not already superseded or historical and are dated before the new one.
    """
    family = identity.get("family")
    if not family:
        return []
    new_date = identity["effective_date"]
    listing = package.get("listing_row") or {}
    proposals = []
    for row in held:
        if row.get("collection_id") != record["collection_id"] or str(row.get("current_status")).lower() in {"superseded", "historical", "rescinded"}:
            continue
        title = str(row.get("title") or "")
        if not title.upper().startswith(family.upper() + " "):
            continue
        dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", title) or ([str(row["effective_date"])] if row.get("effective_date") else [])
        if not dates or max(dates) >= new_date:
            continue
        proposals.append({
            "source_document_id": row["document_id"], "robot_text_path": row["robot_text_path"], "decision": "superseded",
            "verified_utc": utc_now(), "verified_by": "dcsa-archivist policy-intake-plan (automated evidence checks)",
            "evidence": [{"url": str(listing.get("url") or package["resolved_source_uri"]),
                          "observation": f"The DoD Directives Division listing gives {listing.get('number')} as issued {listing.get('issued')}"
                                         f"{', ' + str(listing.get('change')) + ' ' + str(listing.get('change_date')) if listing.get('change') else ''}; "
                                         f"the held record is the edition dated {max(dates)}."}],
            "note": f"Superseded by {record['document_id']} ({record['title']}), added from the official listing; retain for historical comparison.",
        })
    return proposals


def held_file_with_bytes(library_root: Path, held: list[dict[str, Any]], sha256: str, size: int) -> str | None:
    """The held record whose file is these bytes, for records whose catalog row states no hash.

    Most rows carry no `source_sha256`, so the catalog alone cannot answer this (2026-12-24:
    a job aid already held was added a second time). Only files of the same size are read.
    """
    for row in held:
        if row.get("source_sha256") or not row.get("human_source_path"):
            continue
        path = library_root / norm(row["human_source_path"])
        try:
            if path.stat().st_size != size:
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue  # a row without its file is the audit's finding, not a match
        if sha256_file(path) == sha256:
            return str(row.get("document_id"))
    return None


def build_policy_plan(library_root: Path, package_path: Path, out: Path, independent: Callable[[Path], tuple[list[str], str]],
                      reviewed_by: str | None = None) -> dict[str, Any]:
    library_root, package_path, out = library_root.resolve(), package_path.resolve(), out.resolve()
    if not package_path.name.endswith(".intake.json"):
        raise ValueError("--package is the Librarian's <source file>.intake.json")
    if out == library_root or out.is_relative_to(library_root):
        raise ValueError("the plan folder may not be inside the library; this command never writes the library")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise FileExistsError(f"plan folder already has content; choose a new one: {out}")
    package = read_json(package_path)
    if package.get("approval_state") != "quarantined_unreviewed":
        raise ValueError("expected quarantined Librarian package")
    for field in ("requested_source_uri", "resolved_source_uri"):
        if urlparse(str(package.get(field, ""))).scheme != "https":
            raise ValueError(f"missing HTTPS provenance: {field}")
    if not package.get("retrieved_at") or not package.get("mime_type"):
        raise ValueError("missing retrieval provenance")
    source_id = package.get("source_id")
    taxonomy = TAXONOMY.get(str(source_id))
    if taxonomy is None:
        raise ValueError(f"no filing rule for Librarian source {source_id!r}; known: {', '.join(sorted(TAXONOMY))}")
    source = bounded_path(package_path.parent, package["source_filename"], "")
    source_sha256 = sha256_file(source)
    if source_sha256 != package["source_sha256"] or source.stat().st_size != package["source_bytes"]:
        raise ValueError("quarantined source hash/size mismatch")
    if "pdf" not in str(package.get("mime_type")).lower() and source.suffix.lower() != ".pdf":
        raise ValueError(f"{source.name} is {package.get('mime_type')}, not a PDF; a web-page memo needs a reviewer's plan (docs/INTAKE-AND-EVENTS.md)")

    pages, metadata = extract_pages(source)
    if not pages:
        raise ValueError("the source has no pages")
    empty = [number for number, text in enumerate(pages, 1) if not text.strip()]
    if empty:
        raise ValueError(f"pages with no embedded text need OCR and a reviewer's plan: {empty}")
    kind = taxonomy["kind"]
    identity = identify(kind, package, pages)
    stem, folder, collection, tier = identity["stem"], taxonomy["folder"], taxonomy["collection_id"], taxonomy["authority_tier"]
    if kind == "federal_register" and identity.get("document_type") == "Rule":
        tier = 3  # a final rule: the amendment's official text until it is codified
    record = {
        "document_id": f"dcsa-{collection}-{slug(stem)}"[:120].rstrip("-"), "title": stem, "collection_id": collection,
        "domain": taxonomy["domain"], "authority_tier": tier, "current_status": "current_or_verify",
        "human_source_path": f"HUMAN_READABLE_DIRECTORY/{folder}/{stem}.pdf",
        "robot_text_path": f"ROBOT_READABLE_DIRECTORY/TEXT/{folder}/{stem}.txt",
    }
    for key in ("effective_date", "official_number", "document_type"):
        if identity.get(key):
            record[key] = identity[key]
    check_collection_name(record)
    entry = read_json(library_root / "START_HERE_FOR_ROBOTS.json")
    held = [row for _, row in iter_jsonl(bounded_path(library_root, entry["documents"], "ROBOT_READABLE_DIRECTORY/MANIFESTS/"))]
    used = {norm(row.get(key)).casefold() for row in held for key in ("human_source_path", "robot_text_path")}
    if any(str(row.get("document_id")) == record["document_id"] for row in held):
        raise ValueError(f"the library already holds {record['document_id']}; intake adds new editions only")
    for key in ("human_source_path", "robot_text_path"):
        if record[key].casefold() in used or (library_root / record[key]).exists():
            raise ValueError(f"the library already has a file at {record[key]}")
    held_hashes = {str(row.get("source_sha256")) for row in held if row.get("source_sha256")}
    if source_sha256 in held_hashes:
        raise ValueError("the library already holds these exact bytes under another record")
    same_file = held_file_with_bytes(library_root, held, source_sha256, source.stat().st_size)
    if same_file:
        raise ValueError(f"the library already holds these exact bytes under another record: {same_file}")

    other_pages, banner = independent(source)
    splits: list[dict[str, Any]] = []
    if len(other_pages) == len(pages):
        for number, other in enumerate(other_pages, 1):
            pages[number - 1], changes = split_glued_numbers(pages[number - 1], other)
            splits += [{"page": number, **change} for change in changes]
    text = robot_text(pages, stem, folder, source_sha256, tier, collection, splits)
    check = parity(pages, text, other_pages)
    overprinted = [number for number in check["pages_below_minimum"] if same_characters(pages[number - 1], other_pages[number - 1])]
    if overprinted:
        check["pages_with_the_same_characters"] = overprinted
        check["pages_below_minimum"] = [number for number in check["pages_below_minimum"] if number not in overprinted]
        check["passed"] = check["sections_match_pages"] and check["page_counts_agree"] and not check["pages_below_minimum"]
    report = {"schema_version": "1.0", "source": source.name, "source_sha256": source_sha256, "source_bytes": source.stat().st_size,
              "source_id": source_id, "kind": kind, "extractor": EXTRACTOR, "python": sys.version.split()[0], "pages": len(pages),
              "page_characters": [len(page) for page in pages], "identity": identity, "pdf_metadata": metadata,
              "independent_extractor": banner, "numbers_split": splits, "parity": check, "robot_file": f"{stem}.txt"}
    out.mkdir(parents=True, exist_ok=True)
    robot = out / f"{stem}.txt"
    robot.write_bytes(text.encode("utf-8"))
    report.update(robot_sha256=sha256_file(robot), robot_bytes=robot.stat().st_size, generated_utc=utc_now())
    write_json(out / REPORT_NAME, report)
    if not check["passed"]:
        raise ValueError(f"extraction parity failed (pages below {MIN_PAGE_AGREEMENT:.0%} agreement: {check['pages_below_minimum']}; "
                         f"page counts agree: {check['page_counts_agree']}); no plan was written. See {out / REPORT_NAME}")
    shutil.copyfile(package_path, out / package_path.name)
    shutil.copyfile(source, out / source.name)
    if sha256_file(out / source.name) != source_sha256:
        raise ValueError("the staged copy of the source does not match the package")
    shares = [min(row["share_of_independent_words_present"], row["share_of_words_confirmed"]) for row in check["pages"]
              if row["page"] not in overprinted] or [1.0]
    review = {
        "reviewed_by": reviewed_by or "dcsa-archivist policy-intake-plan (automated evidence checks)", "reviewed_utc": utc_now(),
        "identity": f"Read from the quarantined document and checked against the publisher's listing: {'; '.join(identity['evidence'])}. "
                    f"PDF metadata title: {metadata.get('/Title', 'none')!r}.",
        "provenance": f"Librarian package from source {source_id} binds {package['resolved_source_uri']} (requested {package['requested_source_uri']}), "
                      f"retrieved {package['retrieved_at']}, {package['mime_type']}. The quarantined bytes were rehashed: SHA-256 {source_sha256}, "
                      f"{source.stat().st_size} bytes, equal to the package. This command did not open the publisher's page.",
        "extraction": f"{EXTRACTOR} on all {len(pages)} pages; characters per page {report['page_characters']}; no page without embedded text. "
                      f"Locators SOURCE PAGE 1-{len(pages)}. Robot text SHA-256 {report['robot_sha256']}, reproducible from the source bytes."
                      + (f" Spaces put back between numbers the extractor ran together (independent extractor's boundaries, same digits): {splits}." if splits else ""),
        "parity": f"Every SOURCE PAGE section equals its page's extraction ({len(pages)}/{len(pages)}). An independent extractor ({banner}) found "
                  f"the same page count and agrees on {min(shares):.1%} to {max(shares):.1%} of words per page, both directions (minimum "
                  f"{MIN_PAGE_AGREEMENT:.0%}). "
                  + (f"On page(s) {overprinted}, where text is printed over text, it is below that and the two print exactly the same characters. " if overprinted else "")
                  + "Automated checks only: tables and figures were not read against the rendered pages.",
        "taxonomy": f"Filed by the rule for Librarian source {source_id} (src/dcsa_custodian/policy_intake.py TAXONOMY): collection {collection}, "
                    f"domain {taxonomy['domain']}, authority tier {tier}. The document ID and both paths are unused in the library.",
        "lifecycle": "Recorded current_or_verify; no binding authority, rescission or supersession is inferred from the listing. "
                     + ("Held editions of the same issuance are proposed as superseded in supersession-proposals.json, applied only by "
                        "apply-supersession and a later release." if identity.get("family") else "No supersession is proposed."),
    }
    plan = {"schema_version": "1.0", "items": [{"package": package_path.name, "robot_file": robot.name, "robot_sha256": report["robot_sha256"],
                                                "record": record, "review": review}]}
    write_json(out / PLAN_NAME, plan)
    proposals = supersession_proposals(held, record, identity, package)
    if proposals:
        write_json(out / PROPOSALS_NAME, {"schema_version": "1.0", "new_document_id": record["document_id"], "decisions": proposals})
    return {"status": "plan_ready", "plan": str(out / PLAN_NAME), "report": str(out / REPORT_NAME), "document_id": record["document_id"],
            "title": stem, "collection_id": collection, "authority_tier": tier, "identity_evidence": identity["evidence"],
            "robot_sha256": report["robot_sha256"], "pages": len(pages),
            "supersession_proposals": str(out / PROPOSALS_NAME) if proposals else None,
            "next": f'release --release-id <id> --intake-plan "{out / PLAN_NAME}"'}


def apply_supersession(decisions_path: Path, proposals_path: Path, library_root: Path) -> dict[str, Any]:
    """Add a plan's supersession proposals to the metadata decisions file, after checking them.

    The new edition must already be published (so the decision never points at nothing),
    every superseded record must exist in the library with that robot text path, and no
    record may already carry a decision. Nothing is written unless every proposal passes.
    """
    proposals = read_json(proposals_path)
    entry = read_json(library_root / "START_HERE_FOR_ROBOTS.json")
    held = {str(row["document_id"]): row for _, row in iter_jsonl(bounded_path(library_root, entry["documents"], "ROBOT_READABLE_DIRECTORY/MANIFESTS/"))}
    if proposals.get("new_document_id") not in held:
        raise ValueError(f"publish {proposals.get('new_document_id')} first: a supersession may only point at a published edition")
    payload = read_json(decisions_path)
    existing = {(str(d["source_document_id"]), norm(d["robot_text_path"])) for d in payload["decisions"]}
    added = []
    for decision in proposals.get("decisions") or []:
        identity = (str(decision["source_document_id"]), norm(decision["robot_text_path"]))
        row = held.get(identity[0])
        if row is None or norm(row.get("robot_text_path")) != identity[1]:
            raise ValueError(f"{identity[0]} with {identity[1]} is not a library record")
        if identity in existing:
            raise ValueError(f"{identity[0]} already has a metadata decision; review it by hand")
        if decision.get("decision") != "superseded" or not decision.get("evidence"):
            raise ValueError(f"{identity[0]}: only evidenced superseded decisions are applied here")
        added.append(decision)
    if not added:
        return {"status": "nothing_to_apply", "decisions_file": str(decisions_path)}
    payload["decisions"].extend(added)
    # The decisions file keeps its own format (two-space indent, characters unescaped), so
    # the commit that applies a supersession shows only the added decisions.
    temporary = decisions_path.with_suffix(decisions_path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    os.replace(temporary, decisions_path)
    return {"status": "applied", "decisions_file": str(decisions_path), "added": [d["source_document_id"] for d in added],
            "next": "release --release-id <id> (no plan): the rebuild applies the decisions"}
