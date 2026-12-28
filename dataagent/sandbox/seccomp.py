"""Classic BPF for Bubblewrap's --seccomp. Only the workload gets this filter.

Bubblewrap needs mount and namespace syscalls to prepare the session. It installs
this program after setup and before exec, so the shell and its children inherit it.
"""

import errno
import os
import struct
import sys
from functools import cache

# Linux UAPI: linux/filter.h, linux/seccomp.h and struct seccomp_data.
_LD_ABS = 0x20
_JEQ = 0x15
_JSET = 0x45
_RET = 0x06
_ALLOW = 0x7FFF0000
_DENY = 0x00050000 | errno.EPERM
_ACCESS_DENIED = 0x00050000 | errno.EACCES
_NO_SYSCALL = 0x00050000 | errno.ENOSYS
_KILL_PROCESS = 0x80000000
_NR, _ARCH, _ARG0 = 0, 4, 16

# linux/audit.h and the x86-64 / asm-generic syscall tables, respectively.
# Columns: audit architecture, clone, (mount, umount2, pivot_root, chroot, unshare, setns).
_ABI = {
    "x86_64": (0xC000003E, 56, (165, 166, 155, 161, 272, 308)),
    "aarch64": (0xC00000B7, 220, (40, 39, 41, 51, 97, 268)),
}
# Ported from OpenSandbox release-1.3.1, components/execd/pkg/isolation/seccomp_gen.go
# Copyright 2026 The OpenSandbox Authors, Apache-2.0. Keep DataAgent's EPERM for
# overlapping mount and namespace rules above. The remaining rules use EACCES.
# Linux syscall numbers in x86_64, AArch64 order. I/O port calls are x86-only.
_RESTRICTED = (
    # The service creates a process group per command. Keep descendants in it
    # for cancellation and cleanup in the shared PID namespace.
    (112, 157),  # setsid
    (109, 154),  # setpgid
    (438, 438),  # pidfd_getfd
    (101, 117),  # ptrace
    (310, 270),  # process_vm_readv
    (311, 271),  # process_vm_writev
    (312, 272),  # kcmp
    (175, 105),  # init_module
    (313, 273),  # finit_module
    (176, 106),  # delete_module
    (321, 280),  # bpf
    (317, 277),  # seccomp
    (135, 92),  # personality
    (248, 217),  # add_key
    (249, 218),  # request_key
    (250, 219),  # keyctl
    (172, None),  # iopl
    (173, None),  # ioperm
    (169, 142),  # reboot
    (103, 116),  # syslog
    (167, 224),  # swapon
    (168, 225),  # swapoff
    (303, 264),  # name_to_handle_at
    (304, 265),  # open_by_handle_at
    (323, 282),  # userfaultfd
    (246, 104),  # kexec_load
    (320, 294),  # kexec_file_load
    (163, 89),  # acct
)
# open_tree, move_mount, fsopen, fsconfig, fsmount, fspick, mount_setattr, open_tree_attr
_MOUNT_API = (428, 429, 430, 431, 432, 433, 442, 467)
_CLONE3 = 435
# CLONE_NEW{NS,CGROUP,UTS,IPC,USER,PID,NET}. Legacy clone uses the low byte for a signal.
_NEW_NAMESPACES = 0x7E020000


def _insn(code: int, value: int, *, yes: int = 0, no: int = 0) -> bytes:
    """One sock_filter instruction. Branch offsets count instructions to skip."""
    return struct.pack("=HBBI", code, yes, no, value)


@cache
def command_filter() -> bytes:
    machine = os.uname().machine
    if machine not in _ABI or sys.byteorder != "little" or struct.calcsize("P") != 8:
        raise OSError(f"Unsupported session sandbox seccomp architecture: {machine}")
    arch, clone, denied = _ABI[machine]
    program = [
        _insn(_LD_ABS, _ARCH),
        _insn(_JEQ, arch, yes=1),
        _insn(_RET, _KILL_PROCESS),
        _insn(_LD_ABS, _NR),
        # The x32 ABI shares AUDIT_ARCH_X86_64 but uses a different syscall table.
        _insn(_JSET, 0x40000000, no=1),
        _insn(_RET, _NO_SYSCALL),
    ]
    for nr in (*denied, *_MOUNT_API):
        program.extend((_insn(_JEQ, nr, no=1), _insn(_RET, _DENY)))
    column = 0 if machine == "x86_64" else 1
    for pair in _RESTRICTED:
        nr = pair[column]
        if nr is not None:
            program.extend((_insn(_JEQ, nr, no=1), _insn(_RET, _ACCESS_DENIED)))
    program.extend(
        (
            # clone3 passes flags by pointer. ENOSYS lets libc retry ordinary
            # thread/process creation using clone, whose flags we can inspect.
            _insn(_JEQ, _CLONE3, no=1),
            _insn(_RET, _NO_SYSCALL),
            _insn(_JEQ, clone, no=3),
            _insn(_LD_ABS, _ARG0),
            _insn(_JSET, _NEW_NAMESPACES, no=1),
            _insn(_RET, _DENY),
            _insn(_RET, _ALLOW),
        )
    )
    return b"".join(program)
