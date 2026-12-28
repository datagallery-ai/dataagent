"""Read-only program mounts shared by session registration and the Linux launcher."""

import site
import sys
import sysconfig
from functools import cache
from pathlib import Path

_SYSTEM_ROOTS = ("/bin", "/usr/bin", "/usr/local/bin", "/lib64", "/usr/lib64")
# /etc is never exposed as a whole: credentials a deployment injects there stay invisible.
_ETC_ENTRIES = (
    "passwd",
    "group",
    "nsswitch.conf",
    "hosts",
    "resolv.conf",
    "host.conf",
    "gai.conf",
    "hostname",
    "services",
    "protocols",
    "localtime",
    "timezone",
    "os-release",
    "lsb-release",
    "debian_version",
    "alpine-release",
    "centos-release",
    "redhat-release",
    "system-release",
    "ld.so.cache",
    "ld.so.conf",
    "alternatives",
    "ld.so.conf.d",
    "ssl/certs",
    "ssl/openssl.cnf",
    "ssl/cert.pem",
    "ca-certificates",
    "pki/tls/certs/ca-bundle.crt",
)


def interpreter_path() -> Path:
    """Keep venv links and their read-only mount independent of uv version aliases."""
    return Path(sys.executable).resolve()


@cache
def readonly_roots() -> tuple[Path, ...]:
    """System tools, the service's Python environment and the installed DataAgent package.

    System roots keep their literal names: on merged-usr systems ``/bin`` resolves below
    ``/usr``, and the sandbox still needs a ``/bin`` of its own. None of this changes while
    the service runs, so the paths are resolved once per process.
    """
    roots = [Path(name) for name in _SYSTEM_ROOTS if Path(name).is_dir()]
    # Preserve merged-usr aliases without exposing all of /usr, /lib or the
    # service prefix (which can also contain service configuration).
    arch = sysconfig.get_config_var("MULTIARCH")
    for base in (Path("/lib"), Path("/usr/lib"), Path("/usr/local/lib")):
        if arch and (base / arch).is_dir():
            roots.append(base / arch)
        else:
            roots.extend(base.glob("*.so*"))
    # The ELF interpreter is requested by its literal path above the multiarch
    # directory, even when that path is a symlink into the mounted directory.
    loader = Path("/lib/ld-linux-aarch64.so.1")
    if loader.is_file():
        roots.append(loader)
    # Session venv symlinks can point outside /usr/bin (e.g. an /opt Python build).
    # Mount only the resolved binary, never its deployment directory.
    interpreter = interpreter_path()
    if not any(interpreter.is_relative_to(root) for root in roots):
        roots.append(interpreter)
    roots.append(Path(sysconfig.get_path("stdlib")).resolve())
    roots.extend(Path(path).resolve() for path in site.getsitepackages() if Path(path).is_dir())
    roots.append(Path(__file__).resolve().parents[1])
    roots.extend(Path("/etc") / name for name in _ETC_ENTRIES if (Path("/etc") / name).exists())
    return tuple(dict.fromkeys(roots))
