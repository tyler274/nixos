"""Unit tests for `.#curie-stage2-oracle` (DAB-659)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curie_stage2_oracle as s2  # noqa: E402


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = s2.main(argv)
    return rc, json.loads(buf.getvalue())


class Stage2OracleTest(unittest.TestCase):
    def test_plan_emits_all_five_stages_and_exits_incomplete(self) -> None:
        rc, report = _run_cli(["plan"])
        self.assertEqual(rc, s2.EXIT_INCOMPLETE)
        self.assertEqual(report["schema"], s2.SCHEMA)
        self.assertTrue(report["accounting_ok"])
        self.assertTrue(report["ephemeral_pki_only"])
        self.assertEqual(report["inventory"]["stage_count"], 5)
        self.assertEqual(
            tuple(report["inventory"]["stage_ids"]),
            (
                "philia093_elysia_zfs_mount",
                "dhcp_ipv6_network",
                "net_fw_rules",
                "wireguard_handshake",
                "sunset_ssh_login",
            ),
        )
        self.assertEqual(report["summary"], {"pass": 0, "fail": 0, "skipped": 0, "planned": 5, "total": 5})
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_all_pass_report_validates_with_exit_zero(self) -> None:
        entries = {
            sid: {
                "status": "pass",
                "detail": "ok",
                **({"mounted_datasets": list(s2.REQUIRED_ZFS_DATASETS)} if sid == "philia093_elysia_zfs_mount" else {}),
            }
            for sid in s2.STAGE_IDS
        }
        report = s2.build_report(mode="run:qemu-kvm", entries=entries)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["overall"]["verdict"], "pass")
        self.assertEqual(report["overall"]["exit_code"], s2.EXIT_PASS)
        self.assertEqual(s2.validate_accounting(report), [])

    def test_validate_rejects_missing_stage_bad_summary_and_non_ephemeral_pki(self) -> None:
        _, report = _run_cli(["plan"])
        bad = json.loads(json.dumps(report))
        del bad["stages"]["sunset_ssh_login"]
        bad["ephemeral_pki_only"] = False
        bad["summary"]["planned"] = 99
        errors = s2.validate_accounting(bad)
        self.assertTrue(any("missing stages" in e for e in errors))
        self.assertTrue(any("ephemeral_pki_only" in e for e in errors))
        self.assertTrue(any("summary.planned" in e for e in errors))

    def test_validate_rejects_skipped_without_reason_and_bad_datasets(self) -> None:
        _, report = _run_cli(["plan"])
        bad = json.loads(json.dumps(report))
        bad["stages"]["net_fw_rules"]["status"] = "skipped"
        bad["required_zfs_datasets"] = ["rpool/ROOT"]
        errors = s2.validate_accounting(bad)
        self.assertTrue(any("must include a reason" in e for e in errors))
        self.assertTrue(any("required_zfs_datasets" in e for e in errors))

    def test_ephemeral_workspace_guard_blocks_protected_paths(self) -> None:
        for protected in (
            "/var/lib/sbctl",
            "/var/lib/sbctl/keys",
            "/etc/secureboot",
            "/boot",
            "/boot/EFI",
            "/efi",
            "/sys/firmware/efi/efivars",
        ):
            with self.assertRaises(ValueError):
                s2.validate_ephemeral_workspace(Path(protected))

    def test_qemu_command_enforces_ovmf_swtpm_ipv6_and_port_forwards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cmd = s2.build_stage2_qemu_command(
                qemu_bin="/nix/store/qemu/bin/qemu-system-x86_64",
                ovmf_code=d / "OVMF_CODE.fd",
                ovmf_vars_copy=d / "OVMF_VARS.fd",
                tpm_sock=d / "swtpm.sock",
                esp_img=d / "esp.img",
                zfs_img=d / "zfs.img",
                serial_log=d / "serial.log",
                accel="kvm",
                vcpus=4,
                mem_mib=2048,
                ssh_host_port=2222,
                wg_host_port=51820,
            )
            joined = " ".join(cmd)
            self.assertIn("q35,smm=on", joined)
            self.assertIn("driver=cfi.pflash01,property=secure,value=on", joined)
            self.assertIn("tpm-crb,tpmdev=tpm0", joined)
            self.assertIn("nvme,drive=zfs0,serial=ELYSIA2STAGE0", joined)
            self.assertIn("ipv6=on,ipv6-net=fd00:659::/64", joined)
            self.assertIn("hostfwd=tcp:127.0.0.1:2222-:22", joined)
            self.assertIn("hostfwd=udp:127.0.0.1:51820-:51820", joined)
            self.assertIn("-display none", joined)

    def test_qemu_command_rejects_privileged_ports_and_bad_accel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            with self.assertRaises(ValueError):
                s2.build_stage2_qemu_command(
                    qemu_bin="qemu",
                    ovmf_code=d / "code.fd",
                    ovmf_vars_copy=d / "vars.fd",
                    tpm_sock=d / "t.sock",
                    esp_img=d / "e.img",
                    zfs_img=d / "z.img",
                    serial_log=d / "s.log",
                    ssh_host_port=22,
                )
            with self.assertRaises(ValueError):
                s2.build_stage2_qemu_command(
                    qemu_bin="qemu",
                    ovmf_code=d / "code.fd",
                    ovmf_vars_copy=d / "vars.fd",
                    tpm_sock=d / "t.sock",
                    esp_img=d / "e.img",
                    zfs_img=d / "z.img",
                    serial_log=d / "s.log",
                    accel="hvf",
                )

    def test_parse_stage2_serial_enforces_required_zfs_datasets(self) -> None:
        sample = "\n".join(
            [
                "noise line",
                f'{s2.JSON_PREFIX}{{"id":"philia093_elysia_zfs_mount","status":"pass","mounted_datasets":["rpool/ROOT","rpool/home"]}}',
                f'{s2.JSON_PREFIX}{{"id":"dhcp_ipv6_network","status":"pass","detail":"lease ok"}}',
                f'{s2.JSON_PREFIX}{{"id":"unknown_stage","status":"pass"}}',
                f"{s2.JSON_PREFIX}{{bad-json",
            ]
        )
        parsed = s2.parse_stage2_serial(sample)
        self.assertEqual(set(parsed.keys()), {"philia093_elysia_zfs_mount", "dhcp_ipv6_network"})
        self.assertEqual(parsed["philia093_elysia_zfs_mount"]["status"], "fail")
        self.assertIn("missing required ZFS datasets", parsed["philia093_elysia_zfs_mount"]["detail"])
        self.assertEqual(parsed["dhcp_ipv6_network"]["status"], "pass")

        full = (
            f'{s2.JSON_PREFIX}{{"id":"philia093_elysia_zfs_mount","status":"pass",'
            f'"mounted_datasets":{json.dumps(list(s2.REQUIRED_ZFS_DATASETS))}}}'
        )
        self.assertEqual(s2.parse_stage2_serial(full)["philia093_elysia_zfs_mount"]["status"], "pass")

    def test_run_without_guest_images_reports_honest_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stage2.json"
            rc, report = _run_cli(["run", "--out", str(out)])
            self.assertTrue(out.is_file())
        self.assertEqual(rc, s2.EXIT_INCOMPLETE)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 0)
        self.assertEqual(report["summary"]["skipped"], 5)
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_run_with_missing_guest_images_reports_honest_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, report = _run_cli(
                [
                    "run",
                    "--esp-img",
                    str(Path(td) / "missing-esp.img"),
                    "--zfs-img",
                    str(Path(td) / "missing-zfs.img"),
                ]
            )
        self.assertEqual(rc, s2.EXIT_INCOMPLETE)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["skipped"], 5)
        self.assertEqual(report["stages"]["philia093_elysia_zfs_mount"]["status"], "skipped:missing-guest-image")

    def test_qemu_command_rejects_protected_guest_images(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for bad_esp, bad_zfs in (
                (Path("/boot/esp.img"), d / "zfs.img"),
                (d / "esp.img", Path("/var/lib/sbctl/zfs.img")),
            ):
                with self.assertRaises(ValueError):
                    s2.build_stage2_qemu_command(
                        qemu_bin="qemu",
                        ovmf_code=d / "code.fd",
                        ovmf_vars_copy=d / "vars.fd",
                        tpm_sock=d / "t.sock",
                        esp_img=bad_esp,
                        zfs_img=bad_zfs,
                        serial_log=d / "s.log",
                    )

    def test_run_fails_closed_on_protected_guest_image_path(self) -> None:
        rc, report = _run_cli(["run", "--zfs-img", "/boot/zfs.img"])
        self.assertEqual(rc, s2.EXIT_FAIL)
        self.assertEqual(report["overall"]["verdict"], "fail")
        self.assertEqual(report["summary"]["fail"], 5)
        self.assertIn("protected host path", report["gaps"][0])

    def test_validate_rejects_missing_or_non_dict_overall(self) -> None:
        _, report = _run_cli(["plan"])
        missing_overall = json.loads(json.dumps(report))
        del missing_overall["overall"]
        self.assertTrue(any("overall must be a dict" in e for e in s2.validate_accounting(missing_overall)))
        bad_overall = json.loads(json.dumps(report))
        bad_overall["overall"] = "pass"
        self.assertTrue(any("overall must be a dict" in e for e in s2.validate_accounting(bad_overall)))

    def test_run_with_partial_guest_image_arg_reports_missing_partner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            esp = Path(td) / "esp.img"
            esp.write_bytes(b"")
            rc, report = _run_cli(["run", "--esp-img", str(esp)])
        self.assertEqual(rc, s2.EXIT_INCOMPLETE)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["skipped"], 5)
        self.assertEqual(report["stages"]["philia093_elysia_zfs_mount"]["status"], "skipped:missing-guest-image")
        self.assertIn("zfs-img=<unset>", report["gaps"][0])

    def test_validate_cli_and_render_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rep_path = Path(td) / "plan.json"
            rc, _ = _run_cli(["plan", "--out", str(rep_path)])
            self.assertEqual(rc, s2.EXIT_INCOMPLETE)
            rc_val, val_payload = _run_cli(["validate", "--report", str(rep_path)])
            self.assertEqual(rc_val, s2.EXIT_PASS)
            self.assertTrue(val_payload["accounting_ok"])

            rc_ren, ren_payload = _run_cli(["render-cmd", "--accel", "tcg"])
            self.assertEqual(rc_ren, s2.EXIT_PASS)
            self.assertTrue(ren_payload["ephemeral_pki_only"])
            self.assertIn("swtpm", ren_payload["swtpm_cmd"][0])
            self.assertIn("-accel", ren_payload["qemu_cmd"])


if __name__ == "__main__":
    unittest.main()
