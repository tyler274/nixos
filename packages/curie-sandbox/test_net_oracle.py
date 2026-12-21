#!/usr/bin/env python3
"""Unit tests for `.#curie-net-oracle` (DAB-522..525, DAB-245)."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import curie_net_oracle as oracle
import net_oracle_guest as guest


def _spawn_mock_ssh(kex_algs: tuple[str, ...]) -> tuple[str, threading.Thread, socket.socket]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def worker() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(2.0)
                conn.sendall(b"SSH-2.0-elysian-sshd_0.1\r\n")
                # Read client banner + KEXINIT best-effort.
                conn.recv(4096)
                conn.sendall(guest.build_ssh_kexinit_packet(kex_algs))
        except OSError:
            pass
        finally:
            srv.close()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return f"127.0.0.1:{port}", t, srv


class NetOracleTests(unittest.TestCase):
    def test_plan_matrix_complete_and_exits_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "plan.json"
            rc = oracle.main(["plan", "--out", str(out), "--quiet"])
            self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
            rep = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(rep["schema"], oracle.SCHEMA)
            self.assertTrue(rep["accounting_ok"])
            self.assertEqual(rep["summary"]["planned"], len(oracle.MATRIX))
            self.assertEqual(rep["summary"]["total"], len(oracle.MATRIX))
            self.assertEqual(oracle.validate_report(rep), [])

    def test_self_test_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "self.json"
            rc = oracle.main(["self-test", "--out", str(out), "--quiet"])
            self.assertEqual(rc, oracle.EXIT_PASS)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["failed"], 0)
            self.assertGreaterEqual(data["passed"], 10)

    def test_nftables_batch_matches_moss_firewall_constants(self) -> None:
        batch = guest.build_nft_create_and_cleanup_batch("curie_net_oracle", "input")
        types = [struct.unpack_from("<H", frame, 4)[0] for _, frame in batch]
        self.assertEqual(
            types,
            [
                guest.NFNL_MSG_BATCH_BEGIN,
                (guest.NFNL_SUBSYS_NFTABLES << 8) | guest.NFT_MSG_NEWTABLE,
                (guest.NFNL_SUBSYS_NFTABLES << 8) | guest.NFT_MSG_NEWCHAIN,
                (guest.NFNL_SUBSYS_NFTABLES << 8) | guest.NFT_MSG_NEWRULE,
                (guest.NFNL_SUBSYS_NFTABLES << 8) | guest.NFT_MSG_DELRULE,
                (guest.NFNL_SUBSYS_NFTABLES << 8) | guest.NFT_MSG_DELTABLE,
                guest.NFNL_MSG_BATCH_END,
            ],
        )
        # Ensure rule delete carries big-endian handle attribute.
        del_rule_attrs = guest.iter_nlas(batch[4][1][20:])
        self.assertIn((guest.NFTA_RULE_HANDLE, struct.pack(">Q", 1)), del_rule_attrs)

    def test_wg_frame_validation_and_udp_loopback(self) -> None:
        info = guest.run_wg_udp_loopback_framing()
        self.assertEqual(info["initiation_len"], 148)
        self.assertEqual(info["response_len"], 92)
        self.assertGreater(info["transport_len"], 32)
        with self.assertRaises(ValueError):
            guest.validate_wg_frame(struct.pack("<I", guest.WG_MSG_HANDSHAKE_INIT) + b"\x00" * 10)
        with self.assertRaises(ValueError):
            guest.validate_wg_frame(struct.pack("<I", 99) + b"\x00" * 40)

    def test_sshd_pq_kex_accepts_mlkem_and_sntrup_and_rejects_legacy(self) -> None:
        for algs, expected in (
            (("mlkem768x25519-sha256", "curve25519-sha256"), "pass"),
            (("sntrup761x25519-sha512@openssh.com",), "pass"),
            (("curve25519-sha256",), "fail"),
        ):
            target, t, _srv = _spawn_mock_ssh(algs)
            checks = guest.probe_elysian_sshd(ssh_target=target)
            t.join(timeout=2.0)
            by_id = {c["id"]: c for c in checks}
            self.assertEqual(by_id["sshd-pq-kex-banner"]["status"], "pass")
            self.assertEqual(by_id["sshd-pq-kex-negotiate"]["status"], expected)

    def test_ssh_kexinit_rejects_bad_padding(self) -> None:
        bad = struct.pack(">IB", 28, 28) + (b"\x00" * 27)
        with self.assertRaises(ValueError):
            guest.parse_ssh_kexinit_packet(bad)

    def test_vm_backends_skip_honestly_without_kernel(self) -> None:
        for backend in ("firecracker", "qemu"):
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / f"{backend}.json"
                rc = oracle.main(["run", "--backend", backend, "--out", str(out), "--quiet"])
                self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
                rep = json.loads(out.read_text(encoding="utf-8"))
                self.assertTrue(rep["accounting_ok"])
                self.assertEqual(rep["summary"]["skip"], len(oracle.MATRIX))
                self.assertEqual(rep["summary"]["pass"], 0)

    def test_local_backend_emits_valid_accounted_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "local.json"
            rc = oracle.main(["run", "--backend", "local", "--out", str(out), "--quiet"])
            self.assertIn(rc, (oracle.EXIT_PASS, oracle.EXIT_INCOMPLETE))
            rep = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(rep["accounting_ok"])
            self.assertEqual(rep["summary"]["total"], len(oracle.MATRIX))
            self.assertEqual(oracle.validate_report(rep), [])

    def test_parse_guest_output_and_validate_rejects_tampering(self) -> None:
        sample = "\n".join(
            [
                "booting moss kernel...",
                f'{guest.JSON_PREFIX}{json.dumps({"id": "nftables-batch", "status": "pass"})}',
                f'{guest.JSON_PREFIX}not-json',
            ]
        )
        parsed = oracle.parse_guest_output(sample)
        self.assertEqual(list(parsed.keys()), ["nftables-batch"])

        rep = oracle.build_report(mode="plan", backend="none", results_by_id={}, default_status="planned")
        self.assertEqual(oracle.validate_report(rep), [])
        bad_drop = dict(rep, checks=rep["checks"][:-1])
        self.assertTrue(oracle.validate_report(bad_drop))
        bad_dup = dict(rep, checks=rep["checks"] + [rep["checks"][0]])
        self.assertTrue(oracle.validate_report(bad_dup))
        bad_schema = dict(rep, schema="wrong/v0")
        self.assertTrue(oracle.validate_report(bad_schema))


if __name__ == "__main__":
    unittest.main()
