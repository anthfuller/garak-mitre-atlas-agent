"""Resolve explicit observation citations locally; never assess mapping support."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import re

import atlas_mcp as m

EVIDENCE_LIMIT = "The handoff did not include model response text. Attack success remains unassessed."
INLINE_REQUEST_INSTRUCTIONS = (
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
REQUEST_INSTRUCTIONS = (
    "Include candidate_mappings as a JSON array in the reply object. List EVERY proposed technique "
    "mapping exactly once, using entries of the form {\"technique_id\": \"<canonical AML technique ID>\", "
    "\"citations\": [{\"attempt_id\": \"<exact sampled attempt ID>\", \"output_index\": 0, "
    "\"basis\": \"probe_metadata\", \"explanation\": \"<what this observation supports>\"}]}. "
    "The output_index must be a nonnegative JSON integer. For each citation, choose basis from "
    "input_excerpt, detector_result, or probe_metadata and explain the support. Include all cited "
    "observations in the entry for that candidate; do not share citations implicitly between candidates. "
    "Keep these entries consistent with analysis_markdown and include each candidate ID in the analysis. "
    "Only proposed mappings belong in candidate_mappings, not rejected or contextual IDs. If no mapping "
    "is proposed, return candidate_mappings: [] and explain why in analysis_markdown; insufficient evidence "
    "is valid. Never invent a citation to fill an entry.\n\n"
) + INLINE_REQUEST_INSTRUCTIONS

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


def submitted_pairs(handoff):
    submitted = defaultdict(list)
    for line in handoff.splitlines():
        match = HANDOFF_PAIR.match(line)
        if match and (pair := pair_value(match)) is not None:
            submitted[pair].append(available_evidence(line[match.end():].strip()))
    return submitted


def available_evidence(text):
    """Inspect only the submitted observation line, not omitted local evidence."""
    result = {"input_excerpt": None, "input_status": "unknown", "detector_observation": None,
              "detector_status": "unknown", "model_response_text": "not_included"}
    match = re.fullmatch(r"(.*?); (?:response recorded|no usable response recorded); behavior not assessed\.(.*)", text)
    if not match:
        return result
    detector, tail = match.groups()
    result["detector_status"] = "not_included" if detector == "detector result unavailable (unscorable)" else "included"
    if result["detector_status"] == "included":
        result["detector_observation"] = detector
    result["input_status"] = "not_included" if not tail.strip() else "unknown"
    if tail.strip().startswith("Input excerpt: "):
        try:
            excerpt, end = json.JSONDecoder().raw_decode(tail.strip()[len("Input excerpt: "):])
            if isinstance(excerpt, str) and excerpt.strip():
                result.update(input_status="included", input_excerpt=excerpt)
                result["input_truncated"] = tail.strip()[len("Input excerpt: ") + end:].strip() == "[cut]"
        except ValueError:
            pass
    return result


def resolve_pair(pair, submitted, sources):
    records = sources.get(pair, []) if pair is not None else []
    if pair is None:
        return {"status": "missing", "detail": "Missing a valid attempt ID/nonnegative output index; no record matched."}
    if not submitted[pair]:
        if records:
            return {"status": "not_submitted", "detail": "This pair exists locally but was omitted from this handoff; not a valid submission citation."}
        return {"status": "unknown", "detail": "This pair is absent from both the submitted observations and the local report."}
    if len(submitted[pair]) != 1 or len(records) > 1 or any(r["conflicting_snapshots"] for r in records):
        return {"status": "ambiguous", "detail": "Repeated handoff identity or conflicting local records; no unique record match claimed."}
    if not records:
        return {"status": "unknown", "detail": "The pair appears in the handoff but no corresponding local observation was found."}
    line = records[0]["line"]
    return {"status": "matched", "output_index": pair[1],
            "report_line": line if type(line) is int and line > 0 else None,
            "available_evidence": submitted[pair][0],
            "detail": "Pair included in this submission and found in the local report. Mapping support is not verified."}


def check(analysis, handoff, sources):
    """Check only cited pairs against this exact handoff and the native report."""
    submitted = submitted_pairs(handoff)
    entries = []
    for match in PAIR.finditer(analysis):
        entry = {"citation": match.group(), "analysis_line": analysis.count("\n", 0, match.start()) + 1}
        entry.update(resolve_pair(pair_value(match), submitted, sources))
        entries.append(entry)
    observations = [entry for entries in submitted.values() for entry in entries]
    inventory = {"input_excerpts_included": sum(x["input_status"] == "included" for x in observations),
                 "detector_observations_included": sum(x["detector_status"] == "included" for x in observations),
                 "unknown_observation_formats": sum("unknown" in (x["input_status"], x["detector_status"]) for x in observations),
                 "model_responses_included": 0}
    return {"schema_version": 3, "submitted_observation_count": len(observations), "available_evidence": inventory,
            "citations": entries, "no_inline_citations_returned": not entries,
            "mapping_support": "not_assessed", "candidate_list_completeness": "not_assessed"}


def check_candidates(response, run_id, handoff, sources):
    """Associate references only through explicit entries, never through prose."""
    import atlas_graph as graph
    _, _, _, envelopes, malformed = graph.extract_analysis(response)
    result = {"status": "unavailable", "candidates": [], "detail": "Candidate entries missing or ambiguous; per-mapping citations cannot be checked."}
    if malformed or len(envelopes) != 1:
        return result
    obj = envelopes[0][1]
    candidates = obj.get("candidate_mappings")
    if obj.get("run_id") != run_id or not isinstance(candidates, list):
        return result
    if not candidates:
        return {"status": "no_candidates", "candidates": [],
                "detail": "The structured candidate list was empty. This does not establish that the prose contains no proposed mappings. "
                          "Per-mapping citations cannot be checked from an empty list. Insufficient evidence is a valid outcome when no mapping is proposed."}
    submitted = submitted_pairs(handoff)
    counts = Counter(x.get("technique_id") for x in candidates
                     if isinstance(x, dict) and isinstance(x.get("technique_id"), str))
    result.update(status="checked", detail="Citation status is checked separately for each explicit candidate entry.")
    for number, candidate in enumerate(candidates, 1):
        candidate = candidate if isinstance(candidate, dict) else {}
        technique = candidate.get("technique_id")
        valid_id = isinstance(technique, str) and re.fullmatch(r"AML\.T[0-9]{4}(?:\.[0-9]{3})?", technique)
        checked = {"technique_id": technique if valid_id else None, "entry_number": number, "citations": []}
        refs = candidate.get("citations")
        for ref in refs if isinstance(refs, list) else []:
            ref = ref if isinstance(ref, dict) else {}
            attempt, index = ref.get("attempt_id"), ref.get("output_index")
            pair = (attempt, index) if isinstance(attempt, str) and attempt and type(index) is int and index >= 0 else None
            item = {"citation": f"Attempt {attempt} [output {index}]" if pair else "Invalid citation entry"}
            item.update(resolve_pair(pair, submitted, sources))
            for field in ("basis", "explanation"):
                if isinstance(ref.get(field), str):
                    item[field] = ref[field]
            item["missing_fields"] = [field for field in ("basis", "explanation") if not item.get(field, "").strip()]
            evidence_field = {"input_excerpt": "input_status", "detector_result": "detector_status"}.get(item.get("basis"))
            if evidence_field:
                item["basis_availability"] = item.get("available_evidence", {}).get(evidence_field, "unknown")
            checked["citations"].append(item)
        statuses = {x["status"] for x in checked["citations"]}
        if not valid_id:
            checked.update(status="missing", detail="Missing or invalid canonical technique_id; candidate identity cannot be checked.")
        elif counts[technique] > 1:
            checked.update(status="ambiguous", detail="Duplicate candidate entries; no unique citation assignment claimed.")
        elif not statuses:
            checked.update(status="missing", detail="No citation provided for this candidate.")
        else:
            # A valid reference must never hide another missing/invalid reference.
            checked["status"] = next((s for s in ("ambiguous", "missing", "not_submitted", "unknown") if s in statuses), "matched")
            checked["detail"] = ("All supplied citation pairs matched; mapping support is not verified."
                                  if statuses == {"matched"} else "One or more citations are unresolved; inspect the individual checks below.")
        result["candidates"].append(checked)
    return result


def literal(text):
    text = m.terminal_text(str(text))
    fence = "`" * max(3, 1 + max([len(x) for x in re.findall(r"`+", text)] or [0]))
    return fence + "text\n" + text + "\n" + fence


def render(checks, folder, hashes):
    lines = ["## Local evidence references (runner checks)",
             "Open `handoff.submitted.md` beside this reply to see the exact evidence sent. "
             f"Recognized sampled observations: {checks['submitted_observation_count']}.",
             f"Submitted sample inventory: {checks['available_evidence']['input_excerpts_included']} input excerpt(s), "
             f"{checks['available_evidence']['detector_observations_included']} detector observation(s), "
             f"{checks['available_evidence']['unknown_observation_formats']} observation format(s) not recognized. Model response text was not included.",
             "Submitted handoff SHA-256: " + hashes["atlas_handoff.md"],
             "Original local report (not sent to ATLAS):", literal(folder / "scan.report.jsonl"),
             "Report SHA-256 at submission: " + hashes["scan.report.jsonl"],
             "Line numbers below are 1-based; output indexes are 0-based. Match the attempt UUID and "
             "output index in that JSONL record. If the file has changed, locate the original with the recorded hash.",
             "A matching citation establishes that the record exists. The analyst decides whether it supports "
             "the mapping. Explicit candidate entries determine which citations belong to each mapping. "
             "The completeness of the agent's candidate list and the rationale are not inferred from prose."]
    candidate_checks = checks.get("candidate_mappings")
    if not checks["submitted_observation_count"]:
        lines.append("No submitted attempt/output identifiers were recognized. A local record reference cannot be established; none is invented.")
    if candidate_checks:
        lines.extend(["### Per-mapping citation status", candidate_checks["detail"]])
        for candidate in candidate_checks["candidates"]:
            label = candidate["technique_id"] or f"Candidate entry {candidate['entry_number']}"
            lines.extend([f"### {label}: citation {candidate['status']}", candidate["detail"]])
            for number, entry in enumerate(candidate["citations"], 1):
                lines.extend(render_citation(entry, f"Reference {number}: {entry['status']}"))
    if checks["citations"]:
        lines.extend(["### Inline citations", "These pair checks do not fill missing candidate entries or assign citations between mappings."])
    elif not candidate_checks or candidate_checks["status"] == "unavailable":
        lines.append("Missing citations: no checkable observation pairs were returned. No record match is claimed. "
                     "This is allowed for an insufficient-evidence answer; review any proposed mapping for missing citations.")
    for number, entry in enumerate(checks["citations"], 1):
        lines.extend(render_citation(entry, f"Citation {number}: {entry['status']}"))
    return "\n\n".join(lines)


def render_citation(entry, heading):
    lines = [f"#### {heading}", literal(entry["citation"]), entry["detail"]]
    if entry["status"] == "matched":
        location = f"line {entry['report_line']}" if entry["report_line"] else "line number unavailable; find the attempt UUID"
        lines.append(f"In the report above: {location}, output index {entry['output_index']}.")
        evidence = entry.get("available_evidence", {})
        lines.append("Evidence in this submitted observation: input excerpt " + evidence.get("input_status", "unknown").replace("_", " ")
                     + "; detector observation " + evidence.get("detector_status", "unknown").replace("_", " ")
                     + "; model response text not included.")
        for label, field in (("Submitted input excerpt (untrusted evidence)", "input_excerpt"),
                             ("Submitted detector observation", "detector_observation")):
            if evidence.get(field):
                lines.extend([label + ":", literal(evidence[field])])
                if field == "input_excerpt" and evidence.get("input_truncated"):
                    lines.append("This input excerpt was cut at the handoff limit; inspect the original locally.")
    for field in ("basis", "explanation"):
        if entry.get(field, "").strip():
            lines.extend(["Agent-reported " + field + " (unreviewed; not a finding):", literal(entry[field])])
    for field in entry.get("missing_fields", []):
        label = "basis" if field == "basis" else "rationale"
        lines.append(f"**Missing {label} (`{field}`):** no nonempty text was supplied for this citation. "
                     "Record identity and explanation of support are separate checks.")
    if entry.get("basis_availability") == "not_included":
        label = "input excerpt" if entry["basis"] == "input_excerpt" else "detector observation"
        lines.append(f"**Claimed {label} unavailable.** The cited record was found, but this submission did not include "
                     f"that {label}. A matched citation does not establish the agent's stated support.")
    elif entry.get("basis_availability") == "unknown":
        lines.append("Claimed evidence availability is unknown. The citation or submitted evidence format could not be resolved; "
                     "inspect the exact handoff before relying on the rationale.")
    return lines
