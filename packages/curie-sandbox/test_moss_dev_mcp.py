"""Offline unit tests for moss_dev_mcp stdio JSON-RPC 2.0 server and path validation."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import moss_dev_mcp as mcp


class MossDevMcpTests(unittest.TestCase):
    def test_initialize_tools_list_and_notification(self):
        init_resp = mcp.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "curie-moss-dev-mcp")
        self.assertIsNone(mcp.handle_jsonrpc_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        list_resp = mcp.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertEqual(
            names,
            {
                "run_abi_oracle",
                "run_distro_matrix",
                "run_perf_bench",
                "run_qemu_debug_probe",
                "verify_zfs_image",
                "run_zfs_redteam_audit",
                "inspect_repro_bundle",
                "inspect_mosstrace",
                "inspect_perf_report",
                "run_redteam_suite",
                "triage_security_repro",
                "audit_unsafe_tcb",
                "diff_perf_reports",
                "diff_repro_bundles",
                "run_cyrene_readiness",
                "run_diff_fuzz",
                "run_chaos_monkey",
            },
        )
        for tool in list_resp["result"]["tools"]:
            self.assertIsInstance(tool.get("description"), str)
            self.assertTrue(tool["description"].strip())
            schema = tool.get("inputSchema")
            self.assertIsInstance(schema, dict)
            self.assertEqual(schema.get("type"), "object")
            self.assertIs(schema.get("additionalProperties"), False)
            self.assertIsInstance(schema.get("properties"), dict)

    def test_fail_closed_path_validation(self):
        for bad in ("", "../etc/passwd", "/tmp/a\x00b", "/var/lib/sbctl/keys/db.key", "/tmp/secret.pem", "/tmp/.env"):
            with self.assertRaises(mcp.ValidationError):
                mcp.validate_safe_path(bad, must_exist=False)

        resp = mcp.handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "inspect_repro_bundle", "arguments": {"bundle_dir": "../escape"}},
            }
        )
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("ValidationError", resp["result"]["content"][0]["text"])

    def test_inspect_repro_bundle_and_mosstrace(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "bundle"
            bdir.mkdir()
            (bdir / "manifest.json").write_text(json.dumps({"seed": 7, "passed": False}), encoding="utf-8")
            (bdir / "report.json").write_text(json.dumps({"matched": False}), encoding="utf-8")
            (bdir / "replay.sh").write_text("#!/bin/sh\necho replay\n", encoding="utf-8")

            r_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "inspect_repro_bundle", "arguments": {"bundle_dir": str(bdir)}},
                }
            )
            assert r_resp is not None
            self.assertFalse(r_resp["result"]["isError"])
            payload = json.loads(r_resp["result"]["content"][0]["text"])
            self.assertEqual(payload["manifest"]["seed"], 7)

            trace_p = Path(td) / "sample.mosstrace"
            trace_p.write_bytes(b"\x01" * 80)
            t_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "inspect_mosstrace", "arguments": {"trace_path": str(trace_p)}},
                }
            )
            assert t_resp is not None
            self.assertFalse(t_resp["result"]["isError"])
            t_payload = json.loads(t_resp["result"]["content"][0]["text"])
            self.assertEqual(t_payload["record_count"], 2)
            self.assertEqual(t_payload["trailing_bytes"], 0)

    def test_framed_and_newline_stdio_roundtrip(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(mcp.main(["--list-tools"]), 0)
        self.assertIn("run_abi_oracle", buf.getvalue())

        req_bytes = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode("utf-8")
        framed_in = io.BytesIO(f"Content-Length: {len(req_bytes)}\r\n\r\n".encode("ascii") + req_bytes)
        msg, framed = mcp._read_message(framed_in)
        self.assertTrue(framed)
        assert msg is not None
        self.assertEqual(msg["method"], "ping")

    def test_symlink_escape_and_hardened_secret_paths(self):
        for bad in (
            "/tmp/.env.local",
            "/proc/self/environ",
            "/home/user/.ssh/authorized_keys",
            "/tmp/id_ecdsa",
            "/tmp/id_dsa",
        ):
            with self.assertRaises(mcp.ValidationError):
                mcp.validate_safe_path(bad, must_exist=False)

        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            bdir = Path(td) / "bundle"
            bdir.mkdir()
            (bdir / "manifest.json").write_text("{}", encoding="utf-8")
            (bdir / "report.json").write_text("{}", encoding="utf-8")
            (bdir / "replay.sh").symlink_to(outside)

            resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "inspect_repro_bundle", "arguments": {"bundle_dir": str(bdir)}},
                }
            )
            assert resp is not None
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("escapes bundle_dir", resp["result"]["content"][0]["text"])

    def test_jsonrpc_framing_and_malformed_requests(self):
        for bad_hdr in (
            b"Content-Length: -1\r\n\r\n{}",
            f"Content-Length: {mcp.MAX_JSONRPC_BYTES + 1}\r\n\r\n".encode("ascii") + b"{}",
            b"Content-Length: 10\r\n\r\n{}",
        ):
            with self.assertRaises(ValueError):
                mcp._read_message(io.BytesIO(bad_hdr))

        for bad_req in ([], 42, "hello"):
            resp = mcp.handle_jsonrpc_request(bad_req)
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32600)

        bad_params = mcp.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 11, "method": "ping", "params": []})
        assert bad_params is not None
        self.assertEqual(bad_params["error"]["code"], -32602)

    def test_strict_arg_validation_and_mosstrace_magic(self):
        for bad_args in (
            {"tolerance": float("nan"), "dry_run": True},
            {"tolerance": float("inf"), "dry_run": True},
            {"tolerance": True, "dry_run": True},
            {"dry_run": "yes"},
            {"unknown_flag": 1, "dry_run": True},
        ):
            resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "run_perf_bench", "arguments": bad_args},
                }
            )
            assert resp is not None
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("ValidationError", resp["result"]["content"][0]["text"])

        with tempfile.TemporaryDirectory() as td:
            trace_p = Path(td) / "headered.mosstrace"
            rec1 = bytearray(40)
            rec1[18] = 1  # SchedSwitch
            rec2 = bytearray(40)
            rec2[18] = 6  # ZioStage
            trace_p.write_bytes(b"MOSSTRC1" + bytes(rec1) + bytes(rec2) + b"\x00\x01")
            resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "inspect_mosstrace", "arguments": {"trace_path": str(trace_p)}},
                }
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertTrue(payload["has_magic"])
            self.assertEqual(payload["record_count"], 2)
            self.assertEqual(payload["trailing_bytes"], 2)
            self.assertEqual(payload["truncated_records"], 1)
            self.assertEqual(payload["event_kinds"], {"SchedSwitch": 1, "ZioStage": 1})

    def test_pr45_sync_flags_and_inspect_perf_report(self):
        # Mutually exclusive desktop_runtime & capability_sandbox
        mx_resp = mcp.handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "run_abi_oracle",
                    "arguments": {"capability_sandbox": True, "desktop_runtime": True, "dry_run": True},
                },
            }
        )
        assert mx_resp is not None
        self.assertTrue(mx_resp["result"]["isError"])
        self.assertIn("mutually exclusive", mx_resp["result"]["content"][0]["text"])

        # Fail-closed artifact_dir traversal in run_perf_bench
        bad_dir = mcp.handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "run_perf_bench",
                    "arguments": {"archive_always": True, "artifact_dir": "../escape", "dry_run": True},
                },
            }
        )
        assert bad_dir is not None
        self.assertTrue(bad_dir["result"]["isError"])

        with tempfile.TemporaryDirectory() as td:
            rep_p = Path(td) / "perf-report.json"
            rep_p.write_text(
                json.dumps({"passed": False, "linux": {"getpid_ns": 100}, "moss": {"getpid_ns": 500}, "ratchet": {"passed": False, "regressions": ["getpid_ns"]}}),
                encoding="utf-8",
            )
            ok_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 16,
                    "method": "tools/call",
                    "params": {"name": "inspect_perf_report", "arguments": {"report_path": str(rep_p)}},
                }
            )
            assert ok_resp is not None
            self.assertFalse(ok_resp["result"]["isError"])
            parsed = json.loads(ok_resp["result"]["content"][0]["text"])
            self.assertFalse(parsed["passed"])
            self.assertTrue(parsed["has_linux"])
            self.assertTrue(parsed["has_moss"])
            self.assertEqual(parsed["regressions"], ["getpid_ns"])

            bad_json = Path(td) / "bad.json"
            bad_json.write_text("[]", encoding="utf-8")
            bad_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 17,
                    "method": "tools/call",
                    "params": {"name": "inspect_perf_report", "arguments": {"report_path": str(bad_json)}},
                }
            )
            assert bad_resp is not None
            self.assertTrue(bad_resp["result"]["isError"])

            bad_rt = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 18,
                    "method": "tools/call",
                    "params": {"name": "run_redteam_suite", "arguments": {"repro_bundle": "../escape", "dry_run": True}},
                }
            )
            assert bad_rt is not None
            self.assertTrue(bad_rt["result"]["isError"])

    def test_triage_security_repro_and_audit_unsafe_tcb(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "repro"
            bdir.mkdir()
            (bdir / "manifest.json").write_text(json.dumps({"tool": "curie-redteam", "mode": "diff"}), encoding="utf-8")
            (bdir / "report.json").write_text(
                json.dumps(
                    {
                        "passed": False,
                        "error": "Moss run failed (rc=1)",
                        "moss": {"cases": [{"name": "uaccess", "status": "fail", "detail": "efault miss"}]},
                    }
                ),
                encoding="utf-8",
            )
            (bdir / "serial.log").write_text("boot\nPANIC: bad uaccess\nCURIE_FC_EXIT=1\n", encoding="utf-8")
            (bdir / "replay.sh").write_text("#!/bin/sh\n", encoding="utf-8")

            tri = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 19,
                    "method": "tools/call",
                    "params": {"name": "triage_security_repro", "arguments": {"bundle_dir": str(bdir)}},
                }
            )
            assert tri is not None
            self.assertFalse(tri["result"]["isError"])
            tp = json.loads(tri["result"]["content"][0]["text"])
            self.assertFalse(tp["passed"])
            self.assertEqual(len(tp["failed_checks"]), 1)
            self.assertEqual(len(tp["panic_lines"]), 2)
            self.assertIn("serial.log", tp["artifacts"])

            # Symlink escape in serial.log must fail closed
            outside = Path(td) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            (bdir / "serial.log").unlink()
            (bdir / "serial.log").symlink_to(outside)
            tri_bad = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {"name": "triage_security_repro", "arguments": {"bundle_dir": str(bdir)}},
                }
            )
            assert tri_bad is not None
            self.assertTrue(tri_bad["result"]["isError"])

            # audit_unsafe_tcb with a clean temp repo script
            rdir = Path(td) / "repo"
            (rdir / "scripts").mkdir(parents=True)
            (rdir / "scripts" / "tcb-unsafe-audit.sh").write_text("#!/bin/sh\necho 'TCB_OK'\n", encoding="utf-8")
            aud = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {"name": "audit_unsafe_tcb", "arguments": {"repo_dir": str(rdir)}},
                }
            )
            assert aud is not None
            self.assertFalse(aud["result"]["isError"])
            ap = json.loads(aud["result"]["content"][0]["text"])
            self.assertTrue(ap["passed"])
            self.assertEqual(ap["stdout_tail"], ["TCB_OK"])

            bp = Path(td) / "base.json"
            cp = Path(td) / "cand.json"
            base_m = {
                "boot_to_pid1_ms": 100.0,
                "getpid_ns": 200.0,
                "pipe_ctx_switch_us": 10.0,
                "fork_exec_us": 500.0,
                "mmap_pagefault_us": 2.0,
                "tmpfs_io_mb_s": 1000.0,
                "fsync_us": 5.0,
                "cyclictest": {"p99_us": 100},
                "segv_checkpoint": {"moss_supported": True, "latency_ns": 1000.0},
            }
            bp.write_text(json.dumps({"linux": base_m}), encoding="utf-8")
            cp.write_text(json.dumps({"linux": base_m}), encoding="utf-8")
            import os, sys

            fake_pb = Path(td) / "curie-perf-bench"
            pb_script = Path(__file__).resolve().with_name("curie_perf_bench.py")
            fake_pb.write_text(f"#!/bin/sh\nexec {sys.executable} -B {pb_script} \"$@\"\n", encoding="utf-8")
            fake_pb.chmod(0o755)
            old_bin = os.environ.get("CURIE_PERF_BENCH_BIN")
            os.environ["CURIE_PERF_BENCH_BIN"] = str(fake_pb)
            try:
                dresp = mcp.handle_jsonrpc_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 22,
                        "method": "tools/call",
                        "params": {"name": "diff_perf_reports", "arguments": {"baseline_path": str(bp), "candidate_path": str(cp)}},
                    }
                )
            finally:
                if old_bin is None:
                    os.environ.pop("CURIE_PERF_BENCH_BIN", None)
                else:
                    os.environ["CURIE_PERF_BENCH_BIN"] = old_bin
            assert dresp is not None
            self.assertFalse(dresp["result"]["isError"])
            dp = json.loads(dresp["result"]["content"][0]["text"])
            self.assertEqual(dp["returncode"], 0)
            self.assertTrue(dp["json"]["passed"])

            bad_d = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 23,
                    "method": "tools/call",
                    "params": {"name": "diff_perf_reports", "arguments": {"baseline_path": "../escape", "candidate_path": str(cp)}},
                }
            )
            assert bad_d is not None
            self.assertTrue(bad_d["result"]["isError"])

            bad_rt_flag = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 24,
                    "method": "tools/call",
                    "params": {"name": "run_redteam_suite", "arguments": {"race_torture": "yes", "dry_run": True}},
                }
            )
            assert bad_rt_flag is not None
            self.assertTrue(bad_rt_flag["result"]["isError"])

            b_a = Path(td) / "bundle_a"
            b_b = Path(td) / "bundle_b"
            b_a.mkdir()
            b_b.mkdir()
            (b_a / "report.json").write_text(
                json.dumps({"passed": False, "moss": {"cases": [{"name": "c1", "status": "fail"}, {"name": "c2", "status": "pass"}, {"name": "c3", "status": "fail"}]}}),
                encoding="utf-8",
            )
            (b_b / "report.json").write_text(
                json.dumps({"passed": False, "moss": {"cases": [{"name": "c1", "status": "pass"}, {"name": "c2", "status": "fail"}, {"name": "c3", "status": "fail"}]}}),
                encoding="utf-8",
            )
            drb = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 25,
                    "method": "tools/call",
                    "params": {"name": "diff_repro_bundles", "arguments": {"baseline_dir": str(b_a), "candidate_dir": str(b_b)}},
                }
            )
            assert drb is not None
            self.assertFalse(drb["result"]["isError"])
            drb_p = json.loads(drb["result"]["content"][0]["text"])
            self.assertEqual(drb_p["newly_passing"], ["c1"])
            self.assertEqual(drb_p["newly_regressing"], ["c2"])
            self.assertEqual(drb_p["persistent_gaps"], ["c3"])

            # Symlink escape in diff_repro_bundles must fail closed
            (b_b / "report.json").unlink()
            (b_b / "report.json").symlink_to(outside)
            drb_bad = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 26,
                    "method": "tools/call",
                    "params": {"name": "diff_repro_bundles", "arguments": {"baseline_dir": str(b_a), "candidate_dir": str(b_b)}},
                }
            )
            assert drb_bad is not None
            self.assertTrue(drb_bad["result"]["isError"])

    def test_run_distro_matrix_validation_and_dispatch(self):
        tools = {t["name"]: t for t in mcp.tool_definitions()}
        self.assertIn("run_distro_matrix", tools)
        schema = tools["run_distro_matrix"]["inputSchema"]
        self.assertFalse(schema.get("additionalProperties", True))
        self.assertEqual(
            schema["properties"]["distro"]["enum"],
            ["all", "debian", "fedora", "bazzite", "cachyos"],
        )

        # Reject unknown arguments, bad distro, and unsafe kernel paths
        bad_calls = [
            {"extra": 1},
            {"distro": "arch"},
            {"kernel": "/tmp/../etc/passwd", "dry_run": True},
            {"kernel": "/var/lib/sbctl/keys/db.key", "dry_run": True},
        ]
        for idx, args in enumerate(bad_calls):
            resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 100 + idx,
                    "method": "tools/call",
                    "params": {"name": "run_distro_matrix", "arguments": args},
                }
            )
            assert resp is not None
            self.assertTrue(resp["result"]["isError"], f"expected error for {args}")

        with mock.patch("moss_dev_mcp._run_tool_cmd", return_value={"returncode": 0, "command": [], "json": {"dry_run": True}}) as mrun:
            ok_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 110,
                    "method": "tools/call",
                    "params": {
                        "name": "run_distro_matrix",
                        "arguments": {"distro": "bazzite", "kernel": "/tmp/moss-test.elf", "dry_run": True},
                    },
                }
            )
            assert ok_resp is not None
            self.assertFalse(ok_resp["result"]["isError"])
            called_cmd = mrun.call_args[0][0]
            self.assertIn("--distro-matrix", called_cmd)
            self.assertIn("bazzite", called_cmd)
            self.assertIn("--diff", called_cmd)
            self.assertIn("--dry-run", called_cmd)

    def test_run_zfs_redteam_audit_validation_and_dispatch(self):
        bad_resp = mcp.handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 120,
                "method": "tools/call",
                "params": {"name": "run_zfs_redteam_audit", "arguments": {"moss_zfs_bin": "/var/lib/sbctl/keys/db.key", "dry_run": True}},
            }
        )
        assert bad_resp is not None
        self.assertTrue(bad_resp["result"]["isError"])

        with mock.patch("moss_dev_mcp._run_tool_cmd", return_value={"returncode": 0, "command": [], "json": {"dry_run": True}}) as mrun:
            ok_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 121,
                    "method": "tools/call",
                    "params": {"name": "run_zfs_redteam_audit", "arguments": {"moss_zfs_bin": "/tmp/moss-zfs", "dry_run": True}},
                }
            )
            assert ok_resp is not None
            self.assertFalse(ok_resp["result"]["isError"])
            called_cmd = mrun.call_args[0][0]
            self.assertIn("redteam-audit", called_cmd)
            self.assertIn("--moss-zfs-bin", called_cmd)
            self.assertIn("--dry-run", called_cmd)

    def test_run_cyrene_readiness_validation_and_dispatch(self):
        for bad_args in (
            {"extra": 1},
            {"preset": "invalid"},
            {"preset": "m10_gate", "dry_run": True},
            {"kernel": "/var/lib/sbctl/keys/db.key", "dry_run": True},
            {"markdown_summary": "/var/lib/sbctl/out.md", "dry_run": True},
        ):
            bad_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 130,
                    "method": "tools/call",
                    "params": {"name": "run_cyrene_readiness", "arguments": bad_args},
                }
            )
            assert bad_resp is not None
            self.assertTrue(bad_resp["result"]["isError"], f"expected error for {bad_args}")

        with mock.patch("moss_dev_mcp._run_tool_cmd", return_value={"returncode": 0, "command": [], "json": {"dry_run": True}}) as mrun:
            ok_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 131,
                    "method": "tools/call",
                    "params": {
                        "name": "run_cyrene_readiness",
                        "arguments": {"preset": "m10_gate", "kernel": "/tmp/moss.elf", "dry_run": True},
                    },
                }
            )
            assert ok_resp is not None
            self.assertFalse(ok_resp["result"]["isError"])
            called_cmd = mrun.call_args[0][0]
            self.assertIn("--cyrene-m10-gate", called_cmd)
            self.assertIn("--kernel", called_cmd)
            self.assertIn("--dry-run", called_cmd)

    def test_redteam_readiness_preset(self):
        import curie_cyrene_readiness as ccr

        for kernel in (None, "/tmp/moss.elf"):
            args = {"preset": "redteam", "dry_run": True}
            if kernel:
                args["kernel"] = kernel
            with mock.patch.object(mcp, "_run_tool_cmd", return_value={}) as run:
                resp = mcp.handle_jsonrpc_request({
                    "jsonrpc": "2.0", "id": 132, "method": "tools/call",
                    "params": {"name": "run_cyrene_readiness", "arguments": args},
                })
            self.assertFalse(resp["result"]["isError"])
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ccr.main(run.call_args.args[0][1:]), 0)
            commands = json.loads(out.getvalue())["commands"]
            self.assertEqual(set(commands), {"redteam"})
            self.assertIn("--diff" if kernel else "--linux-oracle", commands["redteam"])

    def test_run_diff_fuzz_and_chaos_monkey_validation_and_dispatch(self):
        for bad_args in (
            {"extra": 1},
            {"ops": 0, "dry_run": True},
            {"ops": 129, "dry_run": True},
            {"ops": True, "dry_run": True},
            {"seed": -1, "dry_run": True},
            {"zfs": "yes", "dry_run": True},
            {"kernel": "/var/lib/sbctl/keys/db.key", "dry_run": True},
        ):
            bad_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 140,
                    "method": "tools/call",
                    "params": {"name": "run_diff_fuzz", "arguments": bad_args},
                }
            )
            assert bad_resp is not None
            self.assertTrue(bad_resp["result"]["isError"], f"expected error for {bad_args}")

        for bad_args in (
            {"extra": 1},
            {"mode": "invalid", "dry_run": True},
            {"seed": -1, "dry_run": True},
            {"seed": False, "dry_run": True},
            {"kernel": "../escape.elf", "dry_run": True},
        ):
            bad_resp = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 141,
                    "method": "tools/call",
                    "params": {"name": "run_chaos_monkey", "arguments": bad_args},
                }
            )
            assert bad_resp is not None
            self.assertTrue(bad_resp["result"]["isError"], f"expected error for {bad_args}")

        with mock.patch("moss_dev_mcp._run_tool_cmd", return_value={"returncode": 0, "command": [], "json": {"dry_run": True}}) as mrun:
            ok_fuzz = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 142,
                    "method": "tools/call",
                    "params": {
                        "name": "run_diff_fuzz",
                        "arguments": {"kernel": "/tmp/moss.elf", "zfs": True, "ops": 16, "seed": 7, "dry_run": True},
                    },
                }
            )
            assert ok_fuzz is not None
            self.assertFalse(ok_fuzz["result"]["isError"])
            fuzz_cmd = mrun.call_args[0][0]
            self.assertIn("--zfs", fuzz_cmd)
            self.assertIn("--diff", fuzz_cmd)
            self.assertIn("--ops", fuzz_cmd)
            self.assertIn("16", fuzz_cmd)
            self.assertIn("--seed", fuzz_cmd)
            self.assertIn("7", fuzz_cmd)
            self.assertIn("--dry-run", fuzz_cmd)

            ok_chaos = mcp.handle_jsonrpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 143,
                    "method": "tools/call",
                    "params": {
                        "name": "run_chaos_monkey",
                        "arguments": {"mode": "zfs-raidz", "seed": 9, "dry_run": True},
                    },
                }
            )
            assert ok_chaos is not None
            self.assertFalse(ok_chaos["result"]["isError"])
            chaos_cmd = mrun.call_args[0][0]
            self.assertIn("--mode", chaos_cmd)
            self.assertIn("zfs-raidz", chaos_cmd)
            self.assertIn("--seed", chaos_cmd)
            self.assertIn("9", chaos_cmd)
            self.assertIn("--dry-run", chaos_cmd)


if __name__ == "__main__":
    unittest.main()
