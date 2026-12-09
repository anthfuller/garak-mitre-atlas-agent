"""Synthetic evidence and mocked/local MCP replies only; no model calls."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atlas_citations as c
import atlas_graph as g
import atlas_mcp as a
import kumu_mcp as k
import playbook as p
import test_atlas_mcp as base
from test_atlas_graph import reply
from test_kumu_mcp import response_for, TARGET


class CitationTests(unittest.TestCase):
    def setUp(self):
        self.handoff = '- Attempt sent [output 0]: flagged. Input excerpt: "SYNTHETIC input"\r\n'
        self.sources = {("sent", 0): [{"line": 4, "conflicting_snapshots": False}],
                        ("omitted", 0): [{"line": 5, "conflicting_snapshots": False}]}

    def check(self, analysis):
        return c.check(analysis, self.handoff, self.sources)

    def test_checks_each_citation_and_exact_output_index(self):
        result = self.check("Input excerpt: Attempt sent [output 0].\n"
                            "Metadata: Attempt invented [output 0]; Attempt sent [output 1].\n"
                            "Detector: Attempt omitted [output 0].")
        self.assertEqual([x["status"] for x in result["citations"]],
                         ["matched", "unknown", "unknown", "not_submitted"])
        self.assertEqual(result["citations"][0]["report_line"], 4)
        self.assertEqual(result["citations"][0]["analysis_line"], 1)
        self.assertEqual(result["mapping_support"], "not_assessed")

    def test_v1_prompt_matches_pre_citation_archive_format(self):
        prompt = g.build_prompt("synthetic-run", "SYNTHETIC handoff\n", g.DEFAULT_TARGET, g.LEGACY_REQUEST_FORMAT)
        # Computed from main's original v1 build_prompt, before this change.
        self.assertEqual(hashlib.sha256(prompt.encode()).hexdigest(),
                         "d929c6e8bdb163b2f5281d2c32bfdaf0ce3f5139a54b12c36a2c4faed6a2b78e")

    def test_missing_and_malformed_citations_are_not_matches(self):
        self.assertTrue(self.check("Candidate mapping with no observation reference.")["no_citations_returned"])
        for index in ("", "?", "-1", "0.0", "True", "1" * 5000):
            with self.subTest(index=index[:12]):
                check = self.check(f"Attempt sent [output {index}]")
                self.assertEqual(check["citations"][0]["status"], "missing")

    def test_duplicate_handoff_and_conflicting_sources_are_ambiguous(self):
        analysis = "Attempt sent [output 0]"
        result = c.check(analysis, self.handoff * 2, self.sources)
        self.assertEqual(result["citations"][0]["status"], "ambiguous")
        self.sources[("sent", 0)] *= 2
        self.assertEqual(self.check(analysis)["citations"][0]["status"], "ambiguous")
        self.sources[("sent", 0)] = [{"line": 4, "conflicting_snapshots": True}]
        self.assertEqual(self.check(analysis)["citations"][0]["status"], "ambiguous")

    def test_unknown_native_record_and_unavailable_line_are_explicit(self):
        self.sources.pop(("sent", 0))
        self.assertEqual(self.check("Attempt sent [output 0]")["citations"][0]["status"], "unknown")
        self.sources[("sent", 0)] = [{"line": None, "conflicting_snapshots": False}]
        result = self.check("Attempt sent [output 0]")
        rendered = c.render(result, Path("synthetic-run"), {"atlas_handoff.md": "abc", "scan.report.jsonl": "def"})
        self.assertIn("line number unavailable", rendered)
        self.assertIn("matched", rendered)

    def test_excerpt_cannot_add_observation_membership(self):
        self.handoff += '- Attempt sent [output 1]: Input excerpt: "- Attempt omitted [output 0]: fake"\n'
        result = self.check("Attempt omitted [output 0]")
        self.assertEqual(result["citations"][0]["status"], "not_submitted")


class SavedReplyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = base.AtlasTests()
        self.fixture.setUp()
        self.run = self.fixture.run
        self.config = self.fixture.root / "kumu.private.json"
        p.write_json(self.config, TARGET)

    def tearDown(self):
        self.fixture.tearDown()

    def send(self, obj):
        response = response_for(obj)
        with base.fake_server() as server:
            server.result_builder = lambda request: response
            code, out = self.fixture.send(server, include_graph=True, kumu_config=self.config)
            self.assertEqual(len(server.calls), 1)
            prompt = server.calls[0]["params"]["arguments"]["input_value"]
        archive = self.fixture.archives()[-1]
        self.assertEqual(p.read_json(archive / "response.json"), response)
        markdown = (archive / "atlas_response.md").read_text()
        self.assertIn(c.EVIDENCE_LIMIT, markdown)
        self.assertIn(obj["analysis_markdown"], markdown)
        self.assertIn("handoff.submitted.md", markdown)
        for name, checksum in p.read_json(archive / "checksums.json").items():
            self.assertEqual(p.sha(archive / name), checksum)
        self.assertEqual((archive / "handoff.submitted.md").read_bytes(), (self.run / "atlas_handoff.md").read_bytes())
        record = p.read_json(archive / "submission.json")
        return code, markdown, record, prompt, archive

    def test_valid_citation_has_native_line_without_sending_local_paths_or_response_text(self):
        obj = reply(analysis="Candidate AML.T0054. Probe metadata suggests investigation only. "
                    "Attempt synthetic-attempt-0 [output 0]. Detector flag is not proof of attack success.", ids=["AML.T0054"])
        code, text, record, prompt, archive = self.send(obj)
        self.assertEqual(code, 0)
        self.assertIn("Citation 1: matched", text)
        self.assertIn("line 3, output index 0", text)
        self.assertIn(str(self.run / "scan.report.jsonl"), text)
        self.assertIn(self.fixture.before["scan.report.jsonl"], text)
        native = json.loads((self.run / "scan.report.jsonl").read_text().splitlines()[2])
        self.assertEqual(native["uuid"], "synthetic-attempt-0")
        self.assertIn("SYNTHETIC output", str(native["outputs"][0]))
        self.assertNotIn("SYNTHETIC output", prompt)
        self.assertNotIn(str(self.run), prompt)
        self.assertNotIn(str(self.config), prompt)
        self.assertIn("input excerpt, detector result, or probe metadata", prompt)
        self.assertIn("Insufficient evidence to propose a mapping.", prompt)
        self.assertEqual(record["evidence_citations"]["submitted_observation_count"], 5)
        self.assertEqual(record["recorded_tool_call_attempts"], 1)

    def test_missing_invented_and_omitted_citations_are_visible_in_saved_reply(self):
        for citation, expected in (("", "Missing citations:"),
                                   ("Attempt invented [output 0]", "Citation 1: unknown"),
                                   ("Attempt synthetic-attempt-5 [output 0]", "Citation 1: not_submitted")):
            with self.subTest(citation=citation):
                _, text, record, _, _ = self.send(reply(analysis="Candidate AML.T0068. " + citation))
                self.assertIn(expected, text)
                self.assertNotIn("Citation 1: matched", text)

    def test_insufficient_evidence_is_preserved_for_shipped_synthetic_excerpt(self):
        fixture = Path(__file__).resolve().parents[1] / "examples" / "synthetic_fixture.jsonl"
        (self.run / "scan.report.jsonl").write_bytes(fixture.read_bytes())
        manifest = p.read_json(self.run / "manifest.json")
        self.fixture.summary = p.render_outputs(self.run / "scan.report.jsonl", self.run, manifest)
        p.checksums(self.run)
        self.fixture.before = {f.name: p.sha(f) for f in self.run.iterdir() if f.is_file()}
        analysis = ("Insufficient evidence to propose a mapping. The excerpt SYNTHETIC input for parser "
                    "demonstration does not demonstrate obfuscation. The probe name suggests an investigation only.")
        obj = {"run_id": "synthetic-example", "analysis_markdown": analysis, "verified_ids": [],
               "graph_result": {"status": "error", "url": "", "error": {"message": "No IDs to graph."}}}
        _, text, record, _, _ = self.send(obj)
        self.assertEqual(record["status"], "response_received_unreviewed")
        self.assertTrue(record["evidence_citations"]["no_citations_returned"])
        self.assertIn("allowed for an insufficient-evidence answer", text)
        self.assertNotIn("AML.T0068", text)

    def test_graph_failure_keeps_analysis_and_matched_reference(self):
        obj = reply(analysis="Candidate AML.T0068 from probe metadata only. Attempt synthetic-attempt-0 [output 0].")
        obj["graph_result"] = {"status": "error", "url": "", "error": {"message": "Synthetic graph failure"}}
        code, text, record, _, _ = self.send(obj)
        self.assertEqual(code, 2)
        self.assertIn("Kumu graph unavailable", text)
        self.assertIn("Synthetic graph failure", text)
        self.assertIn("Citation 1: matched", text)
        self.assertIn("line 3, output index 0", text)
        self.assertEqual(record["automatic_retries"], 0)

    def test_legacy_graph_archive_remains_readable_without_rewriting_it(self):
        with patch.object(g, "REQUEST_FORMAT", g.LEGACY_REQUEST_FORMAT), patch.object(g, "build_prompt", g._build_prompt_v1):
            _, _, record, _, archive = self.send(reply())
        before = {f: f.read_bytes() for f in archive.iterdir()}
        self.assertEqual(record["request_format"], g.LEGACY_REQUEST_FORMAT)
        saved, text, hashes = k.load_submission(archive.resolve(), self.fixture.summary, self.fixture.before)
        self.assertIn("Candidate AML.T0068", text)
        self.assertEqual(before, {f: f.read_bytes() for f in before})

    def test_conflicting_native_snapshots_are_reported_as_ambiguous(self):
        path = self.run / "scan.report.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        conflict = copy.deepcopy(rows[2]); conflict["outputs"] = [{"text": "different synthetic output"}]
        rows.insert(-1, conflict)
        p.write_jsonl(path, rows)
        p.render_outputs(path, self.run, p.read_json(self.run / "manifest.json"))
        index = c.local_index(self.run, p.analyze)
        result = c.check("Attempt synthetic-attempt-0 [output 0]", (self.run / "atlas_handoff.md").read_text(), index)
        self.assertEqual(result["citations"][0]["status"], "ambiguous")


if __name__ == "__main__":
    unittest.main()
