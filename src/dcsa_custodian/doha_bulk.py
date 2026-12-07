"""Turn a Librarian DOHA acquisition run into hash-bound intake plans.

The Librarian's doha-acquire leaves each decision in quarantine with its
.intake.json package. This reads those, extracts each PDF's text with
pdftotext -layout (the form of the library's existing DOHA robot text), and
derives the doha_review metadata from the decision text alone:

- identity: the CASENO header or the caption case number must match the listing
  label the Librarian fetched it under;
- decision date and era: doha_era.classify, the rule the release build applies;
- outcome: the decision's own conclusion or order, which must be unambiguous;
- topics: the KEYWORD line, read through the reviewed taxonomy's labels and
  aliases, or failing that the formal findings;
- answer eligibility: the rule review_metadata enforces.

Every value records the text it came from. A decision a rule cannot settle goes
to exceptions.jsonl for review instead of the plan; nothing is guessed, and no
filename is read as evidence. The output is a directory stage_intake accepts as
it is: sources/, text/, intake-plan.json, provenance rows for
decisions/doha_source_urls.jsonl, exceptions and a summary.

Reads the library and quarantine only; writes only to the output directory.
"""
from __future__ import annotations

import collections
import difflib
import re
import shutil
import subprocess
from datetime import date as date_type
from pathlib import Path
from typing import Any, Callable

from .common import iter_jsonl, read_json, sha256_file, utc_now, write_json, write_jsonl
from .doha import MANIFEST as DOHA_MANIFEST, TAXONOMY, validate_taxonomy
from .doha_era import classify

REVIEWER = "doha-intake-plan rule-based review v9"
PROVENANCE_BASIS = "acquisition_bytes_identical"
# Owner decision 2026-10-09: DOHA batches publish under the same gates as every other release.
PUBLISH_GATE = "standard: publish when validate and evaluate pass; no owner sign-off"
DOCUMENTS = "ROBOT_READABLE_DIRECTORY/MANIFESTS/documents.jsonl"
HUMAN_ROOT = "HUMAN_READABLE_DIRECTORY/PERSONNEL_VETTING/DOHA_DECISIONS"
ROBOT_ROOT = "ROBOT_READABLE_DIRECTORY/TEXT/PERSONNEL_VETTING/DOHA_DECISIONS"
ERA_FOLDERS = {"post_sead4": "POST_SEAD_4", "pre_sead4": "PRE_SEAD_4"}
AUTHORITY_TIER = 5  # what the library's existing DOHA records carry

KEY = re.compile(r"^(?P<case>\d{2}-\d{4,6})(?P<suffix>-[a-z0-9]+)?\.(?P<level>[ha][1-9])$")
DASHES = "-‐‑‒–—―−"  # judges type en and em dashes too
# DOHA's index header. Older layouts run it into the line before ("... is denied.CASENO:
# 02-12196.h1") or drop the colon (review v9).
CASENO = re.compile(rf"\bCASENO\b:?\s*(\d{{2}})\s*[{DASHES}]\s*(\d{{3,6}})(?:\.([ha]\d))?", re.I)
# Older decisions converted from HTML open (and page-foot) with the bare key, e.g. "97-0050.h1".
BARE_KEY = re.compile(r"^\s*(\d{2})-(\d{4,6})\.([ha]\d)\s*$", re.M | re.I)
# "ISCR Case No. 12-09565", and in the 1990s "ISCR OSD Case No. 97-0050". Also (review v9) the
# "ICSR" typo, "CR" where extraction lost "IS", CAC, a footnote digit ("ADP1 Case No.", "Case
# No.1"), "ISCR Case:", "ISCR No.", and a doubled or typographic dash ("08--01935", "09–06567").
CAPTION = re.compile(rf"(?<![A-Za-z])(?:D?ISCR|ICSR|CR|ADP|CAC)(?:\s+OSD)?(?:\s*\d)?(?:\s+Case)?"
                     rf"(?:\s+No\.?(?:\s*\d(?=\s))?|\s+Number)?\s*[:.]?\s*(\d{{2}})\s*[{DASHES}]{{1,2}}\s*(\d{{3,6}})", re.I)
KEYWORD = re.compile(r"^\s*KEYWORD:\s*(.+)$", re.M | re.I)
# "Guideline F" since 1997; "Criterion F" in earlier decisions. The letters mean the same, except in
# SORs under the criteria in force before 1996 ("Criterion N - Drug Abuse", "Criterion I - Poor
# Judgment"), which topics() refuses to read (review v9, after 95-00863.h1).
GUIDELINE_LETTER = re.compile(r"\b(?:Guideline|Criterion)\s+([A-M])\b")
OLD_LETTERING = re.compile(r"\bCriteri(?:on|a)\s+N\b|\bCriterion\s+(?!H\b)[A-M]\s*[-–(:]\s*Drug\s+Abuse"
                           r"|\bCriterion\s+I\s*[-–(:]\s*Poor\s+Judgment", re.I)
# Older decisions write "AGAINST THE APPLICANT" / "For the Applicant".
FORMAL_FINDING = re.compile(r"(?:Guideline|Criterion)\s+([A-M])\b[^\n:]{0,60}:\s*(?:FOR|AGAINST)\s+(?:THE\s+)?APPLICANT", re.I)
# Formal findings without a colon, e.g. "Paragraph 1, Guideline F (Financial Considerations)   FOR APPLICANT".
# Upper case only, so running prose ("... for Applicant") does not count.
FORMAL_FINDING_COLUMN = re.compile(r"(?:Guideline|Criterion)\s+([A-M])\b[^\n]{0,60}?\s(?:FOR|AGAINST)\s+(?:THE\s+)?APPLICANT\b")
# Formal findings naming a guideline without its letter: "Paragraph 1, Financial
# Considerations: AGAINST APPLICANT", "Paragraph 1 (drug involvement): AGAINST THE APPLICANT".
FINDING_BY_NAME = re.compile(r"^[ \t\f]*(?:SOR\s*¶+\s*|Paragraph\s*)\d+\s*[.,:]?\s*[-(]?\s*([A-Za-z][A-Za-z ,&/'-]{2,60}?)"
                             r"\s*\)?\s*[:-]?\s*(?:FOR|AGAINST)\s+(?:THE\s+)?APPLICANT\b", re.M | re.I)
# The Statement of the Case naming them the same way: "security concerns under the financial
# considerations guideline", "under the guidelines for use of information technology systems".
SOR_BY_NAME = re.compile(r"\bunder\s+the\s+(?:guidelines?\s+for\s+([a-z][a-z ,&/-]{3,90}?)(?=\s*[.;:(])"
                         r"|([a-z][a-z ,&/-]{3,60}?)\s+guidelines?\b)", re.I)
# The decision ruling on guidelines: "Guideline F is found for applicant", "Guidelines E and J
# are found against applicant", "I find for Applicant under Guideline F". Letters must be upper case.
_LETTERS = r"([A-M](?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*)[A-M])*)"
CONCLUDED = re.compile(r"\b(?:Guidelines?|Criteri(?:on|a))\s+" + _LETTERS + r"\s+(?i:is|are)\s+(?i:found)\s+(?i:for|against)\b"
                       r"|\b(?i:find(?:s|ing)?\s+(?:for|against)\s+(?:the\s+)?applicant\s+(?:under|on|as\s+to))\s+"
                       r"(?:Guidelines?|Criteri(?:on|a))\s+" + _LETTERS + r"\b")
# The judge's first-person "I" after a guideline is not Guideline I: "Under Guideline E, I
# conclude", "under guideline H and I find" (review v8).
_PRONOUN_I = (r"I\s+(?:[a-z]+ly\s+)?(?:conclude|concluded|find|found|have|had|am|will|would|must|note|noted|consider"
              r"|considered|also|therefore|further|agree|believe|do|did|cannot|can|shall|should|may|might|decline|weigh"
              r"|weighed|give|gave|accept|reject|see|turn|review|reviewed|evaluate|evaluated|analyze|analyzed|make|made"
              r"|determine|determined|resolve|resolved|apply|applied)\b")
# "security concerns under Guidelines F and E", "under Guideline F (Financial Considerations)".
SOR_GUIDELINES = re.compile(r"\b(?i:guidelines?|criteri(?:on|a))\s+([A-M])\b((?:\s*(?:\([^)]{0,40}\))?\s*(?:,|and|&)\s*"
                            r"(?:Guidelines?\s+)?(?!" + _PRONOUN_I + r")[A-M]\b)*)")
# A guideline the decision says is NOT part of the case (review v8, after 15-00207.h1 and
# 15-02326.a1). Said after it: "Guideline C is not alleged", "a Guideline E allegation that was
# not listed in the SOR", "Guidelines F and J, which are not at issue in this case" (but "not at
# issue on appeal" means alleged and not appealed). Or before it, with no other guideline between:
# "not alleged under Guideline D", "the SOR did not cite Guideline H", "there was no Guideline E
# allegation", "should have been alleged under Guideline E".
DENIED_AFTER = re.compile(r"\s*\)?\s*(?:\([^)]{0,60}\)\s*)?(?:allegations?\s+|concerns?\s+)?,?\s*(?:(?:which|that)\s+)?"
                          r"(?:is|are|was|were|has\s+been|have\s+been)\s+not\s+(?:alleged|listed|included|cited|charged"
                          r"|mentioned|at\s+issue\s+(?:in\s+this\s+case|here))\b", re.I)
DENIED_BEFORE = re.compile(r"(?:\bnot\s+(?:been\s+)?(?:alleged|listed|cited|charged)|\b(?:did|does|do|has|have)\s+not\s+"
                           r"(?:allege|cite|charge|include|contain)\w*|\b(?:should|could|might|would)\s+(?:also\s+)?have\s+"
                           r"been\s+(?:alleged|raised|charged|cited))\b[^.;]{0,90}$|\bno\s+$", re.I)
# A sentence about the SOR names what it alleged ("The SOR was based on Guideline E and Guideline
# J"); that outweighs a denial of part of it elsewhere ("conduct ... not alleged in the SOR under
# Guideline J"). An amendment adding a guideline is an allegation even beside a denial ("not in
# the original SOR but added by amendment").
SOR_NAMED = re.compile(r"\bSOR\b|(?i:statement\s+of\s+reasons)")
LIST_JOIN = re.compile(r"\s*\)?\s*(?:\([^)]{0,60}\)\s*)?,?\s*(?:or|and|nor)\s+(?:under\s+)?", re.I)
AMENDED = re.compile(r"(?<!not been )\bamended\s+to\s+(?:add|include)|\baddendum\b|\badded\b", re.I)
# Guidelines named only in a remark about other cases: "this program has adjudicated Guideline B
# and C cases", "(case involving ... under former Criterion K)". Neither alleges nor denies.
OTHER_CASES = re.compile(r"\bcases?\s+involving\b|\bhas\s+adjudicated\b", re.I)
# Older decisions put the order under a bare "DECISION" heading after the formal findings;
# newer ones under "Conclusion". The last of either is the order (a newer decision's
# "Decision" title line comes first).
CONCLUSION_HEADING = re.compile(r"^\s*(?:Conclusions?|Decision)\s*$", re.M | re.I)

# Hearing conclusions, matched on whitespace-collapsed text so "not" split from
# "clearly" by a line break still counts. Every match is collected and the
# decision must point one way.
HEARING_OUTCOMES = (
    # "the" and the singular are optional (review v9): "not clearly consistent with national
    # interest", "with the national interests to grant".
    (re.compile(r"\bnot clearly consistent with (?:the )?(?:interests? of )?national (?:security|interests?)", re.I), "denied"),
    (re.compile(r"(?<!not )\bclearly consistent with (?:the )?(?:interests? of )?national (?:security|interests?)"
                r"(?: (?:interests? )?of the United States)? to (?:grant|continue)", re.I), "approved"),
    (re.compile(r"\b(?:eligibility|clearance|access|position of trust)[^.]{0,80}?\b(?:is|are) (granted|denied|revoked|continued)\b",
                re.I), None),
    # The 2016-17 summary dispositions: "I conclude that he met his ultimate burden of persuasion
    # to show ... This case is decided for Applicant." (review v9)
    (re.compile(r"\bthis case is decided (for|against) (?:the )?applicant\b", re.I), None),
    (re.compile(r"\b(?:he|she|Applicant) (?:has )?met (?:his|her) (?:ultimate )?burden of persuasion\b", re.I), "approved"),
    (re.compile(r"\b(?:he|she|Applicant) (?:has not met|did not meet|(?:has )?failed to meet) (?:his|her) (?:ultimate )?"
                r"burden of persuasion\b", re.I), "denied"),
)
# The boilerplate that opens every decision: "DOHA could not make the preliminary
# affirmative finding ... that it is clearly consistent ... to grant". Not an outcome.
# Also the burden-of-proof sentence: "the ultimate burden of persuasion in proving that it is
# clearly consistent ..." and "must demonstrate that ... it is clearly consistent ...". And
# (review v9) the question a hearing was convened to decide, "to consider whether it is
# clearly consistent ... to grant", and 10 U.S.C. 986's "ineligible ... unless a waiver is granted".
BOILERPLATE = re.compile(r"affirmative finding|could not make|unable to find|burden|persuasion|\bprov(?:e|es|ing)\b"
                         r"|demonstrat|\bwhether\b|\bunless\b|\bwaiver\b", re.I)
# A grant phrase inside a negated finding is a denial's reasoning, not a grant: "... precludes
# a finding that it is clearly consistent ... to grant", "failed to establish that it is ...".
# Checked for the grant phrase only: "has not mitigated ... it is not clearly consistent" is a denial.
NEGATED_GRANT = re.compile(r"preclud|\bfail(?:ed|s|ure)?\b|\b(?:has|have|had|did|does)\s+not\b|\bcannot\b", re.I)
# "Adverse decision affirmed"; "the decision of the Administrative Judge denying Applicant a
# security clearance is AFFIRMED"; (review v9) "The Administrative Judge's favorable security
# clearance is REVERSED", "The judgment of the Administrative Judge granting ... is REMANDED",
# "the Board reverses the Administrative Judge's favorable security clearance decision".
APPEAL_EXPLICIT = re.compile(
    r"\b(adverse|unfavorable|favorable)\s+(?:security\s+clearance\s+(?:(?:decision|determination)\s+)?|(?:decision|determination)\s+)"
    r"(?:is\s+)?(affirmed|reversed|remanded)\b", re.I)
APPEAL_DIRECTED = re.compile(
    r"\b(?:decision|judgment)\s+of\s+the\s+(?:Administrative\s+)?Judge\s+(denying|granting|revoking|continuing)\b"
    r"[^.]{0,120}?\bis\s+(affirmed|reversed|remanded)\b", re.I)
# The object must be the decision: "the Board reverses the Administrative Judge's adverse formal finding
# concerning ... The Board also affirms the Judge's overall adverse security clearance decision" is an affirmance.
APPEAL_BOARD_DIRECTED = re.compile(
    r"\bthe\s+Board\s+(?:also\s+)?(affirms|reverses|remands)\s+the\s+(?:Administrative\s+)?Judge'?s\s+(?:overall\s+)?"
    r"(?:[A-Z][a-z]+\s+\d{1,2},\s+\d{4}\s+)?(favorable|unfavorable|adverse)\s+(?:security\s+clearance\s+)?"
    r"(?:decision|determination)\b", re.I)
# "The Decision is AFFIRMED." Its meaning depends on who appealed. Also (review v9) "The decision
# in ISCR Case No. 20-01126 is AFFIRMED", "The decision of the Judge is REVERSED", "The case is
# REMANDED".
APPEAL_BARE = re.compile(r"\b(?:the\s+)?(?:Administrative\s+)?(?:Judge'?s\s+)?(?:decision|judgment)"
                         r"(?:\s+below|\s+of\s+the\s+(?:Administrative\s+)?Judge"
                         rf"|\s+in\s+(?:D?ISCR|ADP|CAC)\s+Case\s+No\.?\s*\d{{2}}\s*[{DASHES}]{{1,2}}\s*\d{{4,6}})?\s+is\s+"
                         r"(affirmed|reversed|remanded)\b|\bthe\s+case\s+is\s+(remanded)\b", re.I)
# "the Board affirms the Administrative Judge's decision" (1990s orders).
APPEAL_BOARD_VERB = re.compile(r"\bthe\s+Board\s+(affirms|reverses|remands)\b", re.I)
BOARD_VERB = {"affirms": "affirmed", "reverses": "reversed", "remands": "remanded"}
# "Department Counsel's appeal from that favorable decision" states the direction itself.
APPEAL_FROM = re.compile(r"\bappeal\s+from\s+(?:that|the|an?)\s+(favorable|unfavorable|adverse)\s+decision\b", re.I)
# The appealing party bears the burden of showing error, so (review v9) "Applicant has failed to
# meet his burden on appeal", "Department Counsel has met its burden of demonstrating error",
# "Applicant has failed to establish error" name it. Not the merits burden ("Applicant has not
# met his burden of persuasion"), which says nothing about who appealed.
_BURDEN = (r"\s+has\s+(?:not\s+|failed\s+to\s+)?(?:(?:met|meet)\s+(?:his|her|its|their)\s+burden\s+(?:on\s+appeal\s+)?of\s+"
           r"(?:demonstrating|establishing|showing)\s+(?:harmful\s+)?error|(?:establish\w*|demonstrat\w*|identif\w*|show\w*)"
           r"\s+(?:harmful\s+)?error)")
APPELLANT_APPLICANT = re.compile(r"\bApplicant\s+(?:has\s+)?(?:timely\s+)?appealed\b|\bApplicant's\s+appeal\b|\bApplicant"
                                 + _BURDEN, re.I)
APPELLANT_GOVERNMENT = re.compile(r"\b(?:Department\s+Counsel|the\s+Government)\s+(?:has\s+)?(?:timely\s+)?appealed\b"
                                  r"|\b(?:Department\s+Counsel's|Government's)\s+appeal\b|\bDepartment\s+Counsel" + _BURDEN,
                                  re.I)
APPEAL_MEANING = {("adverse", "affirmed"): "denied", ("adverse", "reversed"): "approved",
                  ("favorable", "affirmed"): "approved", ("favorable", "reversed"): "denied"}
DIRECTION = {"denying": "adverse", "revoking": "adverse", "granting": "favorable", "continuing": "favorable"}
WORD_OUTCOME = {"granted": "approved", "continued": "approved", "denied": "denied", "revoked": "denied",
                "for": "approved", "against": "denied"}


def pdftotext_extractor(binary: str | None = None) -> Callable[[Path, Path], None]:
    tool = binary or shutil.which("pdftotext")
    if not tool:
        raise SystemExit("pdftotext (Poppler) is required: install it or pass --pdftotext <path>")
    # Xpdf ships a pdftotext too, and Git for Windows puts one first on PATH. Its layout
    # differs from Poppler's, which the date and topic rules read: a re-plan extracted with
    # it lost about 3,500 decision dates (2026-09-27).
    version = subprocess.run([tool, "-v"], capture_output=True, text=True, timeout=60)
    banner = (version.stdout + version.stderr).strip()
    if "poppler" not in banner.lower():
        raise SystemExit(f"{tool} is not Poppler's pdftotext ({banner.splitlines()[0] if banner else 'no version'}); "
                         "the rules read Poppler's layout. Pass --pdftotext <path to Poppler's pdftotext>")

    # -eol unix: Poppler's default end of line is the platform's, so on Windows every text came
    # out CRLF while the library's held DOHA texts are LF (release doha-bulk-all-20260928).
    def extract(source: Path, target: Path) -> None:
        subprocess.run([tool, "-layout", "-enc", "UTF-8", "-eol", "unix", str(source), str(target)], check=True,
                       capture_output=True, timeout=300)
    return extract


def _snippet(text: str, match: re.Match[str], width: int = 90) -> str:
    return re.sub(r"\s+", " ", text[max(0, match.start() - 10):match.end() + 10]).strip()[:width]


def one_edit(a: str, b: str) -> bool:
    """a and b differ by one substituted, inserted, deleted or adjacent-transposed character."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and (a[diff[0]], a[diff[1]]) == (b[diff[1]], b[diff[0]]))
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def identity(text: str, case_id: str, level: str) -> tuple[str | None, str]:
    """Problem, or None, and the evidence. The text must name the listed case.

    A header naming another case is a problem, except a one-character typo of the listed
    number in DOHA's index header when the caption names the listed case exactly (review v9):
    two sources then agree with the listing and the third differs only by a slip.
    """
    year, number = case_id.split("-")[:2]
    head = text[:20000]
    caption = CAPTION.search(head)
    names = lambda match: match.group(1) == year and int(match.group(2)) == int(number)
    for pattern, name in ((CASENO, "CASENO header"), (BARE_KEY, "case key line")):
        header = pattern.search(head)
        if header:
            level_ok = not header.group(3) or header.group(3).lower() == level
            if names(header) and level_ok:
                return None, f"{name} '{_flat(header.group(0)).strip()}'"
            if level_ok and header.group(1) == year and one_edit(header.group(2).lstrip("0"), number.lstrip("0")) \
                    and caption and names(caption):
                return None, (f"caption '{_flat(caption.group(0)).strip()}'; {name} "
                              f"'{_flat(header.group(0)).strip()}' is a one-character typo of it")
            return f"{name} '{_snippet(text, header)}' does not match {case_id}.{level}", ""
    if caption:
        if not names(caption):
            return f"caption '{_snippet(text, caption)}' does not match {case_id}", ""
        return None, f"caption '{_flat(caption.group(0)).strip()}'; level {level} from the official listing label"
    return "no case number found in the extracted text", ""


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


OPPOSITE = {"approved": "denied", "denied": "approved"}
REVIEWED_OUTCOME = {"adverse": "denied", "favorable": "approved"}


def appeal_ruling(text: str) -> dict[str, Any]:
    """What an Appeal Board decision did and to what, read from its text.

    Returns disposition (affirmed/reversed/remanded), reviewed_outcome (what the
    decision under review had decided: approved/denied, or None when the text does
    not say), appealed_by, outcome (where the clearance ends up; remanded when sent
    back), evidence, and problem when the text does not settle it. Every candidate
    reading is collected; disagreement is a problem, not a choice.
    """
    flat = _flat(text)
    readings: dict[tuple[str, str | None], str] = {}
    for match in APPEAL_EXPLICIT.finditer(flat):
        kind = match.group(1).lower()
        kind = "adverse" if kind == "unfavorable" else kind
        readings.setdefault((match.group(2).lower(), kind), match.group(0))
    for match in APPEAL_DIRECTED.finditer(flat):
        readings.setdefault((match.group(2).lower(), DIRECTION[match.group(1).lower()]), _snippet(flat, match, 160))
    for match in APPEAL_BOARD_DIRECTED.finditer(flat):
        kind = match.group(2).lower()
        readings.setdefault((BOARD_VERB[match.group(1).lower()], "adverse" if kind == "unfavorable" else kind), match.group(0))
    if not readings:
        bare = {(match.group(1) or match.group(2)).lower(): match.group(0) for match in APPEAL_BARE.finditer(flat)}
        for match in APPEAL_BOARD_VERB.finditer(flat):
            bare.setdefault(BOARD_VERB[match.group(1).lower()], match.group(0))
        if len(bare) == 1:
            (verb, said), = bare.items()
            stated = {"adverse" if m.group(1).lower() == "unfavorable" else m.group(1).lower()
                      for m in APPEAL_FROM.finditer(flat)}
            applicant, government = bool(APPELLANT_APPLICANT.search(flat)), bool(APPELLANT_GOVERNMENT.search(flat))
            if len(stated) == 1:
                kind = stated.pop()
                readings[(verb, kind)] = f"'{said}' on an appeal from a {kind} decision"
            elif applicant != government:
                kind = "adverse" if applicant else "favorable"
                readings[(verb, kind)] = f"'{said}' on an appeal by {'Applicant' if applicant else 'Department Counsel'}"
            elif verb == "remanded":
                readings[(verb, None)] = said
    dispositions = {verb for verb, _ in readings}
    kinds = {kind for _, kind in readings if kind}
    if not readings:
        return {"problem": "no order states what the Board did"}
    if len(dispositions) > 1 or len(kinds) > 1:
        return {"problem": "conflicting order statements: " + "; ".join(f"{v}/{k} ('{e[:60]}')"
                                                                         for (v, k), e in sorted(readings.items(), key=str))}
    disposition, kind = dispositions.pop(), (kinds.pop() if kinds else None)
    reviewed = REVIEWED_OUTCOME.get(kind) if kind else None
    applicant, government = bool(APPELLANT_APPLICANT.search(flat)), bool(APPELLANT_GOVERNMENT.search(flat))
    appealed_by = ("Applicant" if applicant else "Department Counsel") if applicant != government else \
        {"adverse": "Applicant", "favorable": "Department Counsel"}.get(kind or "")
    effect = "remanded" if disposition == "remanded" else (reviewed if disposition == "affirmed" else OPPOSITE.get(reviewed or ""))
    if effect is None:
        return {"problem": f"the Board {disposition} a decision whose outcome the text does not state"}
    return {"disposition": disposition, "reviewed_outcome": reviewed, "appealed_by": appealed_by,
            "outcome": effect, "evidence": next(iter(readings.values()))[:160]}


def _statements(region: str) -> dict[str, str]:
    """Outcome statements in a region, skipping boilerplate sentences."""
    region = _flat(region)
    found: dict[str, str] = {}
    for pattern, value in HEARING_OUTCOMES:
        for match in pattern.finditer(region):
            sentence = region[region.rfind(". ", 0, match.start()) + 1:match.start()]
            if BOILERPLATE.search(sentence) or (value == "approved" and NEGATED_GRANT.search(sentence)):
                continue
            found.setdefault(value or WORD_OUTCOME[match.group(1).lower()], match.group(0))
    return found


def _hearing_outcome(text: str) -> dict[str, str]:
    headings = list(CONCLUSION_HEADING.finditer(text))
    return _statements(text[headings[-1].start():] if headings else text[-3000:])


# The opening summary ends where the case history begins; without that heading there is
# no summary distinct from the conclusion, so none is read.
CASE_HISTORY = re.compile(r"^\s*(?:Statement of the Case|History of the Case|Procedural History|Findings of Fact)\s*$",
                          re.M | re.I)
FORMAL_FINDINGS_HEADING = re.compile(r"^\s*Formal Findings\s*$", re.M | re.I)
FINDING_DIRECTION = re.compile(r"\b(for|against)\s+(?:the\s+)?applicant\b", re.I)


def _summary_outcome(text: str) -> dict[str, str]:
    history = CASE_HISTORY.search(text[:20000])
    return _statements(text[:history.start()]) if history else {}


def _findings_outcome(text: str) -> str | None:
    """Denied if any formal finding is against Applicant; approved if all are for; else None."""
    headings = list(FORMAL_FINDINGS_HEADING.finditer(text))
    if not headings:
        return None
    start = headings[-1].end()
    conclusion = CONCLUSION_HEADING.search(text, start)
    section = text[start:conclusion.start() if conclusion else start + 6000]
    section = re.sub(r"\bfor\s+or\s+against\s+(?:the\s+)?applicant\b", " ", section, flags=re.I)  # the section's own preamble
    directions = {m.group(1).lower() for m in FINDING_DIRECTION.finditer(section)}
    if not directions:
        return None
    return "denied" if "against" in directions else "approved"


def hearing_outcome(text: str) -> tuple[str | None, str]:
    """The conclusion, cross-checked against the opening summary and the formal findings.

    A conclusion that one of the others contradicts is a problem, not a choice. A missing
    or self-contradictory conclusion is settled only when the summary and the findings
    both exist and agree (a judge's slip such as "clearly consistent ... to grant ...
    Eligibility ... is denied" under all-For findings and a "granted" summary)."""
    conclusion, summary, findings = _hearing_outcome(text), _summary_outcome(text), _findings_outcome(text)
    said = next(iter(summary)) if len(summary) == 1 else None
    if len(conclusion) == 1:
        (value, evidence), = conclusion.items()
        against = [f"opening summary says {k} ('{v[:60]}')" for k, v in summary.items() if k != value]
        if findings and findings != value:
            against.append(f"formal findings are {'all for' if findings == 'approved' else 'partly against'} Applicant")
        if against:
            return None, f"conclusion says {value} ('{evidence[:60]}') but " + "; ".join(against)
        return value, evidence[:160]
    if said and findings == said:
        state = "states no outcome" if not conclusion else "contradicts itself (" + "; ".join(
            f"{k} ('{v[:50]}')" for k, v in sorted(conclusion.items())) + ")"
        return said, f"conclusion {state}; opening summary ('{summary[said][:60]}') and formal findings agree"
    if not conclusion:
        return None, "no conclusion or order states the outcome"
    return None, "conflicting outcome statements: " + "; ".join(f"{k} ('{v[:80]}')" for k, v in sorted(conclusion.items()))


def outcome(text: str, level: str) -> tuple[str | None, str]:
    """(outcome, evidence) or (None, problem). Ambiguity is a problem, not a guess."""
    if level.startswith("a"):
        ruling = appeal_ruling(text)
        return (ruling["outcome"], ruling["evidence"]) if "outcome" in ruling else (None, ruling["problem"])
    return hearing_outcome(text)


# The published names of each guideline across the 1997, 2006 and 2017 Adjudicative
# Guidelines. KEYWORD lines use whichever name was current, and older decisions use the
# 1997 names ("Security Violations", "Emotional, Mental, and Personality Disorders").
GUIDELINE_NAMES = {
    "A": ("allegiance to the united states",), "B": ("foreign influence",), "C": ("foreign preference",),
    "D": ("sexual behavior",), "E": ("personal conduct",), "F": ("financial considerations",),
    "G": ("alcohol consumption",), "H": ("drug involvement", "substance misuse"),
    "I": ("psychological conditions", "emotional, mental, and personality disorders",
          "emotional, mental and personality disorders"),
    "J": ("criminal conduct",), "K": ("handling protected information", "security violations"),
    "L": ("outside activities",),
    "M": ("use of information technology", "misuse of information technology"),
}
# A segment's first word names one guideline only when no other guideline name starts with
# it ("Financial" is F; "Foreign" could be B or C). "Use" and "Security" are too common.
FIRST_WORD = {"allegiance": "A", "sexual": "D", "personal": "E", "financial": "F", "alcohol": "G",
              "drug": "H", "substance": "H", "psychological": "I", "emotional": "I", "criminal": "J",
              "handling": "K", "outside": "L", "misuse": "M"}


def _keyword_codes(keywords: str, guidelines: dict[str, Any]) -> tuple[set[str], list[str]]:
    """Codes named by a KEYWORD line, and the segments that name no guideline."""
    codes: set[str] = set()
    unmapped = []
    for segment in re.split(r";", keywords):
        lowered = re.sub(r"\s+", " ", segment).strip().lower()
        if not lowered:
            continue
        found = set(GUIDELINE_LETTER.findall(segment))
        for code, item in guidelines.items():
            names = [item.get("label", ""), *item["aliases"], *GUIDELINE_NAMES.get(code, ())]
            if any(name and re.search(r"\b" + re.escape(name.lower()) + r"\b", lowered) for name in names):
                found.add(code)
        first = FIRST_WORD.get(lowered.split(" ")[0].strip(",."))
        if not found and first in guidelines:
            found.add(first)
        codes |= found
        if not found:
            unmapped.append(segment.strip())
    return codes & set(guidelines), unmapped


def _sentence(flat: str, match: re.Match[str]) -> tuple[int, int]:
    end = flat.find(". ", match.end())
    return flat.rfind(". ", 0, match.start()) + 1, end if end >= 0 else len(flat)


def _alleged(region: str, guidelines: dict[str, Any]) -> set[str]:
    """Guideline letters the text names as in the case: those a sentence about the SOR names,
    and those any other sentence mentions unless the decision says they are not part of the case."""
    stated: set[str] = set()
    mentioned: set[str] = set()
    denied: set[str] = set()
    flat = _flat(region)
    previous, carried = 0, False
    for match in SOR_GUIDELINES.finditer(flat):
        letters = {match.group(1), *re.findall(r"\b([A-M])\b", match.group(2))}
        start, end = _sentence(flat, match)
        sentence = flat[start:end]
        before = flat[max(start, previous):match.start()]
        # "not alleged under Guideline D (Sexual Behavior) or Guideline J": the denial covers the list.
        carried = carried and previous > start and bool(LIST_JOIN.fullmatch(before))
        previous = match.end()
        if OTHER_CASES.search(sentence):
            continue
        carried = (carried or DENIED_AFTER.match(flat, match.end(), end) is not None
                   or DENIED_BEFORE.search(before) is not None) and not AMENDED.search(sentence)
        if carried:
            denied |= letters
        elif SOR_NAMED.search(sentence):
            stated |= letters
        else:
            mentioned |= letters
    return (stated | (mentioned - denied)) & set(guidelines)


def _formal_names(code: str, guidelines: dict[str, Any]) -> list[str]:
    """A guideline's formal names only. The taxonomy's search aliases ("arrest", "debt",
    "classified information") appear in almost every decision and name nothing here."""
    return [name.lower() for name in (guidelines[code].get("label", ""), *GUIDELINE_NAMES.get(code, ())) if name]


def _named_codes(phrase: str, guidelines: dict[str, Any]) -> set[str]:
    """Codes a phrase names by formal name, or by a first word only one guideline starts with."""
    lowered = re.sub(r"\s+", " ", phrase).strip(" ,.()").lower()
    found = {code for code in guidelines
             if any(re.search(r"\b" + re.escape(name) + r"\b", lowered) for name in _formal_names(code, guidelines))}
    first = FIRST_WORD.get(lowered.split(" ")[0]) if lowered else None
    if not found and first in guidelines:
        found.add(first)
    return found


def _alleged_by_name(region: str, guidelines: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for match in SOR_BY_NAME.finditer(_flat(region)):
        found |= _named_codes(match.group(1) or match.group(2), guidelines)
    return found


def topics(text: str, taxonomy: dict[str, Any]) -> tuple[list[str], str]:
    """Every guideline the case put in issue (owner decision 2026-09-27: topics are all the
    guidelines the SOR alleged, not only DOHA's KEYWORD line).

    The union of three statements of the same thing, each recorded in the basis: the
    KEYWORD line, the formal findings (one per SOR paragraph), and the guidelines the
    Statement of the Case says the SOR alleged, whether by letter or by name ("Paragraph 1,
    Financial Considerations: AGAINST APPLICANT"), plus every guideline the decision rules
    on ("Guideline F is found for applicant"). Any one alone can be incomplete: a KEYWORD
    line often lists only the main concern, and older decisions have no KEYWORD line. When
    neither the KEYWORD line nor a guideline letter in the findings or the Statement of the
    Case names one, the whole text is read too ("with regard to criteria H, E and J"); the
    name and ruling sources, added in review v6, add to that and never replace it.

    No topics come back, with the reason, when the topics cannot be settled: nothing names a
    guideline, or the formal findings name one that nothing else in the decision names while
    the Statement of the Case names others ("Paragraph 1. Guideline F" where paragraph 1 is
    criminal conduct), which is a typo for a person to resolve. The plan holds such a
    decision back as an exception. So is (review v9) a decision whose SOR uses the criteria
    lettering in force before 1996, where the letters do not mean what the Guideline letters
    mean ("Criterion N - Drug Abuse", "Criterion I - Poor Judgment"): mapping them needs review."""
    old = OLD_LETTERING.search(text[:60000])
    if old:
        return [], f"the SOR uses the pre-1996 criteria lettering ('{_flat(old.group(0))}'); its letters need a reviewed mapping"
    guidelines = validate_taxonomy(taxonomy)
    codes: set[str] = set()
    parts = []
    named: set[str] = set()
    line = KEYWORD.search(text[:20000])
    if line:
        keywords = line.group(1)
        named, unmapped = _keyword_codes(keywords, guidelines)
        if named:
            codes |= named
            parts.append(f"KEYWORD line '{keywords.strip()[:80]}'" + (
                f" (segments naming no guideline: {'; '.join(u[:30] for u in unmapped[:3])})" if unmapped else ""))
    by_letter = (set(code.upper() for code in FORMAL_FINDING.findall(text)) | set(FORMAL_FINDING_COLUMN.findall(text))) & set(guidelines)
    by_name = set().union(*(_named_codes(name, guidelines) for name in FINDING_BY_NAME.findall(text)))
    findings = by_letter | by_name
    if findings:
        codes |= findings
        parts.append("formal findings for " + ", ".join(f"Guideline {code}" for code in sorted(findings)))
    opening = text[:8000]
    if line and line.start() < 8000:  # the KEYWORD line is not a statement of what the SOR alleged
        opening = opening[:line.start()] + opening[line.end():]
    by_letter_alleged = _alleged(opening, guidelines)
    alleged = by_letter_alleged | _alleged_by_name(opening, guidelines)
    if alleged:
        codes |= alleged
        parts.append("guidelines alleged in the Statement of the Case (" + ",".join(sorted(alleged)) + ")")
    concluded = set().union(*(re.findall(r"[A-M]", a or b) for a, b in CONCLUDED.findall(text))) & set(guidelines)
    if concluded:
        codes |= concluded
        parts.append("guidelines the decision rules on (" + ",".join(sorted(concluded)) + ")")
    lowered = text.lower()
    letters = GUIDELINE_LETTER.findall(text)
    typos = sorted(code for code in by_letter - by_name - named - alleged - concluded
                   if alleged and letters.count(code) == 1
                   and not any(name in lowered for name in _formal_names(code, guidelines)))
    if typos:
        return [], (f"formal findings name Guideline {', '.join(typos)}, which nothing else in the decision names, "
                    f"while the Statement of the Case alleges {','.join(sorted(alleged))}; likely a typo, needs review")
    if not (named or by_letter or by_letter_alleged):
        applied = _alleged(text, guidelines) - codes
        if applied:
            codes |= applied
            parts.append("guidelines the decision applies" + (f" ({','.join(sorted(applied))})" if parts else ""))
    if codes:
        return sorted(codes), " + ".join(parts)
    return [], "no KEYWORD line, formal findings, SOR guidelines or ruling names a guideline"


def load_packages(run_dir: Path) -> tuple[list[tuple[Path, dict[str, Any]]], list[tuple[Path, str]]]:
    """Readable packages, and the ones that are not. An acquisition run interrupted
    mid-write can leave an empty package; that is one decision to refetch, not a
    reason to stop."""
    packages, unreadable = [], []
    for group in ("iscr-hearing-decisions", "doha-appeal-board-decisions"):
        for path in sorted((run_dir / group).glob("*.intake.json")):
            try:
                package = read_json(path)
                if not isinstance(package, dict) or not package.get("source_filename"):
                    raise ValueError("not an intake package")
            except (ValueError, UnicodeDecodeError) as exc:
                unreadable.append((path, f"{type(exc).__name__}: {exc}"))
                continue
            packages.append((path, package))
    return packages, unreadable


def _rows(path: Path) -> list[dict[str, Any]]:
    """A JSON-lines input, with the file named if it does not parse."""
    try:
        return [row for _, row in iter_jsonl(path)]
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON lines: {exc}") from exc


def held_cases(library: Path) -> tuple[dict[str, str | None], set[str], set[str]]:
    """Case keys the library holds (with decision dates where recorded), document IDs and paths."""
    cases: dict[str, str | None] = {}
    ids, paths = set(), set()
    if (library / DOHA_MANIFEST).is_file():
        for row in _rows(library / DOHA_MANIFEST):
            cases[str(row.get("case_stem", "")).split("_")[0].lower()] = row.get("decision_date")
    for row in _rows(library / DOCUMENTS):
        ids.add(row["document_id"])
        for key in ("human_source_path", "robot_text_path"):
            if row.get(key):
                paths.add(str(row[key]).replace("\\", "/").casefold())
    return cases, ids, paths


# DOHA posts some decisions twice, under h1 and h2, from different files of one text.
# Word-for-word the copies agree to at least 0.997 while the closest genuinely different
# decisions of one case on one date reach 0.83 (v6 plan, 2026-09-28).
DUPLICATE_RATIO = 0.95


def _words(text: str) -> list[str]:
    """A decision's words, without the page lines a PDF print of DOHA's HTML adds (file URL, case label)."""
    kept = (line for line in text.splitlines() if "file:///" not in line and not BARE_KEY.fullmatch(line))
    return re.findall(r"[a-z0-9]+", "\n".join(kept).lower())


def same_decision(text: str, other: str) -> bool:
    a, b = _words(text), _words(other)
    return bool(a and b) and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= DUPLICATE_RATIO


def _held_texts(library: Path) -> dict[str, list[tuple[str, str | None, Path]]]:
    """Held decisions by case: (key, decision date, robot text path)."""
    found: dict[str, list[tuple[str, str | None, Path]]] = collections.defaultdict(list)
    if (library / DOHA_MANIFEST).is_file():
        for row in _rows(library / DOHA_MANIFEST):
            key = str(row.get("case_stem", "")).split("_")[0].lower()
            if "." in key and row.get("robot_text_path"):
                found[key.split(".")[0]].append((key, row.get("decision_date"), library / row["robot_text_path"]))
    return found


LEVEL = re.compile(r"^(\d{2}-\d{4,6})\.([ha])(\d)$")


def _related(case_id: str, family: str, known: dict[str, tuple[str | None, str]]) -> list[tuple[str, str | None, str, int]]:
    """Known decisions of one case and family: (key, date, status, number)."""
    found = []
    for key, (decided, status) in known.items():
        match = LEVEL.match(key)
        if match and match.group(1) == case_id and match.group(2) == family:
            found.append((key, decided, status, int(match.group(3))))
    return found


def reviewed_decision(case_id: str, level: str, decided: str, known: dict[str, tuple[str | None, str]]) -> dict[str, Any]:
    """The hearing decision an appeal reviewed: the latest one dated before the appeal;
    else the case's only hearing decision; else the one with the appeal's number. A hearing
    decision dated on or after the appeal is never taken: it cannot be the one reviewed and
    is usually the decision on remand (DOHA does not list every first decision)."""
    hearings = _related(case_id, "h", known)
    possible = [h for h in hearings if not (h[1] and decided and h[1] >= decided)]
    later = sorted(h[0] for h in hearings if h not in possible)
    dated = [h for h in possible if h[1] and h[1] < decided]
    if dated:
        key, date_, status, _ = max(dated, key=lambda h: (h[1], h[3]))
        return {"case_key": key, "decision_date": date_, "status": status,
                "basis": "latest hearing decision of the case dated before the appeal"}
    if len(hearings) == 1 and possible:
        key, date_, status, _ = hearings[0]
        return {"case_key": key, "decision_date": date_, "status": status,
                "basis": "the only hearing decision of the case that DOHA lists or the library holds"}
    same = [h for h in possible if h[3] == int(level[1:])]
    if same:
        key, date_, status, _ = same[0]
        return {"case_key": key, "decision_date": date_, "status": status,
                "basis": "hearing decision with the appeal's number; the case has several and their dates are not all known"}
    if later:
        return {"case_key": None, "decision_date": None, "status": "not identified",
                "basis": f"the case's listed or held hearing decisions ({', '.join(later)}) are dated after the appeal; "
                         "the one it reviewed is not listed by DOHA"}
    return {"case_key": None, "decision_date": None, "status": "not identified",
            "basis": "no hearing decision of this case is listed by DOHA or held by the library"}


def remanded_from(case_id: str, level: str, decided: str, known: dict[str, tuple[str | None, str]]) -> dict[str, Any] | None:
    """For a hearing decision issued on remand, the appeal that sent the case back. An appeal
    dated on or after this decision is never taken: it cannot have sent this one back."""
    appeals = [a for a in _related(case_id, "a", known) if not (a[1] and decided and a[1] >= decided)]
    dated = [a for a in appeals if a[1] and a[1] < decided]
    if dated:
        key, date_, status, _ = max(dated, key=lambda a: (a[1], a[3]))
        return {"case_key": key, "decision_date": date_, "status": status,
                "basis": "latest appeal decision of the case dated before this decision"}
    earlier = [a for a in appeals if a[3] == int(level[1:]) - 1]
    if earlier:
        key, date_, status, _ = earlier[0]
        return {"case_key": key, "decision_date": date_, "status": status,
                "basis": "appeal numbered one below this hearing decision"}
    return {"case_key": None, "decision_date": None, "status": "not identified",
            "basis": "the decision says it follows a remand; no appeal of this case is listed or held"}


REMAND_TEXT = re.compile(r"\bremand(?:ed)?\b", re.I)


def pilot_sample(keys: list[str], size: int) -> list[str]:
    """Spread a pilot across hearing/appeal and docket decades, deterministically."""
    buckets: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for key in sorted(keys):
        decade = key[:1]
        buckets[(key.rsplit(".", 1)[1][0], decade)].append(key)
    chosen, queues = [], [buckets[b] for b in sorted(buckets)]
    while len(chosen) < size and any(queues):
        for queue in queues:
            if queue and len(chosen) < size:
                chosen.append(queue.pop(len(queue) // 2))
    return chosen


REVIEWED_FIELDS = ("identity", "decision_date", "outcome", "guidelines", "appeal")


def load_reviews(path: Path | None, taxonomy: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Reviewed values for decisions the rules hold back, keyed by case key.

    Each row names the case_key, who reviewed it (reviewed_by, reviewed_utc), the
    evidence, and only the fields the reviewer settled: identity (why the caption that
    did not match is this decision), decision_date, outcome, guidelines, and for an
    appeal, appeal {disposition, appealed_by, reviewed_outcome}. A reviewed field takes
    precedence over the rule's reading; every other field is still read by the rules,
    and the record says which fields were reviewed and by whom."""
    if path is None:
        return {}
    codes = set(taxonomy.get("guidelines", {}))
    reviews: dict[str, dict[str, Any]] = {}
    for row in _rows(path):
        key = str(row.get("case_key", "")).lower()
        if not KEY.match(key):
            raise ValueError(f"reviewed row has no valid case_key: {row}")
        if key in reviews:
            raise ValueError(f"{key} is reviewed twice")
        for field in ("reviewed_by", "reviewed_utc", "evidence"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"reviewed row for {key} requires {field}")
        fields = [f for f in REVIEWED_FIELDS if f in row]
        if not fields:
            raise ValueError(f"reviewed row for {key} settles no field")
        if "identity" in row and (not isinstance(row["identity"], str) or not row["identity"].strip()):
            raise ValueError(f"reviewed identity for {key} must say why the text is this decision")
        if "decision_date" in row:
            date_type.fromisoformat(row["decision_date"])
        if "outcome" in row and row["outcome"] not in ("approved", "denied"):
            raise ValueError(f"reviewed outcome for {key} must be approved or denied")
        if "guidelines" in row:
            given = row["guidelines"]
            if not isinstance(given, list) or not given or set(given) - codes:
                raise ValueError(f"reviewed guidelines for {key} must be taxonomy codes: {given}")
            row["guidelines"] = sorted(set(given))
        if "appeal" in row:
            appeal_row = row["appeal"]
            if not key.rsplit(".", 1)[1].startswith("a"):
                raise ValueError(f"{key} is not an appeal; it takes no reviewed appeal ruling")
            if (not isinstance(appeal_row, dict) or appeal_row.get("disposition") not in ("affirmed", "reversed", "remanded")
                    or appeal_row.get("reviewed_outcome") not in ("approved", "denied", None)):
                raise ValueError(f"reviewed appeal ruling for {key} needs disposition and reviewed_outcome")
        reviews[key] = {**row, "case_key": key, "fields": fields}
    return reviews


def build_plan(library: Path, run_dir: Path, not_held: Path, out_dir: Path,
               extract: Callable[[Path, Path], None], *, group: str | None = None, era: str | None = None,
               limit: int | None = None, pilot: int | None = None, reviewed: Path | None = None) -> dict[str, Any]:
    if out_dir.exists():
        raise FileExistsError(f"output directory already exists: {out_dir}")
    try:
        taxonomy = read_json(library / TAXONOMY)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read the DOHA taxonomy at {library / TAXONOMY}; check --library-root: {exc}") from exc
    validate_taxonomy(taxonomy)
    reviews = load_reviews(reviewed, taxonomy)
    used_reviews: set[str] = set()
    listings = {row["case_key"]: row for row in _rows(not_held)}
    held, used_ids, used_paths = held_cases(library)
    twins = _held_texts(library)  # case -> decisions to compare a same-dated one against
    # Every decision this plan can point at, with what is known of it.
    known: dict[str, tuple[str | None, str]] = {key: (None, "listed by DOHA, not acquired") for key in listings}
    packages = {}
    loaded, unreadable = load_packages(run_dir)
    for path, package in loaded:
        packages[Path(package["source_filename"]).stem.lower()] = (path, package)
    known.update({key: (None, "acquired, not in this plan") for key in packages})
    known.update({key: (decided, "held by the library") for key, decided in held.items()})
    links: list[tuple[dict[str, Any], str, str, str, str]] = []
    keys = sorted(packages)
    if group:
        keys = [k for k in keys if k.rsplit(".", 1)[1].startswith("h" if group == "hearings" else "a")]
    if pilot:
        keys = pilot_sample(keys, pilot)
    for sub in ("sources", "text"):
        (out_dir / sub).mkdir(parents=True)
    items, provenance, exceptions = [], [], []
    counts: collections.Counter[str] = collections.Counter()
    reviewed_utc = utc_now()
    for path, problem in unreadable:
        counts["exception"] += 1
        exceptions.append({"case_key": path.name.removesuffix(".pdf.intake.json").lower(),
                           "reason": f"intake package unreadable ({problem}); refetch this decision",
                           "package": str(path)})

    def refuse(key: str, reason: str, **extra: Any) -> None:
        counts["exception"] += 1
        exceptions.append(dict(case_key=key, reason=reason, **extra))

    for key in keys:
        if limit and len(items) >= limit:
            break
        package_path, package = packages[key]
        parsed = KEY.match(key)
        if not parsed or parsed.group("suffix"):
            refuse(key, "case key has a suffix or does not parse; needs manual identity review")
            continue
        case_id, level = parsed.group("case"), parsed.group("level")
        if key in held:
            counts["already_held"] += 1
            continue
        source = package_path.with_name(package["source_filename"])
        if sha256_file(source) != package["source_sha256"]:
            refuse(key, "quarantined source does not match its package hash")
            continue
        text_path = out_dir / "text" / f"{key}.txt"
        try:
            extract(source, text_path)
        except Exception as exc:  # a failed extraction is an exception to review, not a stop
            refuse(key, f"extraction failed: {type(exc).__name__}: {exc}")
            continue
        text = text_path.read_text(encoding="utf-8", errors="replace") if text_path.is_file() else ""
        if len(text.strip()) < 200:
            text_path.unlink(missing_ok=True)
            refuse(key, "no usable text layer (likely a scan); needs OCR", characters=len(text.strip()))
            continue
        rev = reviews.get(key)
        if rev:
            used_reviews.add(key)
        reviewed_note = (f"reviewed by {rev['reviewed_by']} ({', '.join(rev['fields'])})" if rev else "")
        problem, identity_basis = identity(text, case_id, level)
        if rev and "identity" in rev:
            identity_basis = f"{reviewed_note}: {rev['identity']}" + (f" (rule: {problem})" if problem else "")
            problem = None
        if problem:
            refuse(key, problem)
            continue
        listing = listings.get(key, {})
        titles = sorted(set(listing.get("listing_titles", [])))
        era_review = ({"document_id": key, "reviewed_by": rev["reviewed_by"], "reviewed_utc": rev["reviewed_utc"],
                       "evidence": rev["evidence"], "decision_date": rev["decision_date"]}
                      if rev and "decision_date" in rev else None)
        era_result = classify(text, case_id, review=era_review, listing_title=titles[0] if len(titles) == 1 else None)
        decided = era_result.get("decision_date")
        if era_result["sead4_era"] not in ERA_FOLDERS or not decided:
            refuse(key, f"decision date not established: {era_result.get('era_basis')}",
                   date_basis=era_result.get("decision_date_basis"), conflicts=era_result.get("date_conflicts"))
            continue
        if era and era_result["sead4_era"] != era:
            counts["outside_requested_era"] += 1
            text_path.unlink(missing_ok=True)
            continue
        # Keys are planned in order, so the lower-numbered copy of a double posting is kept.
        twin = next((other for other, other_date, other_path in twins.get(case_id, ())
                     if other.rsplit(".", 1)[1][0] == level[0] and other_date == decided
                     and same_decision(text, other_path.read_text(encoding="utf-8", errors="replace"))), None)
        if twin:
            text_path.unlink(missing_ok=True)
            refuse(key, f"the same decision as {twin}: DOHA posts it twice (same date, near-identical text); "
                        f"kept once as {twin}")
            continue
        if rev and "outcome" in rev:
            rule_result, rule_basis = outcome(text, level)
            result, outcome_basis = rev["outcome"], f"{reviewed_note}: {rev['evidence']}" + (
                "" if rule_result == rev["outcome"] else f" (rule: {rule_basis})")
        else:
            result, outcome_basis = outcome(text, level)
        if result is None:
            refuse(key, outcome_basis)
            continue
        if rev and "guidelines" in rev:
            rule_codes, rule_basis = topics(text, taxonomy)
            codes, topic_basis = rev["guidelines"], f"{reviewed_note}: {rev['evidence']}" + (
                "" if rule_codes == rev["guidelines"] else f" (rule: {rule_basis})")
        else:
            codes, topic_basis = topics(text, taxonomy)
        if not codes:  # topics are part of the document ID and file name; never guess them
            refuse(key, f"topics not settled: {topic_basis}")
            continue
        if rev and "appeal" in rev:
            ruling = {"disposition": rev["appeal"]["disposition"], "reviewed_outcome": rev["appeal"]["reviewed_outcome"],
                      "appealed_by": rev["appeal"].get("appealed_by"), "evidence": f"{reviewed_note}: {rev['evidence']}"}
        else:
            ruling = appeal_ruling(text) if level.startswith("a") else {}
        if level.startswith("a") and (not ruling or ruling.get("problem")):
            refuse(key, (ruling or {}).get("problem", "no Board ruling read"))
            continue
        group_name = ERA_FOLDERS[era_result["sead4_era"]]
        eligible = group_name == "POST_SEAD_4" and level.startswith("h") and result in ("approved", "denied") and bool(codes)
        stem = f"{case_id}.{level}_{result}" + "".join(f"_{code}" for code in codes)
        document_id = f"dcsa-doha_decisions-pdf-s-{case_id}-{level}_{result}" + "".join(f"_{c.lower()}" for c in codes)
        human = f"{HUMAN_ROOT}/{group_name}/{stem}.pdf"
        robot = f"{ROBOT_ROOT}/{group_name}/{stem}.txt"
        if document_id in used_ids or human.casefold() in used_paths or robot.casefold() in used_paths:
            refuse(key, f"document ID or path already in use: {document_id}")
            continue
        used_ids.add(document_id)
        used_paths.update({human.casefold(), robot.casefold()})
        shutil.copy2(source, out_dir / "sources" / source.name)
        shutil.copy2(package_path, out_dir / "sources" / package_path.name)
        robot_sha = sha256_file(text_path)
        if ruling:
            outcome_basis = (f"the Board {ruling['disposition']} the decision under review "
                             f"({ruling['reviewed_outcome'] or 'outcome not stated'}); {ruling['evidence']}")
        basis = (f"identity: {identity_basis}; date: {decided} ({era_result.get('decision_date_basis')}); "
                 f"outcome: {outcome_basis}; topics: {topic_basis}")
        items.append({
            "package": f"sources/{package_path.name}",
            "robot_file": f"text/{text_path.name}",
            "robot_sha256": robot_sha,
            "record": {
                "document_id": document_id, "collection_id": "doha_decisions", "domain": "personnel_vetting",
                "authority_tier": AUTHORITY_TIER, "current_status": "historical_case_research",
                "human_source_path": human, "robot_text_path": robot,
                "title": f"DOHA Decision {stem.upper()}", "document_type": "DOHA decision",
                "doha_review": {
                    "case_id": case_id, "decision_level": level, "decision_date": decided,
                    "current_group": group_name, "outcome": result, "guidelines": codes,
                    "answer_eligible": eligible, "reviewed_by": REVIEWER, "reviewed_utc": reviewed_utc,
                    "metadata_basis": basis,
                    **({"human_review": {"reviewed_by": rev["reviewed_by"], "reviewed_utc": rev["reviewed_utc"],
                                         "fields": rev["fields"], "evidence": rev["evidence"]}} if rev else {}),
                    **({"appeal_disposition": ruling["disposition"], "appealed_by": ruling["appealed_by"],
                        "reviewed_decision": {"outcome": ruling["reviewed_outcome"]}} if ruling else {}),
                },
            },
            "review": {
                "reviewed_by": REVIEWER, "reviewed_utc": reviewed_utc,
                "identity": f"Text names {case_id}.{level}: {identity_basis}; matches official listing label "
                            f"{package.get('publisher_claim')!r}.",
                "provenance": f"Fetched by the Librarian from {package['resolved_source_uri']} at {package['retrieved_at']}; "
                              f"source sha256 {package['source_sha256']} verified against the quarantined bytes.",
                "extraction": f"pdftotext -layout of the exact quarantined bytes; {len(text):,} characters; "
                              "case number found in the text.",
                "parity": "Robot text is the complete extraction of the retained PDF; nonempty and hash-bound.",
                "taxonomy": f"doha_decisions, {group_name} by decision date {decided}; topics {codes or 'none'} from {topic_basis}.",
                "lifecycle": "historical_case_research: a DOHA decision is case research, never current guidance.",
            },
        })
        urls = listing.get("urls_by_format", {}).get("pdf") or [package["requested_source_uri"]]
        provenance.append({
            "document_id": document_id, "case_key": key, "source_url": package["resolved_source_uri"],
            "source_url_basis": PROVENANCE_BASIS, "source_bytes_sha256": package["source_sha256"],
            "source_listing_page": package["resolved_source_uri"].split("FileId/")[0],
            "source_listing_title": titles[0] if len(titles) == 1 else None,
            "source_listing_captured_utc": listing.get("captured_utc"),
            "source_url_alternates": sorted(set(urls) - {package["resolved_source_uri"]}),
            "listing_conflict": len(titles) > 1,
        })
        counts["planned"] += 1
        if ruling:
            counts[f"{group_name}/appeal/{ruling['disposition']} (clearance {result})"] += 1
        else:
            counts[f"{group_name}/hearing/{'granted' if result == 'approved' else result}"] += 1
        review = items[-1]["record"]["doha_review"]
        on_remand = level.startswith("h") and (int(level[1:]) > 1 or bool(REMAND_TEXT.search(text)))
        links.append((review, key, case_id, level, decided if not on_remand or level.startswith("a") else "remand"))
        known[key] = (decided, "in this plan")
        twins[case_id].append((key, decided, text_path))
        counts["answer_eligible"] += eligible
    # Links are resolved once every decision in the plan is known, so an appeal can
    # point at a hearing decision planned after it.
    for review, key, case_id, level, marker in links:
        decided = review["decision_date"]
        if level.startswith("a"):
            review["reviewed_decision"] = {**reviewed_decision(case_id, level, decided, known), **review["reviewed_decision"]}
        elif marker == "remand":
            review["decided_on_remand_from"] = remanded_from(case_id, level, decided, known)
    if items:
        write_json(out_dir / "intake-plan.json", {"schema_version": "1.0", "items": items})
    write_jsonl(out_dir / "doha_source_urls.additions.jsonl", provenance)
    write_jsonl(out_dir / "exceptions.jsonl", exceptions)
    summary = {"schema_version": "1.0", "generated_utc": reviewed_utc, "run_dir": str(run_dir),
               "library_root": str(library), "reviewer": REVIEWER, "selection":
               {"group": group, "era": era, "limit": limit, "pilot": pilot},
               "counts": dict(sorted(counts.items())), "library_written": False,
               **({"reviewed": {"file": str(reviewed), "rows": len(reviews), "used": sorted(used_reviews),
                                "not_in_run": sorted(set(reviews) - used_reviews)}} if reviewed else {}),
               "publish_gate": PUBLISH_GATE}
    write_json(out_dir / "summary.json", summary)
    return summary
