"""Tests for vm.py's host side: initramfs and ISO building, the QEMU command
line and how the guest's console output is judged. QEMU, xorriso and busybox
are replaced by stand-ins, so these run anywhere; the real boot is
test_irc_pki_sim.py's test_vm_reverifies_archive.
"""

from __future__ import annotations

import gzip
import hashlib
import lzma
import os
import struct
import subprocess
import sys

import pytest
import zstandard

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import vm  # noqa: E402

HEAD = "ab" * 32


def elf(interp: bool) -> bytes:
    """A 64-bit little-endian ELF header with one or two program headers."""
    phoff, phentsize = 64, 56
    types = [1, 3] if interp else [1]
    header = bytearray(phoff + phentsize * len(types))
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", header, 0x20, phoff)
    struct.pack_into("<HH", header, 0x36, phentsize, len(types))
    for i, p_type in enumerate(types):
        struct.pack_into("<I", header, phoff + i * phentsize, p_type)
    return bytes(header)


def parse_cpio(blob: bytes) -> dict[str, tuple[int, bytes]]:
    """Read back a newc archive: name -> (mode, data)."""
    entries, pos = {}, 0
    while True:
        assert blob[pos:pos + 6] == b"070701"
        fields = [int(blob[pos + 6 + 8 * i:pos + 14 + 8 * i], 16) for i in range(13)]
        mode, size, namesize = fields[1], fields[6], fields[11]
        name_start = pos + 110
        name = blob[name_start:name_start + namesize - 1].decode()
        data_start = name_start + namesize + (4 - (110 + namesize) % 4) % 4
        assert data_start % 4 == 0
        data = blob[data_start:data_start + size]
        pos = data_start + size + (4 - size % 4) % 4
        if name == "TRAILER!!!":
            return entries
        entries[name] = (mode, data)


def test_cpio_newc_round_trip():
    blob = vm._cpio_newc([("bin", 0o40755, b""), ("init", 0o100755, b"#!/bin/sh\n"),
                          ("odd", 0o100644, b"abc")])
    assert len(blob) % 4 == 0
    assert parse_cpio(blob) == {"bin": (0o40755, b""), "init": (0o100755, b"#!/bin/sh\n"),
                                "odd": (0o100644, b"abc")}


@pytest.mark.parametrize(
    ("out", "files", "head", "expected"),
    [
        (f"VM_MANIFEST_OK 4\nVM_CHAIN_OK 9 {HEAD}\nVM_DONE\n", 4, HEAD,
         {"manifest_ok": True, "chain_ok": True, "guest_chain_head": HEAD, "guest_lines": 9,
          "finished": True}),
        (f"VM_MANIFEST_OK 3\nVM_CHAIN_OK 9 {HEAD}\n", 4, "cd" * 32,
         {"manifest_ok": False, "chain_ok": False, "guest_chain_head": HEAD, "guest_lines": 9,
          "finished": False}),
        ("VM_MOUNT_FAIL\nVM_DONE\n", 4, HEAD,
         {"manifest_ok": False, "chain_ok": False, "guest_chain_head": None, "guest_lines": None,
          "finished": True}),
    ],
)
def test_parse_console(out, files, head, expected):
    assert vm._parse_console(out, files, head) == {"files": files, **expected}


def test_qemu_opt_and_absolute():
    assert vm._qemu_opt("/runs/a,b/ceremony.iso") == "/runs/a,,b/ceremony.iso"
    vm._absolute("/a", "/b")
    with pytest.raises(ValueError, match="'-o' is not absolute"):
        vm._absolute("/a", "-o")


def test_has_interp():
    assert vm._has_interp(elf(interp=True)) is True
    assert vm._has_interp(elf(interp=False)) is False
    with pytest.raises(vm.VmUnavailable, match="not a 64-bit little-endian ELF"):
        vm._has_interp(b"MZ" + bytes(62))


def test_kernel_release(tmp_path):
    image = tmp_path / "vmlinuz-6.1.0-21-amd64"
    image.write_bytes(b"kernel")
    link = tmp_path / "vmlinuz"
    link.symlink_to(image.name)
    assert vm._kernel_release(str(link)) == "6.1.0-21-amd64"
    assert vm._kernel_release(str(tmp_path / "bzImage")) is None


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A fake /boot and /lib/modules for one kernel release."""
    boot, modules = tmp_path / "boot", tmp_path / "modules"
    boot.mkdir()
    (boot / "vmlinuz-6.1.0-t").write_bytes(b"kernel")
    isofs = modules / "6.1.0-t" / "kernel" / "fs" / "isofs"
    isofs.mkdir(parents=True)
    monkeypatch.setattr(vm, "BOOT_DIR", str(boot))
    monkeypatch.setattr(vm, "MODULES_DIR", str(modules))
    return boot, isofs


@pytest.mark.parametrize(
    ("suffix", "pack"),
    [
        (".ko", bytes),
        (".ko.xz", lzma.compress),
        (".ko.gz", gzip.compress),
        (".ko.zst", lambda raw: zstandard.ZstdCompressor().compress(raw)),
    ],
)
def test_isofs_module_is_decompressed(host, suffix, pack):
    _, isofs = host
    (isofs / f"isofs{suffix}").write_bytes(pack(b"\x7fELF module"))
    assert vm._isofs_module("6.1.0-t") == b"\x7fELF module"


def test_isofs_builtin_needs_no_module(host):
    boot, _ = host
    (boot / "config-6.1.0-t").write_text("CONFIG_ISO9660_FS=y\n")
    assert vm._isofs_builtin("6.1.0-t") is True
    assert vm._isofs_module("6.1.0-t") is None
    assert vm._isofs_builtin(None) is False


def test_isofs_module_missing_or_unreadable(host):
    boot, isofs = host
    (boot / "config-6.1.0-t").write_text("CONFIG_ISO9660_FS=m\n")
    (isofs / "isofs.ko.bz2").write_bytes(b"unknown compression")
    with pytest.raises(vm.VmUnavailable, match="no isofs module found"):
        vm._isofs_module("6.1.0-t")


def test_unzstd_without_zstandard(monkeypatch):
    monkeypatch.setitem(sys.modules, "zstandard", None)
    with pytest.raises(vm.VmUnavailable, match="pip install zstandard"):
        vm._unzstd(b"")


@pytest.fixture
def busybox(tmp_path, monkeypatch):
    path = tmp_path / "busybox"
    path.write_bytes(elf(interp=False))
    monkeypatch.setattr(vm.shutil, "which", lambda name: str(path) if name == "busybox" else None)
    return path


def test_build_initramfs_with_isofs_module(host, busybox, tmp_path):
    boot, isofs = host
    (isofs / "isofs.ko").write_bytes(b"module")
    initrd = tmp_path / "initrd.gz"
    vm.build_initramfs(str(initrd), str(boot / "vmlinuz-6.1.0-t"))
    entries = parse_cpio(gzip.decompress(initrd.read_bytes()))
    assert entries["init"] == (0o100755, vm.INIT.encode())
    assert entries["bin/busybox"] == (0o100755, busybox.read_bytes())
    assert entries["isofs.ko"] == (0o100644, b"module")
    assert entries["tmp"][0] == 0o41777


def test_build_initramfs_refuses_dynamic_or_missing_busybox(host, busybox, tmp_path, monkeypatch):
    boot, _ = host
    kernel = str(boot / "vmlinuz-6.1.0-t")
    busybox.write_bytes(elf(interp=True))
    with pytest.raises(vm.VmUnavailable, match="dynamically linked"):
        vm.build_initramfs(str(tmp_path / "initrd.gz"), kernel)
    monkeypatch.setattr(vm.shutil, "which", lambda name: None)
    monkeypatch.setattr(vm.os.path, "exists", lambda path: False)
    with pytest.raises(vm.VmUnavailable, match="static busybox not found"):
        vm.build_initramfs(str(tmp_path / "initrd.gz"), kernel)


@pytest.fixture
def run(tmp_path):
    """A finished run directory as safepath.run_dir expects it."""
    d = tmp_path / "run"
    for rel, data in (("pki/root.der", b"\x30\x00"), ("pki/roster.json", b"{}"),
                      ("irc/server.log", b"line\tabc\n"), ("script.json", b"[]")):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data)
    (d / "pki" / "root.link").symlink_to("root.der")
    return d


class Recorder:
    def __init__(self, stdout: str = ""):
        self.calls: list[list[str]] = []
        self.stdout = stdout

    def __call__(self, cmd, **_kwargs):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=self.stdout, stderr="")


def test_build_iso_stages_files_and_manifest(run, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(vm.shutil, "which", lambda name: "/usr/bin/xorriso")
    monkeypatch.setattr(vm.subprocess, "run", recorder)
    files = vm.build_iso(str(run), str(run / "ceremony.iso"), {"ok": True})
    assert files == ["chain.sh", "irc/server.log", "pki/root.der", "pki/root.link",
                     "pki/roster.json", "script.json", "verify-report.json"]
    stage = run / "vm" / "iso"
    assert os.path.islink(stage / "pki" / "root.link")
    manifest = (stage / "MANIFEST.sha256").read_text().splitlines()
    assert manifest[1] == hashlib.sha256(b"line\tabc\n").hexdigest() + "  irc/server.log"
    assert len(manifest) == len(files)
    assert recorder.calls == [["/usr/bin/xorriso", "-as", "mkisofs", "-quiet", "-r", "-V",
                               "IRCPKI_CEREMONY", "-o", str(run / "ceremony.iso"), str(stage)]]


def test_build_iso_needs_xorriso(run, monkeypatch):
    monkeypatch.setattr(vm.shutil, "which", lambda name: None)
    with pytest.raises(vm.VmUnavailable, match="xorriso not found"):
        vm.build_iso(str(run), str(run / "ceremony.iso"), {})


def test_run_vm_command_line(tmp_path, monkeypatch):
    kernel = tmp_path / "vmlinuz-6.1.0-t"
    kernel.write_bytes(b"kernel")
    recorder = Recorder(stdout="VM_DONE\n")
    monkeypatch.setattr(vm.shutil, "which", lambda name: "/usr/bin/qemu-system-x86_64")
    monkeypatch.setattr(vm.subprocess, "run", recorder)
    monkeypatch.setattr(vm.os, "access", lambda path, mode: False)
    iso = str(tmp_path / "a,b.iso")
    assert vm.run_vm(iso, str(tmp_path / "initrd.gz"), str(kernel)) == "VM_DONE\n"
    cmd = recorder.calls[0]
    assert cmd[:3] == ["/usr/bin/qemu-system-x86_64", "-machine", "pc,accel=tcg"]
    assert cmd[cmd.index("-kernel") + 1] == str(kernel)
    assert cmd[-1] == f"file={tmp_path}/a,,b.iso,media=cdrom,readonly=on,format=raw"
    with pytest.raises(ValueError):
        vm.run_vm("relative.iso", str(tmp_path / "initrd.gz"), str(kernel))
    monkeypatch.setattr(vm.shutil, "which", lambda name: None)
    with pytest.raises(vm.VmUnavailable, match="qemu-system-x86_64 not found"):
        vm.run_vm(iso, str(tmp_path / "initrd.gz"), str(kernel))


def test_verify_in_vm_end_to_end(run, host, busybox, monkeypatch):
    boot, isofs = host
    (isofs / "isofs.ko").write_bytes(b"module")
    console = f"VM_MANIFEST_OK 6\nVM_CHAIN_OK 1 {HEAD}\nVM_DONE\n"
    recorder = Recorder(stdout=console)
    tools = {"busybox": str(busybox), "xorriso": "/usr/bin/xorriso",
             "qemu-system-x86_64": "/usr/bin/qemu-system-x86_64"}
    monkeypatch.setattr(vm.shutil, "which", tools.get)
    monkeypatch.setattr(vm.subprocess, "run", recorder)
    (run / "pki" / "root.link").unlink()

    def fake_xorriso_output(cmd, **kwargs):
        if cmd[0].endswith("xorriso"):
            with open(cmd[cmd.index("-o") + 1], "wb") as f:
                f.write(b"ISO9660")
        return recorder(cmd, **kwargs)

    monkeypatch.setattr(vm.subprocess, "run", fake_xorriso_output)
    result = vm.verify_in_vm(str(run), {"log_head": HEAD}, kernel=str(boot / "vmlinuz-6.1.0-t"))
    assert result == {"iso": "ceremony.iso", "iso_sha256": hashlib.sha256(b"ISO9660").hexdigest(),
                      "manifest_ok": True, "files": 6, "chain_ok": True,
                      "guest_chain_head": HEAD, "guest_lines": 1, "finished": True, "ok": True}
    assert (run / "vm" / "console.log").read_text() == console
    assert (run / "vm" / "initrd.gz").is_file()


def test_verify_in_vm_kernel_problems(run, host, monkeypatch):
    boot, _ = host
    with pytest.raises(vm.VmUnavailable, match="is not a vmlinuz kernel image"):
        vm.verify_in_vm(str(run), {}, kernel=str(boot / "bzImage"))
    monkeypatch.setattr(vm.os, "access", lambda path, mode: False)
    with pytest.raises(vm.VmUnavailable, match="not readable"):
        vm.verify_in_vm(str(run), {}, kernel=str(boot / "vmlinuz-6.1.0-t"))
