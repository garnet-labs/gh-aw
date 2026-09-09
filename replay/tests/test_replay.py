"""Offline assertion/safety tests. Passing these is NOT a Squid replay result."""
import importlib.util
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "replay"))
import assertions
import fixture
import manage
import publication
import capture


def query(name="healthy.allowed.replay.test", qtype=1):
    labels = b"".join(bytes([len(x)])+x.encode() for x in name.split(".")) + b"\0"
    return struct.pack("!6H", 1234, 0x0100, 1, 0, 0, 0) + labels + struct.pack("!HH", qtype, 1)


class FixtureWireTests(unittest.TestCase):
    def test_a_answer_is_only_local_fixture(self):
        data, event = fixture.reply(query(), {"scenario": "healthy"}, "primary")
        self.assertEqual(event["answer_ipv4"], "127.77.0.80")
        self.assertEqual(event["rcode"], 0)
        self.assertEqual(struct.unpack("!6H", data[:12])[3], 1)

    def test_aaaa_is_nodata_not_external(self):
        data, event = fixture.reply(query(qtype=28), {"scenario": "healthy"}, "primary")
        self.assertIsNone(event["answer_ipv4"])
        self.assertEqual(struct.unpack("!6H", data[:12])[3], 0)

    def test_primary_drops_fallback_answers(self):
        state = {"scenario": "silent"}
        self.assertIsNone(fixture.reply(query(), state, "primary")[0])
        self.assertIsNotNone(fixture.reply(query(), state, "fallback")[0])

    def test_both_resolvers_servfail_then_recover(self):
        for role in ("primary", "fallback"):
            self.assertEqual(fixture.reply(query(), {"scenario": "transient"}, role)[1]["rcode"], 2)
            self.assertEqual(fixture.reply(query(), {"scenario": "transient",
                                                     "recovered": True}, role)[1]["rcode"], 0)

    def test_unknown_name_nxdomain_without_forwarding(self):
        self.assertEqual(fixture.reply(query("outside.example"), {"scenario": "healthy"},
                                       "primary")[1]["rcode"], 3)

    def test_denied_fixture_would_answer_if_policy_leaked(self):
        # Avoid a vacuous denied control: denial must be Squid's ACL, not DNS.
        self.assertEqual(fixture.reply(query("denied.replay.test"), {"scenario": "healthy"},
                                       "primary")[1]["answer_ipv4"], "127.77.0.80")

    def test_malformed_question_rejected(self):
        for packet in (b"", b"\0"*11, query()[:15], b"\0"*12):
            with self.assertRaises(ValueError):
                fixture.parse_question(packet)

    def test_real_http_server_and_request_client_without_dns(self):
        # Real stdlib HTTP bytes on ephemeral loopback, not a Squid replay.
        # Only endpoint addresses/ports are redirected; protocol I/O is real.
        real_server = fixture.LocalHTTPServer
        real_connection = fixture.http.client.HTTPConnection
        servers, failures = [], []
        def server_factory(address, handler):
            self.assertEqual(address, (fixture.ADDR["http"], 80))
            server = real_server(("127.0.0.1", 0), handler)
            servers.append(server)
            return server
        def connection_factory(host, port, **kwargs):
            self.assertEqual((host, port), (fixture.ADDR["squid"], 3128))
            self.assertEqual(kwargs["source_address"], (fixture.ADDR["client"], 0))
            return real_connection("127.0.0.1", servers[0].server_port,
                                   timeout=2, source_address=("127.0.0.1", 0))
        def serve():
            try:
                fixture.serve_http()
            except BaseException as error:
                failures.append(error)
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            with patch.object(fixture, "ROOT", p), \
                 patch.object(fixture, "LocalHTTPServer", side_effect=server_factory), \
                 patch.object(fixture.socket, "getfqdn",
                              side_effect=AssertionError("fixture must not resolve hostnames")), \
                 patch.object(fixture.http.client, "HTTPConnection",
                              side_effect=connection_factory):
                worker = threading.Thread(target=serve, daemon=True)
                worker.start()
                try:
                    ready = p / "ground-truth/http.jsonl"
                    for _ in range(200):
                        if ready.exists() or failures:
                            break
                        time.sleep(.01)
                    self.assertEqual(failures, [])
                    self.assertTrue(ready.exists(), "real HTTP fixture did not become ready")
                    outcome = fixture.request("healthy.allowed.replay.test", "unit-http", 2)
                    self.assertEqual(outcome["status"], 200)
                    self.assertTrue(outcome["fixture_body"])
                    records = [json.loads(line) for line in ready.read_text().splitlines()]
                    self.assertEqual(records[0]["event"], "ready")
                    self.assertEqual(records[0]["port"], servers[0].server_port)
                    self.assertEqual(records[1]["host"], "healthy.allowed.replay.test")
                    self.assertEqual(records[1]["path"],
                                     "http://healthy.allowed.replay.test/unit-http")
                    client = json.loads((p / "client/requests.jsonl").read_text())
                    self.assertEqual(client["status"], 200)
                finally:
                    if servers:
                        if worker.is_alive():
                            servers[0].shutdown()
                        servers[0].server_close()
                    worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(failures, [])


class SafetyTests(unittest.TestCase):
    def args(self, ns="none", image="sha256:"+"a"*64):
        with patch.object(manage, "state", return_value={"id": "a"*16}):
            return manage.safe_container_args("ldr-"+"a"*16+"-test", ns, image)

    def test_immutable_images_only(self):
        for image in ("python:latest", "alpine:3.24", "ghcr.io/test@sha256:bad"):
            with self.assertRaises(ValueError):
                self.args(image=image)

    def test_no_host_bridge_or_arbitrary_namespace(self):
        for ns in ("host", "bridge", "default", "container:unowned-name"):
            with self.assertRaises(ValueError):
                self.args(ns)

    def test_caps_dropped_and_no_sensitive_mounts(self):
        args = self.args()
        self.assertEqual(args[args.index("--cap-drop")+1], "ALL")
        self.assertIn("no-new-privileges:true", args)
        self.assertIn("--read-only", args)
        for prohibited in ("--privileged", "--publish", "-p", "--cap-add", "--pid"):
            self.assertNotIn(prohibited, args)
        self.assertFalse(any("docker.sock" in x for x in args))

    def test_loopback_addresses_only(self):
        import ipaddress
        self.assertTrue(all(ipaddress.ip_address(v).is_loopback for v in fixture.ADDR.values()))
        self.assertEqual(fixture.ADDR, manage.PINS["namespace"])

    def test_shared_namespace_cannot_change_sysctl(self):
        args = self.args("container:"+"b"*64)
        self.assertNotIn("--sysctl", args)

    def test_cleanup_stops_children_before_anchor(self):
        calls = []
        anchor, child = "a"*64, "b"*64
        fake = {"id": "a"*16, "anchor": anchor,
                "containers": [{"id": child, "role": "client", "evidence": "unit-temp"}]}
        def docker(*args, **_):
            calls.append(args)
            return ""
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "state.json").write_text("{}")
            with patch.object(manage, "STATE", p / "state.json"), \
                 patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "state", return_value=fake), \
                 patch.object(manage, "owned", side_effect=[[anchor, child], []]), \
                 patch.object(manage, "docker", side_effect=docker), \
                 patch.object(manage, "inspect", return_value={"State": {"Running": False}}), \
                 patch.object(manage.shutil, "which", return_value="/docker"):
                self.assertTrue(manage.cleanup())
        removes = [c[1] for c in calls if c[0] == "rm"]
        self.assertEqual(removes, [child, anchor])

    def test_cleanup_retains_anchor_if_child_cannot_stop(self):
        calls = []
        anchor, child = "a"*64, "b"*64
        fake = {"id": "a"*16, "anchor": anchor, "containers": []}
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "state.json").write_text("{}")
            with patch.object(manage, "STATE", p / "state.json"), \
                 patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "state", return_value=fake), \
                 patch.object(manage, "owned", return_value=[anchor, child]), \
                 patch.object(manage, "docker", side_effect=lambda *a, **k: calls.append(a)), \
                 patch.object(manage, "inspect", return_value={"State": {"Running": True}}), \
                 patch.object(manage.shutil, "which", return_value="/docker"):
                self.assertFalse(manage.cleanup())
        self.assertFalse(any(c[0] == "rm" and c[1] == anchor for c in calls))

    def test_owned_requires_full_ids_and_no_trunc(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp) / "state.json"
            p.write_text("{}")
            with patch.object(manage, "STATE", p), \
                 patch.object(manage, "state", return_value={"id": "a"*16}), \
                 patch.object(manage, "docker", return_value="a"*64) as docker:
                self.assertEqual(manage.owned(), ["a"*64])
                self.assertIn("--no-trunc", docker.call_args.args)
            with patch.object(manage, "STATE", p), \
                 patch.object(manage, "state", return_value={"id": "a"*16}), \
                 patch.object(manage, "docker", return_value="a"*12):
                with self.assertRaises(RuntimeError):
                    manage.owned()

    def test_failed_discovery_never_reports_empty_complete(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "state.json").write_text("{}")
            with patch.object(manage, "STATE", p / "state.json"), \
                 patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "state", return_value={"anchor": "a"*64, "id": "a"*16, "containers": []}), \
                 patch.object(manage, "owned", side_effect=RuntimeError("listing failed")), \
                 patch.object(manage.shutil, "which", return_value="/docker"):
                self.assertFalse(manage.cleanup())
                report = json.loads(next(p.glob("cleanup-*.json")).read_text())
                self.assertFalse(report["complete"])
                self.assertTrue(report["discovery_failed"])


class EvidenceTests(unittest.TestCase):
    def test_missing_evidence_fails_behavior_not_fake_pass(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            result = assertions.cell_verdict(Path(temp), "corrected", "silent")
            self.assertEqual(result["verdict"], "fail")

    def test_metadata_only_profile_never_unblocks_abc(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "garnet").mkdir()
            (p / "garnet/jibril.profile.json").write_text('{"metadata":{"run_id":"unit-only"}}')
            c = assertions.capture_verdict(p)
            self.assertEqual(c["availability"], "json_present_unvalidated")
            self.assertEqual(c["abc_evaluation"], "blocked")
            self.assertEqual(c["diagnostic_utility"], "unassessed")
            self.assertFalse(c["capture_prerequisites_pass"])

    def test_missing_profile_is_not_empty_success(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            self.assertEqual(assertions.capture_verdict(Path(temp))["availability"], "missing")

    def test_native_logs_cannot_be_replaced_by_dns_fixture(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "ground-truth").mkdir()
            (p / "ground-truth/primary.jsonl").write_text('{"rcode":0,"event":"response_sent"}\n')
            result = assertions.cell_verdict(p, "parent", "healthy")
            self.assertIn("missing native Squid access log (not fixture substitute)", result["errors"])


class PinnedSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (ROOT / "upstream/corrected/src/squid/config-generator.ts").exists():
            raise unittest.SkipTest("pinned source checkouts absent; source-generation test NOT run")
        subprocess.run(["node", str(ROOT / "replay/generate.cjs")],
                       check=True, capture_output=True)

    def test_actual_generated_dns_directives(self):
        conf = {v: (ROOT / f"evidence/configs/{v}.conf").read_text()
                for v in ("parent", "initial", "corrected")}
        self.assertNotRegex(conf["parent"], r"(?m)^negative_dns_ttl ")
        self.assertRegex(conf["initial"], r"(?m)^dns_timeout 5 seconds$")
        self.assertRegex(conf["initial"], r"(?m)^negative_dns_ttl 1 seconds$")
        self.assertNotRegex(conf["initial"], r"(?m)^dns_retransmit_interval ")
        self.assertRegex(conf["corrected"], r"(?m)^dns_timeout 10 seconds$")
        self.assertRegex(conf["corrected"], r"(?m)^dns_retransmit_interval 1 seconds$")
        for text in conf.values():
            self.assertIn("dns_nameservers 127.77.0.53 127.77.0.54", text)
            self.assertIn("http_access deny all", text)
            self.assertNotIn("enableHostAccess", text)

    def test_upstream_fallback_coverage_is_timing_model(self):
        text = (ROOT / "upstream/corrected/src/squid/config-sections.test.ts").read_text()
        start = text.index("function canReachFallbackResolver")
        body = text[start:text.index("\ndescribe(", start)]
        self.assertIn("let elapsedSeconds = 0", body)
        self.assertIn("elapsedSeconds += dnsRetransmitIntervalSeconds", body)
        self.assertNotIn("spawn", body)
        self.assertNotIn("socket", body)

    def test_runtime_recipe_identical_across_pins(self):
        for file in ("Dockerfile", "entrypoint.sh"):
            data = [(ROOT / f"upstream/{v}/containers/squid/{file}").read_bytes()
                    for v in ("parent", "initial", "corrected")]
            self.assertEqual(data[0], data[1])
            self.assertEqual(data[1], data[2])

    def test_runtime_adaptations_are_narrow_identical_and_manifested(self):
        manifest = json.loads((ROOT / "evidence/configs/manifest.json").read_text())
        adaptations = []
        for variant in ("parent", "initial", "corrected"):
            raw = (ROOT / f"evidence/configs/{variant}.conf").read_text()
            adapted = (ROOT / f"evidence/configs/{variant}.runtime.conf").read_text()
            self.assertIn("http_port [::]:3128", raw)
            self.assertNotIn("http_port [::]:3128", adapted)
            self.assertNotIn("acl localnet src 127.77.0.20/32", raw)
            self.assertEqual(adapted.count("acl localnet src 127.77.0.20/32"), 1)
            self.assertTrue(adapted.startswith("visible_hostname squid.replay.test\n"))
            self.assertNotRegex(raw, r"(?m)^visible_hostname ")
            self.assertEqual(adapted.count("visible_hostname squid.replay.test"), 1)
            self.assertLess(adapted.index("acl localnet src 127.77.0.20/32"),
                            adapted.index("http_access allow localnet"))
            for directive in ("dns_nameservers", "negative_dns_ttl", "dns_timeout",
                              "dns_retransmit_interval", "http_access", "access_log"):
                self.assertEqual([l for l in raw.splitlines() if l.startswith(directive+" ")],
                                 [l for l in adapted.splitlines() if l.startswith(directive+" ")])
            self.assertNotEqual(manifest["configs"][variant]["sha256"],
                                manifest["configs"][variant]["runtime_sha256"])
            adaptations.append(manifest["configs"][variant]["adaptations"])
        self.assertEqual(adaptations[0], adaptations[1])
        self.assertEqual(adaptations[1], adaptations[2])


class PreparationFailureTests(unittest.TestCase):
    def test_timeout_partial_stdout_and_stderr_are_preserved(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            output = Path(temp) / "parse.log"
            error = subprocess.TimeoutExpired("unit-probe", 15,
                output=b"partial Squid parse output\n", stderr=b"hostname lookup pending\n")
            with patch.object(manage.subprocess, "run", side_effect=error):
                with self.assertRaises(subprocess.TimeoutExpired):
                    manage.command(["unit-probe"], timeout=15, output=output)
            text = output.read_text()
            self.assertIn("partial Squid parse output", text)
            self.assertIn("hostname lookup pending", text)
            self.assertIn("timed out after 15 seconds", text)

    def test_preparation_probe_is_owned_bounded_and_cleaned_on_timeout(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            calls = []
            def docker(*args, **kwargs):
                calls.append(args)
                if args[0] == "start":
                    raise subprocess.TimeoutExpired("unit-attach", 18)
                return ""
            with patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "create", return_value="b"*64) as create, \
                 patch.object(manage, "docker", side_effect=docker), \
                 patch.object(manage, "cleanup", return_value=True) as cleanup:
                with self.assertRaises(subprocess.TimeoutExpired):
                    manage.preparation_probe("parse-parent", "sha256:"+"a"*64,
                        ["squid", "-k", "parse"], p / "parse.log")
                self.assertEqual(create.call_args.args[0], "prepare-parse-parent")
                self.assertEqual(create.call_args.args[2][:6], ["-s", "TERM", "-k", "2", "12", "squid"])
                self.assertIn("timeout", create.call_args.kwargs["extra"])
                cleanup.assert_called_once()
                self.assertTrue(any(c[0] == "logs" for c in calls))

    def test_failed_probe_exit_code_cannot_be_a_parse_pass(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            with patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "create", return_value="b"*64), \
                 patch.object(manage, "docker", return_value="parse failed"), \
                 patch.object(manage, "inspect", return_value={
                     "State": {"Running": False, "ExitCode": 124},
                     "HostConfig": {"NetworkMode": "none"}}), \
                 patch.object(manage, "cleanup", return_value=True):
                with self.assertRaisesRegex(RuntimeError, "probe failed"):
                    manage.preparation_probe("parse-parent", "sha256:"+"a"*64,
                        ["squid", "-k", "parse"], p / "parse.log")

    def test_failed_start_leaving_created_exit_zero_raises_and_cleans(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            created = {"State": {"Status": "created", "Running": False, "ExitCode": 0},
                       "HostConfig": {"NetworkMode": "none"}}
            def run(args, **kwargs):
                return subprocess.CompletedProcess(args, 1 if args[1] == "start" else 0,
                                                   "", "start refused")
            with patch.object(manage, "EVIDENCE", p), \
                 patch.object(manage, "create", return_value="b"*64), \
                 patch.object(manage.subprocess, "run", side_effect=run), \
                 patch.object(manage, "inspect", return_value=created) as inspect, \
                 patch.object(manage, "cleanup", return_value=True) as cleanup:
                with self.assertRaisesRegex(RuntimeError, "command failed"):
                    manage.preparation_probe("parse-parent", "sha256:"+"a"*64,
                        ["squid", "-k", "parse"], p / "parse.log")
                inspect.assert_not_called()
                cleanup.assert_called_once()
            self.assertIn("start refused", (p / "parse.log").read_text())
            self.assertTrue((p / "setup/probes/parse-parent.container.log").exists())

    def test_probe_requires_exited_status_and_records_execution_times(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            for status in ("created", "exited"):
                with self.subTest(status=status):
                    detail = {"State": {"Status": status, "Running": False, "ExitCode": 0,
                              "StartedAt": "2026-09-09T05:00:00Z",
                              "FinishedAt": "2026-09-09T05:00:01Z"},
                              "HostConfig": {"NetworkMode": "none"}}
                    with patch.object(manage, "EVIDENCE", p), \
                         patch.object(manage, "create", return_value="b"*64), \
                         patch.object(manage, "docker", return_value="parse output"), \
                         patch.object(manage, "inspect", return_value=detail), \
                         patch.object(manage, "cleanup", return_value=True) as cleanup:
                        if status == "created":
                            with self.assertRaisesRegex(RuntimeError, "probe failed"):
                                manage.preparation_probe("parse-parent", "sha256:"+"a"*64,
                                    ["squid", "-k", "parse"], p / "parse.log")
                        else:
                            self.assertEqual(manage.preparation_probe("parse-parent",
                                "sha256:"+"a"*64, ["squid", "-k", "parse"], p / "parse.log"),
                                "parse output")
                        cleanup.assert_called_once()
                    saved = json.loads((p / "setup/probes/parse-parent-state.json").read_text())
                    self.assertEqual(saved["status"], status)
                    self.assertEqual(saved["started_at"], detail["State"]["StartedAt"])
                    self.assertEqual(saved["finished_at"], detail["State"]["FinishedAt"])

    def test_prepare_owns_resources_before_any_probe_and_finally_cleans(self):
        text = (ROOT / "replay/manage.py").read_text()
        prepare = text[text.index("def prepare():"):text.index("def verify_namespace")]
        self.assertLess(prepare.index("write(STATE,"), prepare.index('command(["docker", "version"]'))
        self.assertNotIn('docker("run"', prepare)
        self.assertIn('if args.action in ("replay", "prepare"):', text)

    def test_preparation_diagnostics_are_screened_public_candidates(self):
        for name in ("setup/probes/parse-parent.log", "setup/probes/parse-parent.container.log",
                     "setup/probes/parse-parent-state.json", "runtime/preparation.json"):
            self.assertTrue(publication.safe_candidate(Path(name)))
        self.assertFalse(publication.safe_candidate(Path("setup/generate.log")))


class WorkflowTests(unittest.TestCase):
    def test_bounded_exact_push_no_unpinned_actions(self):
        text = (ROOT / ".github/workflows/landon-dns-replay.yml").read_text()
        uses = re.findall(r"uses:\s+([^\s]+)", text)
        self.assertGreaterEqual(len(uses), 6)
        self.assertTrue(all(re.fullmatch(r"[\w/-]+@[a-f0-9]{40}", u) for u in uses))
        self.assertIn("timeout-minutes: 15", text)
        self.assertIn("1206359398", text)
        self.assertIn("1036865607", text)
        self.assertIn("branches: [garnet/landon-dns-replay-20260909]", text)
        self.assertNotIn("pull_request:", text)
        self.assertNotIn("workflow_dispatch:", text)
        self.assertNotIn("PERSONAL_ACCESS_TOKEN", text)
        self.assertLess(text.index("manage.py cleanup"), text.index("capture.py stop"))
        self.assertLess(text.index("manage.py prepare"), text.index("garnet-org/action@"))
        self.assertLess(text.index("actions/upload-artifact@"), text.index("assertions.py --enforce"))
        self.assertNotIn("path: evidence/", text)
        self.assertLess(text.index("replay/publication.py"), text.index("actions/upload-artifact@"))


class PublicationTests(unittest.TestCase):
    def test_exact_and_encoded_credentials_blocked(self):
        secret = "unit-credential-only-123456789"
        for representation in publication.variants(secret):
            self.assertTrue(publication.contains_secret(b"prefix" + representation, {secret}))

    def test_unknown_bearer_and_json_credentials_blocked(self):
        self.assertTrue(publication.contains_secret(b"Bearer unitCredential0123456789", set()))
        self.assertTrue(publication.contains_secret(b'{"GARNET_AGENT_TOKEN":"unknown-unit-token"}', set()))

    def test_missing_runtime_credentials_quarantines_raw(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "evidence/garnet").mkdir(parents=True)
            (p / "evidence/garnet/jibril.profile.json").write_text('{"event":"unit-only"}')
            result = publication.stage(p / "evidence", p / "safe", p / "raw",
                                       {"unit-credential"}, True, False)
            self.assertEqual(result["raw_capture"], "quarantined")
            self.assertFalse((p / "raw").exists())

    def test_raw_match_does_not_publish_partial_raw_set(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "evidence/garnet").mkdir(parents=True)
            (p / "evidence/garnet/jibril.profile.json").write_text('{"unit":"clean"}')
            (p / "evidence/garnet/jibril.log").write_text("actual-unit-token-123")
            result = publication.stage(p / "evidence", p / "safe", p / "raw",
                                       {"actual-unit-token-123"}, True, True)
            self.assertEqual(result["raw_capture"], "quarantined")
            self.assertFalse((p / "raw").exists())

    def test_missing_step_credentials_publishes_only_fixed_report(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            (p / "evidence").mkdir()
            (p / "evidence/verdicts.json").write_text('{"unit":"safe"}')
            result = publication.stage(p / "evidence", p / "safe", p / "raw",
                                       set(), False, False)
            self.assertEqual(result["publication_verdict"], "blocked")
            self.assertEqual([f.name for f in (p / "safe").iterdir()], ["publication-report.json"])

    def test_private_evidence_not_in_safe_allowlist(self):
        for name in ("source/33981400965-agent.log", "setup/build.log", "state.json",
                     "garnet/jibril.log", "runtime/build-context/Dockerfile"):
            self.assertFalse(publication.safe_candidate(Path(name)), name)


class CaptureLifecycleTests(unittest.TestCase):
    # Unit-only records use the actual supported raw schema read from the
    # supplied action test/fixtures/profiles/record-typecheck.json. They are
    # assertion tests, never a claim of a captured runtime observation.
    def unit(self, wall, **overrides):
        return {"wall_ns": wall, "query_ok": True, "ActiveState": "active",
                "SubState": "running", "InvocationID": "a"*32, "MainPID": "100",
                "NRestarts": "0", "Result": "success", "ExecMainCode": "0",
                "ExecMainStatus": "0", **overrides}

    def evidence(self, root):
        from datetime import datetime, timezone
        b = 1800000000000000000
        def put(name, obj):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(obj))
        gh = {"GITHUB_RUN_ID": "123", "GITHUB_REPOSITORY": "unit/replay",
              "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "b"*40, "GITHUB_JOB": "replay"}
        put("runtime/manifest.json", {"github": gh, "setup_ended_ns": b-10_000_000_000})
        put("capture-window.json", {"workload_start_ns": b})
        put("capture-window-end.json", {"workload_end_ns": b+4_000_000_000})
        put("cases/parent/healthy/manifest.json", {"squid_host_pids": [345]})
        sensor = {"initial_unit": self.unit(b-1_000_000_000),
                  "before_stop_unit": self.unit(b+5_000_000_000),
                  "startup_valid": True, "active_before_workload": True,
                  "active_before_stop": True, "stable_invocation_before_stop": True,
                  "binary_digest_matches": True, "stop_completed": True,
                  "clean_termination": True, "forced_stop": False,
                  "copies": {"jibril.profile.json": {"complete": True,
                    "source_mtime_ns": b+5_000_000_000, "copied_ns": b+6_000_000_000}}}
        put("garnet/capture-status.json", sensor)
        (root / "garnet/unit-samples.jsonl").write_text(
            "\n".join(json.dumps(self.unit(b+i*1_000_000_000)) for i in (1, 3)) + "\n")
        profile = {"timestamp": datetime.fromtimestamp((b+5_000_000_000)/1e9, timezone.utc).isoformat(),
                   "scenarios": {"github": {"run_id": "123", "repository": "unit/replay",
                     "run_attempt": "1", "sha": "b"*40, "job": "replay"}},
                   "network": {"egress": {"peers": [{"remote_address": "127.77.0.80",
                     "protocol": "TCP", "proc_trees": [{"pid": 345, "process": "squid",
                                                       "executable": "/usr/sbin/squid"}]}]}}}
        put("garnet/jibril.profile.json", profile)
        return profile, sensor

    def test_supported_current_run_pid_peer_and_lifecycle_can_validate(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            self.evidence(p)
            result = assertions.capture_verdict(p)
            self.assertTrue(result["capture_prerequisites_pass"], result)
            self.assertEqual(result["abc_evaluation"], "blocked")

    def test_metadata_scalar_and_list_never_complete_capture(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            self.evidence(p)
            for profile in ({"metadata": {"run_id": "123"}}, "truthy", [1]):
                (p / "garnet/jibril.profile.json").write_text(json.dumps(profile))
                self.assertFalse(assertions.capture_verdict(p)["capture_prerequisites_pass"])

    def test_early_crash_restart_or_pid_change_is_incomplete(self):
        first = self.unit(1)
        for change in ({"ActiveState": "inactive"}, {"InvocationID": "b"*32},
                       {"MainPID": "101"}, {"NRestarts": "1"}):
            self.assertFalse(capture.same_invocation(first, self.unit(2, **change)))

    def test_profile_wrong_run_or_unattributed_process_is_incomplete(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            profile, sensor = self.evidence(p)
            profile["scenarios"]["github"]["run_id"] = "old-run"
            self.assertFalse(assertions.validate_profile_content(profile, p, sensor)["valid"])
            profile["scenarios"]["github"]["run_id"] = "123"
            profile["network"]["egress"]["peers"][0]["proc_trees"][0]["pid"] = 999
            self.assertFalse(assertions.validate_profile_content(profile, p, sensor)["valid"])

    def test_profile_older_than_window_is_incomplete(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            profile, sensor = self.evidence(p)
            sensor["copies"]["jibril.profile.json"]["source_mtime_ns"] = 1
            self.assertFalse(assertions.validate_profile_content(profile, p, sensor)["valid"])

    def test_start_digest_mismatch_fails_before_workload_and_saves_status(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            with patch.object(capture, "DEST", p), \
                 patch.object(capture, "unit_state", return_value=self.unit(1)), \
                 patch.object(capture, "run", return_value=(0, "wrong-digest  /jibril", "")):
                with self.assertRaises(RuntimeError):
                    capture.main("start")
            self.assertFalse(json.loads((p / "capture-status.json").read_text())["startup_valid"])

    def test_copy_timeout_preserves_partial_status(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            p = Path(temp)
            active = self.unit(1)
            final = self.unit(2, ActiveState="inactive", SubState="dead", ExecMainCode="1")
            (p / "capture-status.json").write_text(json.dumps({"initial_unit": active}))
            with patch.object(capture, "DEST", p), \
                 patch.object(capture, "unit_state", side_effect=[active, final]), \
                 patch.object(capture, "run", return_value=(0, "1800000000", "")), \
                 patch.object(capture.subprocess, "run",
                              side_effect=subprocess.TimeoutExpired("unit-copy", 10)):
                capture.main("stop")
            saved = json.loads((p / "capture-status.json").read_text())
            self.assertIn("final_unit", saved)
            self.assertFalse(saved["copies"]["jibril.profile.json"]["complete"])


if __name__ == "__main__":
    unittest.main()
