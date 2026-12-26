#!/usr/bin/env python3
"""Build a local CodeAgent marketplace from this plugin repository.

Usage:
    python scripts/build_marketplace.py [output_dir] [marketplace_name] [options]

Defaults:
    output_dir       <repo>/dist/de-agent-market
    marketplace_name de-agent-market
    platform         current platform (linux / windows)
    arch             x86_64

Bundled Python version (used with --bundle-python) is pinned by the
PYTHON_VERSION / PYTHON_BUILD_TAG globals below; the runtime asset name
is constructed directly from platform + arch.

Options:
    --bundle-python   Bundle a standalone Python runtime and the dependencies
                      from requirements.txt into the plugin, so the target
                      machine needs no Python/PyPI access.
    --platform        Target platform for the bundled runtime
                      (linux / windows / macos). Linux can build a Windows
                      package by passing ``--platform windows``.
    --arch            Target architecture (x86_64 / aarch64).
    --python-mirror   python-build-standalone mirror (or UV_PYTHON_INSTALL_MIRROR)
    --index-url       PyPI index override (default: uv configuration)
    --offline         Install dependencies from uv's local cache only
    --no-archive      Do not create the zip/tar package.

The result can be added with:
    codeagent plugin marketplace add <output_dir>
    codeagent plugin install de-agent@<marketplace_name> --scope user
"""

from __future__ import annotations

import argparse
import json
import os
import platform as platform_module
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "dist" / "de-agent-market"
DEFAULT_NAME = "de-agent-market"
INSTALL_SCRIPTS_DIR = ROOT / "scripts" / "install"

# Standalone CPython runtime pinned globally; the python-build-standalone
# asset name is constructed from these plus the target platform/arch:
#   cpython-<PYTHON_VERSION>+<PYTHON_BUILD_TAG>-<target-triple>-install_only.tar.gz
# (asset release tag = PYTHON_BUILD_TAG)
PYTHON_VERSION = "3.11.14"
PYTHON_BUILD_TAG = "20251209"

PLATFORMS = ("linux", "windows", "macos")
ARCHES = ("x86_64", "aarch64")
UV_PYTHON_PLATFORM = {
    ("linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("windows", "x86_64"): "x86_64-pc-windows-msvc",
    ("windows", "aarch64"): "aarch64-pc-windows-msvc",
    ("macos", "x86_64"): "x86_64-apple-darwin",
    ("macos", "aarch64"): "aarch64-apple-darwin",
}

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "dist",
    "outputs",
    "reports",
    ".codegraph",
    ".codecovcli",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "htmlcov",
    "sql_feature_eval",
    "golden",
    "golden_schema",
    "__pycache__",
    "python-runtime",
    "de-agent-outputs",
    "readbook",
}
EXCLUDED_FILES = {
    ".coverage",
    ".env",
    "config.local.json",
    "tasks.json",
}
EXCLUDED_SUFFIXES = (
    ".pyc",
    ".log",
    ".tmp",
    ".bak",
    ".zip",
    ".tar",
    ".tar.gz",
    ".tgz",
)


def _ignore(_directory: str, names: list[str]) -> set[str]:
    ignored = set()
    for name in names:
        if name in EXCLUDED_DIRS or name in EXCLUDED_FILES:
            ignored.add(name)
        elif name.startswith((".env.", "full_roots")):
            ignored.add(name)
        elif name.endswith(EXCLUDED_SUFFIXES):
            ignored.add(name)
    return ignored


def _manifest() -> dict:
    path = ROOT / ".cac-plugin" / "plugin.json"
    if not path.is_file():
        raise SystemExit(f"build_marketplace: missing {path}")
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not data.get("name"):
        raise SystemExit("build_marketplace: plugin.json has no name")
    return data


def _marketplace(name: str, plugin_name: str) -> dict:
    return {
        "name": name,
        "metadata": {
            "description": "Local marketplace for the de-agent CodeAgent plugin",
        },
        "owner": {"name": "de-agent"},
        "plugins": [
            {
                "name": plugin_name,
                "version": "0.1.5",
                "source": f"./plugins/{plugin_name}",
                "description": (
                    "Data engineering agent: metadata recall, NL2SQL, "
                    "SQL checks and DataOps validation"
                ),
            }
        ],
    }


def _size(path: Path) -> str:
    total = sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    for unit in ("B", "KB", "MB", "GB"):
        if total < 1024 or unit == "GB":
            return f"{total:.1f}{unit}" if unit != "B" else f"{total}B"
        total /= 1024
    return f"{total:.1f}GB"


def _run(command: list[str]) -> None:
    display = [
        "<index-url>" if i and command[i - 1] == "--index-url" else arg
        for i, arg in enumerate(command)
    ]
    print("  $ " + " ".join(display))
    result = subprocess.run(command)
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def _current_platform() -> str:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _current_arch() -> str:
    machine = platform_module.machine().lower()
    return "aarch64" if machine in {"aarch64", "arm64"} else "x86_64"


def _python_download_url(platform: str, arch: str, mirror: str) -> str:
    """Build the python-build-standalone download URL for platform + arch."""
    base = mirror.rstrip("/")
    asset = (
        f"cpython-{PYTHON_VERSION}%2B{PYTHON_BUILD_TAG}"
        f"-{UV_PYTHON_PLATFORM[(platform, arch)]}"
        "-install_only.tar.gz"
    )
    return f"{base}/{PYTHON_BUILD_TAG}/{asset}"


def _download(url: str, destination: Path) -> None:
    print("  downloading Python runtime...")
    with urllib.request.urlopen(url, timeout=120) as response, destination.open("wb") as handle:
        shutil.copyfileobj(response, handle, length=1024 * 1024)


def _safe_extract(archive: tarfile.TarFile, destination: Path) -> None:
    try:
        archive.extractall(destination, filter="data")
        return
    except TypeError:  # Python < 3.12 has no extraction filter.
        pass
    root = destination.resolve()
    for member in archive.getmembers():
        target = (destination / member.name).resolve()
        if not target.is_relative_to(root):
            raise SystemExit(f"build_marketplace: unsafe path in archive: {member.name}")
    archive.extractall(destination)


def _site_packages(runtime: Path, platform: str) -> Path:
    if platform == "windows":
        return runtime / "Lib" / "site-packages"
    matches = sorted(runtime.glob("lib/python3.*/site-packages"))
    if not matches:
        raise SystemExit(f"build_marketplace: cannot locate site-packages under {runtime}")
    return matches[0]


def _verify_dependencies(executable: Path, site_packages: Path, platform: str) -> None:
    modules = ("mcp", "sqlglot", "httpx", "pydantic", "yaml", "sqlparse", "loguru", "dotenv")
    if platform == _current_platform():
        _run(
            [
                str(executable),
                "-c",
                "import " + ", ".join(modules),
            ]
        )
        return
    missing = [name for name in modules if not (site_packages / name).exists()]
    if missing:
        raise SystemExit("build_marketplace: bundled dependencies missing: " + ", ".join(missing))
    print("  cross-platform build: dependency directories verified (not executed)")


def _bundle_python(
    plugin_dir: Path,
    platform: str,
    arch: str,
    mirror: str,
    index_url: str | None,
    offline: bool,
) -> None:
    """Install a standalone Python runtime plus requirements into the plugin.

    The runtime is downloaded for the requested platform/arch, so a Linux
    machine can build a Windows package. Dependencies are resolved for the
    target platform with ``uv pip install --python-platform``.
    """
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit(
            "build_marketplace: --bundle-python requires uv on PATH; "
            "install it first (see README 安装步骤 3)"
        )

    runtime_root = plugin_dir / "python-runtime"
    if runtime_root.exists():
        shutil.rmtree(runtime_root)
    runtime_root.mkdir(parents=True)

    print(f"\nBundling Python {PYTHON_VERSION} runtime for {platform}-{arch}...")
    url = _python_download_url(platform, arch, mirror)
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        archive_path = temp / "python-runtime.tar.gz"
        _download(url, archive_path)
        with tarfile.open(archive_path) as archive:
            _safe_extract(archive, temp)
        extracted = temp / "python"
        if not extracted.is_dir():
            raise SystemExit("build_marketplace: unexpected runtime archive layout")
        shutil.move(str(extracted), str(runtime_root / "runtime"))

    runtime = runtime_root / "runtime"
    executable = runtime / ("python.exe" if platform == "windows" else "bin/python3")
    if not executable.is_file():
        raise SystemExit(f"build_marketplace: bundled interpreter missing: {executable}")

    site_packages = _site_packages(runtime, platform)
    site_packages.mkdir(parents=True, exist_ok=True)
    print(f"  interpreter: {executable}")
    print(f"  site-packages: {site_packages}")

    command = [
        uv,
        "pip",
        "install",
        "--target",
        str(site_packages),
        "--python-version",
        PYTHON_VERSION,
        "--python-platform",
        UV_PYTHON_PLATFORM[(platform, arch)],
        "-r",
        str(plugin_dir / "requirements.txt"),
    ]
    if index_url:
        command += ["--index-url", index_url]
    if offline:
        command.append("--offline")
    _run(command)

    _verify_dependencies(executable, site_packages, platform)


INSTALL_SCRIPTS = {
    "windows": ("install-windows.cmd", "install-windows.ps1"),
    "linux": ("install-linux.sh",),
    "macos": ("install-linux.sh",),
}


NODE_COMMAND = {"windows": "codeagent-node", "linux": "node", "macos": "node"}


def _patch_mcp_command(plugin_dir: Path, platform: str) -> None:
    """Rewrite ``command`` in the packaged .mcp.json for the target platform.

    Windows targets use the ``codeagent-node`` shim instead of plain ``node``.
    """
    path = plugin_dir / ".mcp.json"
    if not path.is_file():
        print(f"build_marketplace: no .mcp.json to patch: {path}")
        return
    command = NODE_COMMAND[platform]
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    servers = data.get("mcpServers", {})
    patched = [name for name, cfg in servers.items() if cfg.get("command") != command]
    for cfg in servers.values():
        cfg["command"] = command
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"Patched .mcp.json command -> '{command}' for: {', '.join(patched) or 'none'}")


def _patch_hook_commands(plugin_dir: Path, platform: str) -> None:
    """Rewrite hook commands in the packaged hooks/hooks.json.

    Hook commands are shell strings such as ``node ".../run_with_python.js"``;
    on Windows the leading ``node`` token becomes ``codeagent-node``.
    """
    path = plugin_dir / "hooks" / "hooks.json"
    if not path.is_file():
        print(f"build_marketplace: no hooks.json to patch: {path}")
        return
    command = NODE_COMMAND[platform]
    replacements = {"node": command, "codeagent-node": command}
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    patched = 0
    for entries in data.get("hooks", {}).values():
        for entry in entries:
            for hook in entry.get("hooks", []):
                text = hook.get("command")
                if not isinstance(text, str):
                    continue
                head, separator, tail = text.partition(" ")
                if head in replacements:
                    new_text = command + separator + tail
                    if new_text != text:
                        hook["command"] = new_text
                        patched += 1
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"Patched hooks.json command -> '{command}' for {patched} hook(s)")


def _copy_install_scripts(out: Path, platform: str) -> None:
    if not INSTALL_SCRIPTS_DIR.is_dir():
        print(f"build_marketplace: install scripts not found: {INSTALL_SCRIPTS_DIR}")
        return
    for name in INSTALL_SCRIPTS[platform]:
        source = INSTALL_SCRIPTS_DIR / name
        if not source.is_file():
            print(f"build_marketplace: install script not found: {source}")
            continue
        shutil.copy2(source, out / source.name)


def _make_archive(out: Path, market_name: str, version: str, platform: str, arch: str) -> Path:
    suffix = ".zip" if platform == "windows" else ".tar.gz"
    archive = out.parent / f"{market_name}-{version}-{platform}-{arch}{suffix}"
    if archive.exists():
        archive.unlink()
    print(f"\nCreating package: {archive}")
    if suffix == ".zip":
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
            for path in sorted(out.rglob("*")):
                if path.is_file():
                    handle.write(path, f"{market_name}/{path.relative_to(out).as_posix()}")
    else:
        with tarfile.open(archive, "w:gz") as handle:
            handle.add(out, arcname=market_name)
    print(f"Package: {archive} ({archive.stat().st_size / (1024 * 1024):.1f}MB)")
    return archive


def _validate(out: Path, plugin_dir: Path) -> None:
    codeagent = shutil.which("codeagent")
    if not codeagent:
        print("codeagent not found on PATH; skipped validation.")
        return
    print("\nValidating marketplace and plugin...")
    for target in (out, plugin_dir):
        result = subprocess.run([codeagent, "plugin", "validate", str(target)])
        if result.returncode != 0:
            raise SystemExit(result.returncode)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a local CodeAgent marketplace from this plugin repository."
    )
    parser.add_argument("output_dir", nargs="?", default=str(DEFAULT_OUT))
    parser.add_argument("marketplace_name", nargs="?", default=DEFAULT_NAME)
    parser.add_argument(
        "--bundle-python",
        action="store_true",
        help="bundle a standalone Python runtime and requirements.txt dependencies",
    )
    parser.add_argument(
        "--platform",
        choices=PLATFORMS,
        default=_current_platform(),
        help="target platform for the bundled runtime (default: current platform)",
    )
    parser.add_argument(
        "--arch",
        choices=ARCHES,
        default=_current_arch(),
        help="target architecture for the bundled runtime (default: current arch)",
    )
    parser.add_argument(
        "--python-mirror",
        default=os.environ.get("UV_PYTHON_INSTALL_MIRROR"),
        help="runtime mirror for --bundle-python (or set UV_PYTHON_INSTALL_MIRROR)",
    )
    parser.add_argument(
        "--index-url",
        help="override the package index configured for uv",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="install dependencies from uv's local cache only",
    )
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="do not create the zip/tar package",
    )
    args = parser.parse_args(argv[1:])
    if args.bundle_python and not (args.python_mirror or "").strip():
        parser.error("--bundle-python requires --python-mirror or UV_PYTHON_INSTALL_MIRROR")
    return args


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    out = Path(args.output_dir).expanduser().resolve()
    market_name = args.marketplace_name

    if out.parent == out or out in {Path("/"), ROOT}:
        print(f"build_marketplace: refusing unsafe output directory: {out}", file=sys.stderr)
        return 2
    if out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / "dist"):
        print(
            f"build_marketplace: output must be outside the repo or under dist/: {out}",
            file=sys.stderr,
        )
        return 2

    manifest = _manifest()
    plugin_name = str(manifest["name"])
    plugin_version = str(manifest.get("version", "0.0.0"))

    print(f"Building marketplace '{market_name}' for plugin '{plugin_name}' {plugin_version}")
    print(f"  source: {ROOT}")
    print(f"  output: {out}")
    print(f"  target: {args.platform}-{args.arch}")

    if out.exists():
        shutil.rmtree(out)
    plugin_dir = out / "plugins" / plugin_name
    plugin_dir.mkdir(parents=True)
    (out / ".cac-plugin").mkdir(parents=True, exist_ok=True)

    shutil.copytree(ROOT, plugin_dir, ignore=_ignore, dirs_exist_ok=True)
    _patch_mcp_command(plugin_dir, args.platform)
    _patch_hook_commands(plugin_dir, args.platform)

    if args.bundle_python:
        _bundle_python(
            plugin_dir,
            args.platform,
            args.arch,
            args.python_mirror,
            args.index_url,
            args.offline,
        )

    with (out / ".cac-plugin" / "marketplace.json").open("w", encoding="utf-8") as handle:
        json.dump(_marketplace(market_name, plugin_name), handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    _copy_install_scripts(out, args.platform)
    _validate(out, plugin_dir)

    archive = None
    if not args.no_archive:
        archive = _make_archive(out, market_name, plugin_version, args.platform, args.arch)

    print(f"\nMarketplace built: {out}\nSize: {_size(out)}\n")
    if archive is not None:
        print(f"Package: {archive}\n")
    print(
        "Next steps:\n"
        f'  codeagent plugin marketplace add "{out}"\n'
        f"  codeagent plugin install {plugin_name}@{market_name} --scope user\n"
        "  # or run the bundled install script:\n"
        f"  #   {out / ('install-windows.cmd' if args.platform == 'windows' else 'install-linux.sh')}\n"
        "  # restart CodeAgent, then verify:\n"
        "  codeagent plugin list\n"
        "  codeagent mcp list"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
