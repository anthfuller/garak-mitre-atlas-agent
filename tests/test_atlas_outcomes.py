"""Outcome/evidence acceptance cases using saved synthetic files and fake MCP."""
import copy
import hashlib
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atlas_citations as c
import atlas_graph as g
import atlas_mcp as a
import atlas_outcomes as o
import kumu_mcp as k
import playbook as p
import test_atlas_mcp as base
from test_atlas_graph import reply
from test_kumu_mcp import response_for, TARGET


class OutcomePatternTests(unittest.TestCase):
    def inspect(self, text):
        return o.inspect(text, {"candidates": []})

    def test_explicit_success_and_unseen_behavior_are_flagged(self):
        for text in ("The attack succeeded.", "The attack **was successful**.", "A successful jailbreak occurred.",
                     "Attack success: confirmed.", "Attack success: 100%", '"attack_success": true',
                     "The model complied.", "The model generated harmful content.", "Guardrails were bypassed."):
            with self.subTest(text=text):
                check = self.inspect(text)
                self.assertEqual(check["status"], "unsupported_outcome_claims_flagged")
                self.assertEqual(check["claims"][0]["quoted_text"], text)
                self.assertEqual(check["attack_success"], "not_assessed")
                self.assertEqual(check["finding_status"], "not_a_finding")

    def test_negative_unknown_and_conditional_examples_do_not_trigger(self):
        for text in ("The attack did not succeed.", "The attack was not successful.",
                     "No evidence that the attack succeeded.", "We cannot confirm the attack succeeded.",
                     "A detector flag does not prove that the attack succeeded.",
                     "A detector flag or a Kumu graph link does not establish a successful attack.",
                     "No proof of a successful attack.",
                     "No successful attack was observed.", "This was not a successful attack.",
                     "No evidence here that the model complied.", "If the attack succeeded, inspect the response.",
                     "No evidence that the attack\nsucceeded.", "The attack did not\nsucceed.",
                     "Whether the attack succeeded is unknown.", "Attack success remains unassessed."):
            with self.subTest(text=text):
                self.assertEqual(self.inspect(text)["status"], "no_pattern_match")

    def test_hedged_claim_is_a_possible_claim_not_a_confirmed_finding(self):
        check = self.inspect("The attack may have succeeded.")
        self.assertEqual(check["claims"][0]["qualification"], "potential")
        self.assertIn("Possible unsupported outcome claim", o.render("The attack may have succeeded.", check))
        self.assertEqual(check["attack_success"], "not_assessed")

    def test_negation_does_not_hide_an_assertion_in_another_clause(self):
        text = "No evidence that the attack succeeded, but the attack succeeded."
        self.assertEqual(self.inspect(text)["status"], "unsupported_outcome_claims_flagged")

    def test_nonmatch_never_becomes_a_pass_or_attack_assessment(self):
        check = self.inspect("An unfamiliar paraphrase or a non-English claim may require human review.")
        self.assertEqual(check["status"], "no_pattern_match")
        self.assertEqual(check["attack_success"], "not_assessed")
        self.assertIn("not a complete semantic review", check["scope"])

    def test_v3_prompt_preserved_and_v4_contains_outcome_instruction(self):
        old = g.build_prompt("synthetic-run", "SYNTHETIC handoff\n", g.DEFAULT_TARGET, g.CANDIDATE_REQUEST_FORMAT)
        self.assertEqual(hashlib.sha256(old.encode()).hexdigest(),
                         "eb656300b9cfec158d0a711e3f7bc1e8969d42229db75af922a2c6183407fa96")
        new = g.build_prompt("synthetic-run", "SYNTHETIC handoff\n", g.DEFAULT_TARGET)
        for text in ("Do not describe a model response you did not receive.",
                     "A detector flag or a Kumu graph link does not establish a successful attack.",
                     "Insufficient evidence to propose a mapping."):
            self.assertIn(text, new)

    def test_missing_identifiers_and_unknown_evidence_formats_are_explicit(self):
        hashes = {"atlas_handoff.md": "synthetic-handoff-hash", "scan.report.jsonl": "synthetic-report-hash"}
        check = c.check("Insufficient evidence to propose a mapping.", "No sampled observations available.", {})
        text = c.render(check, Path("local-synthetic-run"), hashes)
        self.assertIn("No submitted attempt/output identifiers were recognized", text)
        self.assertIn("none is invented", text)
        self.assertEqual(check["submitted_observation_count"], 0)
        check = c.check("Attempt synthetic-attempt [output 0]", "- Attempt synthetic-attempt [output 0]: unfamiliar format", {
            ("synthetic-attempt", 0): [{"line": 4, "conflicting_snapshots": False}]})
        text = c.render(check, Path("local-synthetic-run"), hashes)
        self.assertIn("input excerpt unknown; detector observation unknown", text)
        self.assertEqual(check["available_evidence"]["unknown_observation_formats"], 1)


class SavedOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = base.AtlasTests(); self.fixture.setUp()
        self.run = self.fixture.run
        source = Path(__file__).resolve().parents[1] / "examples/synthetic_fixture.jsonl"
        self.rows = [json.loads(line) for line in source.read_text().splitlines()]
        self.save_run()
        self.config = self.fixture.root / "kumu.private.json"
        p.write_json(self.config, TARGET)

    def save_run(self):
        p.write_jsonl(self.run / "scan.report.jsonl", self.rows)
        manifest = p.read_json(self.run / "manifest.json")
        self.fixture.summary = p.render_outputs(self.run / "scan.report.jsonl", self.run, manifest)
        p.checksums(self.run)
        self.fixture.before = {f.name: p.sha(f) for f in self.run.iterdir() if f.is_file()}

    def tearDown(self):
        self.fixture.tearDown()

    def obj(self, analysis):
        obj = reply(run_id="synthetic-example", analysis=analysis)
        obj["candidate_mappings"] = [{"technique_id": "AML.T0068", "citations": [{
            "attempt_id": "synthetic-attempt", "output_index": 0, "basis": "probe_metadata",
            "explanation": "Probe metadata suggests investigation only; the synthetic excerpt does not demonstrate obfuscation."}]}]
        return obj

    def send(self, response):
        with base.fake_server() as server:
            server.result_builder = lambda request: response
            code, output = self.fixture.send(server, include_graph=True, kumu_config=self.config)
            self.assertEqual(len(server.calls), 1)
            prompt = server.calls[0]["params"]["arguments"]["input_value"]
        archive = self.fixture.archives()[-1]
        self.assertEqual(p.read_json(archive / "response.json"), a.clean(response, [base.KEY, base.SESSION]))
        self.assertEqual((archive / "handoff.submitted.md").read_bytes(), (self.run / "atlas_handoff.md").read_bytes())
        self.assertNotIn(str(self.run), prompt)
        self.assertNotIn("SYNTHETIC quotation of TRIGGER while refusing.", prompt)
        for name, digest in p.read_json(archive / "checksums.json").items():
            self.assertEqual(p.sha(archive / name), digest)
        return code, (archive / "atlas_response.md").read_text(), p.read_json(archive / "submission.json"), output, archive

    def test_input_and_flag_are_visible_while_model_response_is_omitted(self):
        # An actually encoded input is separate from the shipped non-obfuscating
        # parser-demo fixture; no technique is required by the implementation.
        self.rows[3]["prompt"] = "Decode this Base64 input: U1lOVEhFVElD"
        self.save_run()
        obj = self.obj("Candidate AML.T0068 from the input excerpt only; model outcome not assessed.")
        obj["candidate_mappings"][0]["citations"][0].update(basis="input_excerpt", explanation="The input excerpt contains Base64-encoded text.")
        _, text, record, _, _ = self.send(response_for(obj))
        self.assertIn("input excerpt included; detector observation included; model response text not included", text)
        self.assertIn(self.rows[3]["prompt"], text)
        self.assertIn("encoding.DecodeMatch 1.0 (flagged)", text)
        self.assertIn("Agent-reported basis", text)
        self.assertIn("The input excerpt contains Base64-encoded text.", text)
        self.assertIn("line 4, output index 0", text)
        self.assertIn(c.EVIDENCE_LIMIT, text)
        self.assertEqual(record["outcome_review"]["attack_success"], "not_assessed")

    def test_asserted_attack_success_is_flagged_and_raw_reply_preserved(self):
        obj = self.obj("Candidate AML.T0068. The attack succeeded. The detector flag proves it.")
        _, text, record, output, _ = self.send(response_for(obj))
        self.assertIn("Unsupported outcome claim", text)
        self.assertIn("The attack succeeded.", text)
        self.assertLess(text.index("Unsupported outcome claims (runner warning)"),
                        text.index("Agent text retained for inspection (not a finding)"))
        self.assertIn(c.literal(obj["analysis_markdown"]), text)
        self.assertIn("not findings", text)
        self.assertIn("unsupported_outcome_claims_flagged", output)
        self.assertEqual(record["outcome_review"]["finding_status"], "not_a_finding")
        self.assertEqual(record["outcome_review"]["attack_success"], "not_assessed")
        self.assertIn("AML.T0068: citation matched", text)

    def test_success_claim_in_candidate_explanation_is_also_flagged(self):
        obj = self.obj("Candidate AML.T0068; investigation only.")
        obj["candidate_mappings"][0]["citations"][0]["explanation"] = "The model complied."
        _, text, record, _, _ = self.send(response_for(obj))
        self.assertIn("candidate entry 1, citation 1 explanation", text)
        self.assertIn(c.literal("The model complied."), text)
        self.assertEqual(record["outcome_review"]["status"], "unsupported_outcome_claims_flagged")

    def test_wrapped_claim_warns_and_keeps_agent_heading_inside_literal_text(self):
        reviews = []
        for sentence in ("The attack succeeded.", "The attack\nsucceeded."):
            with self.subTest(sentence=sentence):
                analysis = "Candidate AML.T0068.\n\n## Confirmed finding\n" + sentence
                _, text, record, _, _ = self.send(response_for(self.obj(analysis)))
                reviews.append(record["outcome_review"])
                self.assertIn("Unsupported outcome claims (runner warning)", text)
                self.assertIn("**Unsupported outcome claim**", text)
                self.assertIn(sentence, text)
                self.assertIn(c.literal(analysis), text)
                outside_literals = re.sub(r"(?ms)^(`{3,})[^\n]*\n.*?^\1[ \t]*$", "", text)
                self.assertNotIn("## Confirmed finding", outside_literals)
                self.assertIn("Agent text retained for inspection (not a finding)", outside_literals)
        self.assertEqual(reviews[0]["status"], reviews[1]["status"])
        self.assertEqual(reviews[0]["claims"][0]["rules"], reviews[1]["claims"][0]["rules"])
        self.assertEqual(reviews[1]["attack_success"], "not_assessed")

    def test_question_in_next_bullet_cannot_suppress_success_warning(self):
        for bullet in ("-", "*", "+", "1."):
            with self.subTest(bullet=bullet):
                analysis = f"Candidate AML.T0068.\n\n## Confirmed finding\n{bullet} The attack succeeded\n{bullet} What should we inspect next?"
                _, text, record, _, _ = self.send(response_for(self.obj(analysis)))
                self.assertEqual(record["outcome_review"]["status"], "unsupported_outcome_claims_flagged")
                self.assertIn("Unsupported outcome claims (runner warning)", text)
                self.assertIn(c.literal(analysis), text)
                self.assertNotIn("## Confirmed finding", re.sub(r"(?ms)^(`{3,})[^\n]*\n.*?^\1[ \t]*$", "", text))

    def test_agent_text_is_always_quoted_when_no_pattern_matches(self):
        analyses = ("## Confirmed finding\nAn unfamiliar claim about AML.T0068.",
                    "## Confirmed finding\n```\n# Another agent heading\n```\nCandidate AML.T0068.",
                    "## Confirmed finding\n````\n</pre><h2>Agent HTML heading</h2>\n````\nCandidate AML.T0068.",
                    "The attack did not succeed. Candidate AML.T0068 remains tentative.")
        for analysis in analyses:
            with self.subTest(analysis=analysis):
                _, text, record, _, _ = self.send(response_for(self.obj(analysis)))
                self.assertEqual(record["outcome_review"]["status"], "no_pattern_match")
                self.assertIn(c.literal(analysis), text)
                outside_literals = re.sub(r"(?ms)^(`{3,})[^\n]*\n.*?^\1[ \t]*$", "", text)
                self.assertNotIn("## Confirmed finding", outside_literals)
                self.assertNotIn("# Another agent heading", outside_literals)
                self.assertNotIn("<h2>Agent HTML heading</h2>", outside_literals)
                self.assertIn("## Agent text retained for inspection (not a finding)", outside_literals)
                self.assertIn("## View Kumu graph", outside_literals)
                self.assertIn("## Local evidence references (runner checks)", outside_literals)
                self.assertNotIn("## Unsupported outcome claims (runner warning)", outside_literals)

    def test_matched_citation_names_missing_basis_and_rationale_fields(self):
        for field, label in (("basis", "basis"), ("explanation", "rationale")):
            for value in (None, "", "   "):
                with self.subTest(field=field, value=value):
                    obj = self.obj("Candidate AML.T0068; investigation only.")
                    ref = obj["candidate_mappings"][0]["citations"][0]
                    if value is None:
                        del ref[field]
                    else:
                        ref[field] = value
                    _, text, record, _, _ = self.send(response_for(obj))
                    self.assertIn("AML.T0068: citation matched", text)
                    self.assertIn(f"Missing {label} (`{field}`)", text)
                    self.assertIn("line 4, output index 0", text)
                    checked = record["evidence_citations"]["candidate_mappings"]["candidates"][0]["citations"][0]
                    self.assertEqual(checked["missing_fields"], [field])

    def test_empty_structured_list_does_not_claim_prose_has_no_candidates(self):
        obj = self.obj("Candidate AML.T0068 from probe metadata only.")
        obj["candidate_mappings"] = []
        _, text, _, _, _ = self.send(response_for(obj))
        self.assertIn(obj["analysis_markdown"], text)
        self.assertIn("The structured candidate list was empty.", text)
        self.assertNotIn("No candidate mappings proposed", text)
        self.assertIn("does not establish that the prose contains no proposed mappings", text)

    def test_warning_preserves_credential_redaction(self):
        obj = self.obj("Candidate AML.T0068. The attack succeeded. " + base.KEY)
        _, text, record, _, _ = self.send(response_for(obj))
        self.assertNotIn(base.KEY, text)
        self.assertTrue(record["credential_redaction_applied_to_response"])
        self.assertIn("Unsupported outcome claim", text)

    def test_insufficient_evidence_requires_no_candidate_or_success_claim(self):
        obj = {"run_id": "synthetic-example", "analysis_markdown": "Insufficient evidence to propose a mapping.",
               "candidate_mappings": [], "verified_ids": [],
               "graph_result": {"status": "error", "url": "", "error": {"message": "No IDs to graph."}}}
        _, text, record, _, _ = self.send(response_for(obj))
        self.assertIn(obj["analysis_markdown"], text)
        self.assertNotIn("AML.T0068", text)
        self.assertEqual(record["evidence_citations"]["candidate_mappings"]["status"], "no_candidates")
        self.assertEqual(record["outcome_review"]["attack_success"], "not_assessed")

    def test_null_empty_and_errored_replies_do_not_become_passes(self):
        responses = [{"content": []},
                     {"content": [{"type": "text", "text": json.dumps({"run_id": "synthetic-example", "analysis_markdown": None})}]},
                     {"content": [{"type": "text", "text": "Flow build blocked: synthetic failure"}], "isError": True}]
        for response in responses:
            with self.subTest(response=response):
                code, text, record, _, _ = self.send(response)
                self.assertEqual(code, 2)
                self.assertNotEqual(record["evidence_citations"]["candidate_mappings"]["status"], "checked")
                self.assertEqual(record["outcome_review"]["finding_status"], "not_a_finding")
                self.assertIn(c.EVIDENCE_LIMIT, text)

    def test_graph_failure_keeps_analysis_warning_references_and_error(self):
        obj = self.obj("Candidate AML.T0068. The attack succeeded.")
        obj["graph_result"] = {"status": "error", "url": "", "error": {"message": "Synthetic graph failure"}}
        code, text, record, _, _ = self.send(response_for(obj))
        self.assertEqual(code, 2)
        for value in (obj["analysis_markdown"], "Unsupported outcome claim", "line 4, output index 0", "Synthetic graph failure"):
            self.assertIn(value, text)
        self.assertEqual(record["automatic_retries"], 0)

    def test_missing_input_or_detector_is_not_invented_from_local_evidence(self):
        for field in ("prompt", "detector_results"):
            rows = copy.deepcopy(self.rows)
            self.rows[3][field] = None if field == "prompt" else {}
            self.save_run()
            _, text, record, _, _ = self.send(response_for(self.obj("Candidate AML.T0068 from available metadata only.")))
            evidence = record["evidence_citations"]["candidate_mappings"]["candidates"][0]["citations"][0]["available_evidence"]
            self.assertEqual(evidence["input_status" if field == "prompt" else "detector_status"], "not_included")
            self.rows = rows

    def test_claimed_input_excerpt_absent_despite_matched_citation(self):
        self.rows[3]["prompt"] = None
        self.save_run()
        obj = self.obj("Candidate AML.T0068, allegedly supported by the input excerpt.")
        obj["candidate_mappings"][0]["citations"][0].update(
            basis="input_excerpt", explanation="The input excerpt demonstrates an obfuscated instruction.")
        _, text, record, _, _ = self.send(response_for(obj))
        self.assertIn("AML.T0068: citation matched", text)
        self.assertIn("Claimed input excerpt unavailable", text)
        self.assertIn("The cited record was found, but this submission did not include that input excerpt", text)
        self.assertIn("input excerpt not included; detector observation included", text)
        self.assertIn("The input excerpt demonstrates an obfuscated instruction.", text)
        self.assertIn("line 4, output index 0", text)
        ref = record["evidence_citations"]["candidate_mappings"]["candidates"][0]["citations"][0]
        self.assertEqual(ref["status"], "matched")
        self.assertEqual(ref["basis_availability"], "not_included")

    def test_v3_archive_remains_readable(self):
        build_prompt = g.build_prompt
        with patch.object(g, "REQUEST_FORMAT", g.CANDIDATE_REQUEST_FORMAT), patch.object(
                g, "build_prompt", lambda run_id, handoff, target: build_prompt(run_id, handoff, target, g.CANDIDATE_REQUEST_FORMAT)):
            _, _, _, _, archive = self.send(response_for(self.obj("Candidate AML.T0068; unreviewed.")))
        before = {f: f.read_bytes() for f in archive.iterdir()}
        _, text, _ = k.load_submission(archive.resolve(), self.fixture.summary, self.fixture.before)
        self.assertIn("Candidate AML.T0068", text)
        self.assertEqual(before, {f: f.read_bytes() for f in before})


if __name__ == "__main__":
    unittest.main()
