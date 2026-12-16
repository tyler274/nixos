"""Offline unit tests for symbolize.py, curie_qemu_debug.py, gdb_moss.py, and Firecracker auto-symbolization."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest

import curie_firecracker as cf
import curie_qemu_debug as cqd
import gdb_moss as gm
import symbolize as sym


class SymbolizerTests(unittest.TestCase):
    def test_extract_kernel_addresses_deduplicates_and_filters(self):
        log = "\n".join(
            [
                "PANIC at rip=0xffffffff80104abc rsp=0xffff888000012000",
                "#0 0xffffffff80104abc",
                "#1 0xffffffff80200100",
                "user ptr 0x00007fff00001000 ignored",
            ]
        )
        addrs = sym.extract_kernel_addresses(log)
        self.assertEqual(addrs, ["0xffffffff80104abc", "0xffffffff80200100"])

    def test_parse_llvm_gnu_style_with_inlines(self):
        addrs = ["0xffffffff80104abc", "0xffffffff80200100"]
        stdout = (
            "moss::memory::fault::handle_pf\n"
            "src/arch/x86_64/memory/fault.rs:88\n"
            "moss::exceptions::dispatch\n"
            "src/arch/x86_64/exceptions/mod.rs:210\n"
            "\n"
            "moss::kmain\n"
            "src/main.rs:42\n"
        )
        parsed = sym.parse_gnu_symbolizer_output(addrs, stdout)
        self.assertEqual(len(parsed["0xffffffff80104abc"]), 2)
        self.assertEqual(parsed["0xffffffff80104abc"][0].function, "moss::memory::fault::handle_pf")
        self.assertEqual(parsed["0xffffffff80200100"][0].location, "src/main.rs:42")

    def test_firecracker_auto_symbolizes_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            kernel.write_bytes(b"\x7fELF")
            fake_kvm = root / "kvm"
            fake_kvm.write_bytes(b"")
            log_path = root / "serial.log"

            fake_fc = root / "fc-panic"
            fake_fc.write_text(
                "#!/usr/bin/env bash\necho 'KERNEL PANIC rip=0xffffffff80123456'\necho 'CURIE_FC_EXIT=1'\n",
                encoding="utf-8",
            )
            fake_fc.chmod(fake_fc.stat().st_mode | stat.S_IXUSR)

            fake_sym = root / "llvm-symbolizer"
            fake_sym.write_text(
                "#!/usr/bin/env bash\nprintf 'moss::panic_handler\\nsrc/panic.rs:19\\n'\n",
                encoding="utf-8",
            )
            fake_sym.chmod(fake_sym.stat().st_mode | stat.S_IXUSR)

            rc = cf.main(
                [
                    "--kernel",
                    str(kernel),
                    "--no-initrd",
                    "--no-rootfs",
                    "--firecracker-bin",
                    str(fake_fc),
                    "--symbolizer-bin",
                    str(fake_sym),
                    "--kvm-device",
                    str(fake_kvm),
                    "--log",
                    str(log_path),
                    "--quiet",
                ]
            )
            self.assertEqual(rc, 1)
            logged = log_path.read_text(encoding="utf-8")
            self.assertIn("SYMBOLIZED KERNEL ADDRESSES", logged)
            self.assertIn("moss::panic_handler (src/panic.rs:19)", logged)


class QemuDebugTests(unittest.TestCase):
    def test_qemu_debug_pcie_nvme_virtio_gpu_xhci_and_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            ext4 = root / "rootfs.ext4"
            sqfs = root / "store.squashfs"
            for p in (kernel, ext4, sqfs):
                p.write_bytes(b"")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(
                    [
                        "--kernel",
                        str(kernel),
                        "--rw-rootfs",
                        str(ext4),
                        "--ro-drive",
                        str(sqfs),
                        "--nvme-size",
                        "64M",
                        "--virtio-gpu",
                        "--xhci",
                        "--trace-interrupts",
                        "--no-kvm",
                        "--gdb-port",
                        "2345",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["mode"], "curie-qemu-debug")
            cmd = data["command"]
            self.assertIn("q35", cmd)
            self.assertIn("tcp:127.0.0.1:2345", cmd)
            self.assertIn("-S", cmd)
            self.assertIn("tcg", cmd)
            self.assertTrue(any("nvme,drive=nvme0" in t for t in cmd))
            self.assertTrue(any("virtio-gpu-pci" in t for t in cmd))
            self.assertTrue(any("qemu-xhci" in t for t in cmd))
            self.assertTrue(any("readonly=on" in t for t in cmd))
            self.assertIn("gdb_moss.py", data["gdb_attach"])

    def test_moss_pcie_test_preset_smoke_and_gdb_modes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            kernel.write_bytes(b"\x7fELF")
            fake_kvm = root / "kvm"
            fake_kvm.write_bytes(b"")
            log_path = root / "pcie.log"

            # 1. Dry-run smoke mode enables NVMe + virtio-gpu + xHCI + --pcie-smoke without -S/-gdb
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(["--kernel", str(kernel), "--moss-pcie-test", "--dry-run"])
            self.assertEqual(rc, 0)
            smoke_plan = json.loads(buf.getvalue())
            self.assertEqual(smoke_plan["mode"], "moss-pcie-smoke")
            cmd = smoke_plan["command"]
            self.assertNotIn("-S", cmd)
            self.assertNotIn("-gdb", cmd)
            self.assertTrue(any("nvme,drive=nvme0" in t for t in cmd))
            self.assertTrue(any("virtio-gpu-pci" in t for t in cmd))
            self.assertTrue(any("qemu-xhci" in t for t in cmd))
            self.assertTrue(any("--pcie-smoke" in t for t in cmd))

            # 2. Dry-run with --gdb keeps full PCIe preset and adds -gdb + -S
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = cqd.main(["--kernel", str(kernel), "--moss-pcie-test", "--gdb", "--dry-run"])
            self.assertEqual(rc, 0)
            gdb_plan = json.loads(buf2.getvalue())
            self.assertEqual(gdb_plan["mode"], "curie-qemu-debug")
            self.assertIn("-S", gdb_plan["command"])
            self.assertIn("-gdb", gdb_plan["command"])

            # 3. Mock QEMU smoke execution verifying sentinel + auto-symbolization on panic
            fake_qemu = root / "qemu-ok"
            fake_qemu.write_text(
                "#!/usr/bin/env bash\necho 'MOSS_PCIE_OK nvme=1 virtio_gpu=1'\necho 'CURIE_FC_EXIT=0'\n",
                encoding="utf-8",
            )
            fake_qemu.chmod(fake_qemu.stat().st_mode | stat.S_IXUSR)
            rc = cqd.main(
                [
                    "--kernel",
                    str(kernel),
                    "--moss-pcie-test",
                    "--qemu-bin",
                    str(fake_qemu),
                    "--kvm-device",
                    str(fake_kvm),
                    "--expect-pattern",
                    "MOSS_PCIE_OK",
                    "--log",
                    str(log_path),
                    "--quiet",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("MOSS_PCIE_OK", log_path.read_text(encoding="utf-8"))

    def test_moss_nvme_gpu_test_preset_enables_amd_iommu_nvme_gpu_and_gdb_mode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            kernel.write_bytes(b"\x7fELF")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(["--kernel", str(kernel), "--moss-nvme-gpu-test", "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "moss-nvme-gpu-smoke")
            self.assertEqual(plan["iommu"], "amd")
            cmd = plan["command"]
            self.assertIn("q35,kernel-irqchip=split", cmd)
            self.assertIn("amd-iommu,intremap=on,device-iotlb=on", cmd)
            self.assertTrue(any("nvme,drive=nvme0" in t for t in cmd))
            self.assertTrue(any("virtio-gpu-pci" in t for t in cmd))
            self.assertTrue(any("--nvme-gpu-smoke" in t for t in cmd))
            self.assertNotIn("-S", cmd)

            # Verify --iommu intel override and --gdb toggle
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = cqd.main(
                    ["--kernel", str(kernel), "--moss-nvme-gpu-test", "--iommu", "intel", "--gdb", "--dry-run"]
                )
            self.assertEqual(rc, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["mode"], "curie-qemu-debug")
            self.assertEqual(plan2["iommu"], "intel")
            self.assertIn("intel-iommu,intremap=on,device-iotlb=on", plan2["command"])
            self.assertIn("-S", plan2["command"])

    def test_zfs_disk_virtio_nvme_and_missing_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            zfs_img = root / "zpool.img"
            kernel.write_bytes(b"\x7fELF")
            zfs_img.write_bytes(b"")

            # 1. Default virtio-blk-pci attachment for --zfs-disk
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(
                    ["--kernel", str(kernel), "--zfs-disk", str(zfs_img), "--dry-run"]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["zfs_disk"], str(zfs_img.resolve()))
            self.assertEqual(plan["zfs_bus"], "virtio")
            cmd = plan["command"]
            self.assertTrue(any("id=zfs0" in t and str(zfs_img.resolve()) in t for t in cmd))
            self.assertIn("virtio-blk-pci,drive=zfs0", cmd)

            # 2. NVMe attachment via --zfs-bus nvme
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = cqd.main(
                    [
                        "--kernel",
                        str(kernel),
                        "--zfs-disk",
                        str(zfs_img),
                        "--zfs-bus",
                        "nvme",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["zfs_bus"], "nvme")
            self.assertTrue(any("nvme,drive=zfs0,serial=CURIEZFS0" in t for t in plan2["command"]))

            # 3. Missing --zfs-disk fails closed with exit code 2 when not --dry-run
            missing = root / "missing.img"
            rc_missing = cqd.main(["--kernel", str(kernel), "--zfs-disk", str(missing)])
            self.assertEqual(rc_missing, 2)

    def test_gpu_input_oracle_dry_run_and_json_parser(self):
        sample = (
            "[    0.500] virtio_gpu loaded\r\n"
            'CURIE_GPU_INPUT_ORACLE_JSON={"passed":true,'
            '"drm":{"passed":true,"errno":0,"driver":"virtio_gpu","connectors":1,"crtcs":1,"dumb_handle":1,"detail":"ok"},'
            '"uinput":{"passed":true,"errno":0,"event_dev":"/dev/input/event0","events_read":4,"detail":"ok"}}\r\n'
            "CURIE_FC_EXIT=0\r\n"
        )
        parsed = cqd.parse_gpu_input_oracle_json(sample)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["passed"])
        self.assertEqual(parsed["drm"]["driver"], "virtio_gpu")
        self.assertEqual(parsed["uinput"]["event_dev"], "/dev/input/event0")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            guest = root / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(
                    [
                        "--gpu-input-oracle",
                        "--linux-oracle",
                        "--gpu-input-guest",
                        str(guest),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "gpu-input-oracle-linux")
            self.assertTrue(any("virtio-gpu-pci" in t for t in plan["command"]))
            self.assertNotIn("-S", plan["command"])

            moss = root / "moss.elf"
            moss_img = root / "moss.ext4"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = cqd.main(
                    [
                        "--moss-drm-uinput-test",
                        "--kernel",
                        str(moss),
                        "--gpu-input-moss-rootfs",
                        str(moss_img),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["mode"], "gpu-input-oracle-moss")
            self.assertTrue(any("--drm-uinput-smoke" in t for t in plan2["command"]))
            self.assertTrue(any("virtio-gpu-pci" in t for t in plan2["command"]))

            # Verify read-only 0444 --gpu-input-moss-rootfs is copied to a writable ephemeral file at runtime.
            moss.write_bytes(b"\x7fELF")
            moss_img.write_bytes(b"EXT4")
            moss_img.chmod(0o444)
            fake_kvm = root / "kvm"
            fake_kvm.write_bytes(b"")
            fake_qemu = root / "qemu-check-rw"
            fake_qemu.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "for a in sys.argv[1:]:\n"
                "    if a.startswith('id=vblk0,file='):\n"
                "        p = a.split('file=', 1)[1].split(',', 1)[0]\n"
                "        assert os.access(p, os.W_OK), f'not writable: {p}'\n"
                "print('CURIE_FC_EXIT=0')\n",
                encoding="utf-8",
            )
            fake_qemu.chmod(fake_qemu.stat().st_mode | stat.S_IXUSR)
            try:
                rc_rw = cqd.main(
                    [
                        "--moss-drm-uinput-test",
                        "--kernel",
                        str(moss),
                        "--gpu-input-moss-rootfs",
                        str(moss_img),
                        "--qemu-bin",
                        str(fake_qemu),
                        "--kvm-device",
                        str(fake_kvm),
                        "--quiet",
                    ]
                )
                self.assertEqual(rc_rw, 0)
            finally:
                moss_img.chmod(0o644)

    def test_moss_zfs_boot_test_preset_virtio_and_nvme_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            kernel.write_bytes(b"\x7fELF")

            # 1. Default virtio attachment with auto-generated plain.img plan
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(["--kernel", str(kernel), "--moss-zfs-boot-test", "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "moss-zfs-boot-smoke")
            self.assertIn("zfs_oracle_generate", plan)
            cmd = plan["command"]
            self.assertTrue(any("--automount=/zfs,zfs" in t for t in cmd))
            self.assertIn("virtio-blk-pci,drive=zfs0", cmd)

            # 2. Explicit --zfs-disk + --zfs-bus nvme skips zfs_oracle_generate
            zimg = root / "plain.img"
            zimg.write_bytes(b"ZFS")
            zimg.chmod(0o444)
            try:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cqd.main(
                        [
                            "--kernel",
                            str(kernel),
                            "--moss-zfs-boot-test",
                            "--zfs-disk",
                            str(zimg),
                            "--zfs-bus",
                            "nvme",
                            "--dry-run",
                        ]
                    )
                self.assertEqual(rc2, 0)
                plan2 = json.loads(buf2.getvalue())
                self.assertNotIn("zfs_oracle_generate", plan2)
                self.assertTrue(any("nvme,drive=zfs0,serial=CURIEZFS0" in t for t in plan2["command"]))
            finally:
                zimg.chmod(0o644)

            # 3. --zfs-rw appends curie_zfs_rw=1 and plans verify-image
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cqd.main(["--kernel", str(kernel), "--moss-zfs-boot-test", "--zfs-rw", "--dry-run"])
            self.assertEqual(rc3, 0)
            plan3 = json.loads(buf3.getvalue())
            self.assertTrue(plan3["zfs_rw"])
            self.assertEqual(plan3["zfs_verify_image"][1], "verify-image")
            self.assertTrue(any("curie_zfs_rw=1" in t for t in plan3["command"]))


class GdbMossHelperTests(unittest.TestCase):
    def test_canonical_and_pf_error_decoding(self):
        self.assertTrue(gm.is_canonical_48(0x0000_7FFF_FFFF_F000))
        self.assertTrue(gm.is_canonical_48(0xFFFF_8000_0000_0000))
        self.assertFalse(gm.is_canonical_48(0x0000_8000_0000_0000))
        self.assertFalse(gm.is_canonical_48(0x0123_4567_89AB_CDEF))

        bits = gm.decode_pf_error(0x7)  # P | W | U
        self.assertEqual(bits, ["P(protection-violation)", "W(write)", "U(user)"])

    def test_cpulocal_offsets_match_moss_percpu_layout(self):
        self.assertEqual(gm.CPULOCAL_OFFSETS["self_ptr"], 0)
        self.assertEqual(gm.CPULOCAL_OFFSETS["cpu_id"], 8)
        self.assertEqual(gm.CPULOCAL_APIC_META_OFFSET, 16)
        self.assertEqual(gm.CPULOCAL_OFFSETS["timer_irqs"], 24)
        self.assertEqual(gm.CPULOCAL_OFFSETS["ipi_irqs"], 32)
        self.assertEqual(gm.CPULOCAL_OFFSETS["kernel_rsp"], 40)
        self.assertEqual(gm.CPULOCAL_OFFSETS["user_rsp_scratch"], 48)
        self.assertEqual(gm.CPULOCAL_OFFSETS["active_pml4"], 56)
        self.assertEqual(gm.CPULOCAL_OFFSETS["elymalloc_tls"], 64)
        self.assertEqual(gm.CPULOCAL_OFFSETS["tlb_req"], 128)
        self.assertEqual(gm.CPULOCAL_OFFSETS["tlb_ack"], 136)

    def test_four_level_page_table_walk_4k_and_2m_and_cow_flags(self):
        # Build synthetic 4-level tables in physical memory map.
        pml4_phys = 0x1000
        pdpt_phys = 0x2000
        pd_phys = 0x3000
        pt_phys = 0x4000
        target_va = 0xFFFF_8000_0020_5123

        pml4_idx = (target_va >> 39) & 0x1FF
        pdpt_idx = (target_va >> 30) & 0x1FF
        pd_idx = (target_va >> 21) & 0x1FF
        pt_idx = (target_va >> 12) & 0x1FF

        phys_mem = {
            pml4_phys + pml4_idx * 8: pdpt_phys | 0x3,
            pdpt_phys + pdpt_idx * 8: pd_phys | 0x3,
            pd_phys + pd_idx * 8: pt_phys | 0x3,
            # Mapped 4 KiB page at phys 0x0050_0000 with P|US|COW(bit9)|NX(bit63)
            pt_phys + pt_idx * 8: 0x0050_0000 | 0x1 | (1 << 2) | (1 << 9) | (1 << 63),
        }

        res = gm.walk_page_table(target_va, pml4_phys, lambda p: phys_mem.get(p, 0))
        self.assertTrue(res.canonical)
        self.assertTrue(res.mapped)
        self.assertEqual(res.page_size, 4096)
        self.assertEqual(res.phys_addr, 0x0050_0123)
        self.assertIn("COW", res.steps[-1].flags)
        self.assertIn("NX", res.steps[-1].flags)
        self.assertIn("MAPPED phys=0x0000000000500123", gm.format_walk_result(res))

        # Test 2 MiB huge page leaf at PD level with PAT bit 12 + PWT (WC)
        huge_va = 0xFFFF_8000_0040_0ABC
        huge_pd_idx = (huge_va >> 21) & 0x1FF
        phys_mem[pd_phys + huge_pd_idx * 8] = 0x0100_0000 | 0x3 | (1 << 7) | (1 << 3) | (1 << 12)
        huge_res = gm.walk_page_table(huge_va, pml4_phys, lambda p: phys_mem.get(p, 0))
        self.assertTrue(huge_res.mapped)
        self.assertEqual(huge_res.page_size, 1 << 21)
        self.assertEqual(huge_res.phys_addr, 0x0100_0ABC)
        self.assertIn("PS", huge_res.steps[-1].flags)
        self.assertIn("PAT", huge_res.steps[-1].flags)

        # Non-canonical VA fails cleanly
        bad_res = gm.walk_page_table(0x0000_8000_0000_0000, pml4_phys, lambda p: 0)
        self.assertFalse(bad_res.canonical)
        self.assertFalse(bad_res.mapped)

    def test_qemu_debug_kvm_vmm_test_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            guest_dir = Path(td) / "kvm-vmm-guest"
            guest_dir.mkdir()
            (guest_dir / "vmlinux").write_bytes(b"vmlinux")
            (guest_dir / "initrd").write_bytes(b"initrd")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cqd.main(
                    [
                        "--kvm-vmm-test",
                        "--kvm-vmm-guest",
                        str(guest_dir),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "kvm-vmm-test")
            self.assertIn("host,+svm", plan["command"])
            self.assertIn("-enable-kvm", plan["command"])

            buf_n = io.StringIO()
            with redirect_stdout(buf_n):
                rc_n = cqd.main(
                    [
                        "--nested-vmm-test",
                        "--kvm-vmm-guest",
                        str(guest_dir),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_n, 0)
            nplan = json.loads(buf_n.getvalue())
            self.assertEqual(nplan["mode"], "nested-vmm-test")
            self.assertIn("host,+svm", nplan["command"])
            append_idx = nplan["command"].index("-append") + 1
            self.assertIn("curie_kvm_nested=1", nplan["command"][append_idx])
            self.assertIn("kvm_amd.nested=1", nplan["command"][append_idx])


if __name__ == "__main__":
    unittest.main()
