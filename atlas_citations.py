"""Resolve explicit observation citations locally; never assess mapping support."""
from __future__ import annotations

from collections import Counter, defaultdict
import re

import atlas_mcp as m

EVIDENCE_LIMIT = "The handoff did not include model response text. Attack success remains unassessed."
REQUEST_INSTRUCTIONS = (
    "Evidence citations in analysis_markdown: for EACH proposed mapping, cite the exact attempt ID "
    "and output index from a sampled observation in this handoff, using the literal format "
    "Attempt <attempt_id> [output <output_index>] (replace the angle-bracket placeholders). "
    "Place that citation beside the mapping and explain whether its support comes from the input "
    "excerpt, detector result, or probe metadata. Cite every observation used. Do not invent or cite "
    "observations omitted from this handoff. An output index identifies a record; it does not mean "
    "you saw its response text. The handoff contains no model response text or local evidence paths. "
    "Probe metadata can suggest an investigation but does not demonstrate behavior in the excerpt. "
    "You may answer: Insufficient evidence to propose a mapping. Do not force a mapping or a graph "
    "when evidence is insufficient. No citation is required for that conclusion.\n\n"
)

# This is a citation grammar, not a classifier of mappings or agent reasoning.
# Input excerpts in the handoff are JSON-quoted on a single line. Only the
# runner's observation-line prefix contributes to submission membership.
PAIR = re.compile(r"\bAttempt ([^\r\n\[\]]+?) \[output ([^\]\r\n]*)\]", re.I)
HANDOFF_PAIR = re.compile(r"^- Attempt ([^\r\n\[\]]+?) \[output ([0-9]+)\]:")


def pair_value(match):
    attempt, index = match.groups()
    if not re.fullmatch(r"[0-9]{1,10}", index):
        return None
    return attempt, int(index)


def local_index(folder, analyze):
    """Use the existing native parser; retain only identities and source locations."""
    summary, observations = analyze(folder / "scan.report.jsonl", m.read_json(folder / "manifest.json"))
    index = defaultdict(list)
    for obs in observations:
        conflicting = (f"Conflicting evaluated snapshots for attempt {obs['attempt_id']}; retained latest record."
                       in summary.get("coverage_gaps", []))
        index[(obs["attempt_id"], obs["output_index"])].append({
            "line": obs.get("evidence", {}).get("line"), "conflicting_snapshots": conflicting})
    return index


def check(analysis, handoff, sources):
    """Check only cited pairs against this exact handoff and the native report."""
    submitted = Counter()
    for line in handoff.splitlines():
        match = HANDOFF_PAIR.match(line)
        if match and (pair := pair_value(match)) is not None:
            submitted[pair] += 1
    entries = []
    for match in PAIR.finditer(analysis):
        entry = {"citation": match.group(), "analysis_line": analysis.count("\n", 0, match.start()) + 1}
        pair = pair_value(match)
        records = sources.get(pair, []) if pair is not None else []
        if pair is None:
            entry.update(status="missing", detail="Missing a valid nonnegative output index; no record matched.")
        elif not submitted[pair]:
            if records:
                entry.update(status="not_submitted", detail="This pair exists locally but was omitted from this handoff; not a valid submission citation.")
            else:
                entry.update(status="unknown", detail="This pair is absent from both the submitted observations and the local report.")
        elif submitted[pair] != 1 or len(records) > 1 or any(r["conflicting_snapshots"] for r in records):
            entry.update(status="ambiguous", detail="Repeated handoff identity or conflicting local records; no unique record match claimed.")
        elif not records:
            entry.update(status="unknown", detail="The pair appears in the handoff but no corresponding local observation was found.")
        else:
            line = records[0]["line"]
            entry.update(status="matched", output_index=pair[1],
                         report_line=line if type(line) is int and line > 0 else None,
                         detail="Pair included in this submission and found in the local report. Mapping support is not verified.")
        entries.append(entry)
    return {"schema_version": 1, "submitted_observation_count": sum(submitted.values()),
            "citations": entries, "no_citations_returned": not entries,
            "mapping_support": "not_assessed", "mapping_citation_completeness": "not_assessed"}


def literal(text):
    text = m.terminal_text(str(text))
    fence = "`" * max(3, 1 + max([len(x) for x in re.findall(r"`+", text)] or [0]))
    return fence + "text\n" + text + "\n" + fence


def render(checks, folder, hashes):
    lines = ["## Local evidence references (runner checks)",
             "Open `handoff.submitted.md` beside this reply to see the exact evidence sent: run/probe "
             "metadata, detector results, response availability and bounded input excerpts. "
             f"Recognized sampled observations: {checks['submitted_observation_count']}.",
             "Submitted handoff SHA-256: " + hashes["atlas_handoff.md"],
             "Original local report (not sent to ATLAS):", literal(folder / "scan.report.jsonl"),
             "Report SHA-256 at submission: " + hashes["scan.report.jsonl"],
             "Line numbers below are 1-based; output indexes are 0-based. Match the attempt UUID and "
             "output index in that JSONL record. If the file has changed, locate the original with the recorded hash.",
             "A matching citation establishes that the record exists. The analyst decides whether it supports "
             "the mapping. Only pairs in the requested citation format are checked; mapping coverage and "
             "the agent's rationale are not automatically assessed. Any proposed mapping without such a pair "
             "is missing a checkable citation."]
    if checks["no_citations_returned"]:
        lines.append("Missing citations: no checkable observation pairs were returned. No record match is claimed. "
                     "This is allowed for an insufficient-evidence answer; review any proposed mapping for missing citations.")
    for number, entry in enumerate(checks["citations"], 1):
        lines.extend([f"### Citation {number}: {entry['status']}", literal(entry["citation"]), entry["detail"]])
        if entry["status"] == "matched":
            location = f"line {entry['report_line']}" if entry["report_line"] else "line number unavailable; find the attempt UUID"
            lines.append(f"In the report above: {location}, output index {entry['output_index']}.")
    return "\n\n".join(lines)
