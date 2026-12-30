"""Single backend entrypoint for the console command and python -m dataagent.server."""

import argparse
import errno
import json
import logging
import os
import socket
import sys
import threading
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from uuid import uuid4

# Must run before LangSmith Client import/use: avoid `git describe` blocking
# the event loop (no model calls, /healthz hangs).
os.environ.setdefault("LANGCHAIN_REVISION_ID", "local")

from dataagent import (
    ConfigurationLoadError,
    LaunchOptions,
    PreparedRuntime,
    prepare_runtime,
    safe_error,
)
from dataagent.host import (
    ServerSettings,
    configure_logging,
    configured_backend_home,
    diagnostic_traceback,
    opaque_id,
    server_listen,
)

# Reload watches source only. The project root also holds .venv, which the
# polling reloader would rescan every tick.
SOURCE_ROOT = Path(__file__).resolve().parent


def http_origin(host: str, port: int) -> str:
    """HTTP origin for a bind address. IPv6 literals are bracketed so the URL parses."""
    bare = host.strip()
    if bare.startswith("[") and bare.endswith("]"):
        bare = bare[1:-1].strip()
    shown = f"[{bare}]" if ":" in bare else bare
    return f"http://{shown}:{port}"


def runtime_url(host: str, port: int) -> str:
    """Ready-message URL. The client rewrites wildcard binds; this only keeps the URL legal."""
    return f"{http_origin(host, port)}/api/v1/runs"


def check_port(host: str, port: int):
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for family, kind, protocol, _, address in addresses:
            with socket.socket(family, kind, protocol) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    # asyncio's TCP server binds IPv6 independently of IPv4.
                    probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                probe.bind(address)
                probe.listen(1)
    except OSError as error:
        reason = (
            "is occupied"
            if error.errno == errno.EADDRINUSE
            else f"cannot be bound ({error.strerror})"
        )
        raise RuntimeError(
            f"Port {host}:{port} {reason}; no existing process was changed"
        ) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dataagent", description="DataAgent backend")
    commands = parser.add_subparsers(dest="command", required=True)
    api = commands.add_parser("serve", help="Run the product backend")
    api.add_argument(
        "--config",
        help="Use this file instead of Home config.yaml",
    )
    api.add_argument("--user", default="default", help="Local user ID (default: default)")
    api.add_argument(
        "--session",
        help="Check that the existing session belongs to this user",
    )
    api.add_argument("--env-file", help="Environment file resolved by the backend")
    api.add_argument(
        "--reload",
        action="store_true",
        help="Restart when dataagent source changes",
    )
    # Hidden handshake used when the TUI launches this backend.
    api.add_argument("--stdio-ready", action="store_true", help=argparse.SUPPRESS)
    runtime = commands.add_parser("runtime", help="Host individually registered agents over REST")
    runtime.add_argument("--user", default="default", help="Local user ID (default: default)")
    runtime.add_argument("--env-file", help="Environment file resolved by the backend")
    defaults = ServerSettings()
    runtime.add_argument(
        "--host", default=defaults.host, help="Bind address (default: %(default)s)"
    )
    runtime.add_argument(
        "--port", type=int, default=defaults.port, help="Bind port (default: %(default)s)"
    )
    a2a = commands.add_parser("serve-a2a", help="Expose this agent over the A2A 1.0 protocol")
    a2a.add_argument(
        "--config",
        help="Use this file instead of Home config.yaml",
    )
    a2a.add_argument("--user", default="default", help="Local user ID (default: default)")
    a2a.add_argument("--env-file", help="Environment file resolved by the backend")
    a2a.add_argument("--host", default=None, help="Bind address (default: config server.host)")
    a2a.add_argument(
        "--port",
        "-p",
        type=int,
        default=None,
        help="Bind port (default: config server.port)",
    )
    a2a.add_argument(
        "--auth-token",
        default=None,
        help="Require Authorization: Bearer <token> (default: DATAAGENT_A2A_AUTH_TOKEN)",
    )
    history = commands.add_parser("history-sql", help="Prepare the history SQL corpus")
    history.add_argument("--config", help="Use this file instead of Home config.yaml")
    history.add_argument("--env-file", help="Environment file resolved by the backend")
    history.add_argument("--output-dir", help="Absolute corpus directory override")
    history.add_argument("--compare-dir")
    history.add_argument("--page-size", type=int, default=200)
    history.add_argument(
        "--if-enabled", action="store_true", help="Skip when history_sql is disabled"
    )
    history.add_argument(
        "--no-lock", action="store_true", help="Do not chmod the prepared snapshot read-only"
    )
    history.add_argument(
        "--verified-only",
        action="store_true",
        help="Write only SQL whose sql_process_properties marks is_verified true; "
        "previously written unverified files are pruned",
    )
    return parser


def _prepare(args):
    try:
        options = LaunchOptions(
            config=args.config or None,
            user_id=args.user,
            session_id=getattr(args, "session", None),
            env_file=args.env_file,
            init_home=True,
        )
        return prepare_runtime(options)
    except ConfigurationLoadError as error:
        logging.getLogger("dataagent.startup").error(
            "Runtime preparation failed: %s",
            safe_error(error)["message"],
            extra={"stage": "prepare", "stack": diagnostic_traceback(error)},
        )
        raise SystemExit(1) from None
    except Exception as error:
        logging.getLogger("dataagent.startup").error(
            "Runtime preparation failed: %s",
            safe_error(error)["message"],
            extra={"stage": "prepare", "stack": diagnostic_traceback(error)},
        )
        return None


def _instance_id() -> str:
    return (os.environ.get("DATAAGENT_INSTANCE_ID") or "").strip() or str(uuid4())


def _listen(
    runtime: PreparedRuntime | None, config: str | None = None, env_file: str | None = None
) -> tuple[str, int]:
    """Bind only config.yaml server.host and server.port, also in a degraded start."""
    if runtime is not None:
        return runtime.settings.server.host, runtime.settings.server.port
    return server_listen(LaunchOptions(config=config or None, env_file=env_file or None))


def reload_app():
    """Uvicorn factory for ``dataagent serve --reload``. Rebuilds the app from DATAAGENT_SERVE_ARGV."""
    raw = os.environ.get("DATAAGENT_SERVE_ARGV", "")
    if not raw:
        raise RuntimeError("DATAAGENT_SERVE_ARGV is required to reload the backend")
    from dataagent.server.app import create_app

    args = _parser().parse_args(json.loads(raw))
    runtime = _prepare(args)
    configure_logging(runtime)
    return create_app(runtime, instance_id=_instance_id(), home_locked=True)


def _http_server(app, host: str, port: int):
    import uvicorn

    return uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=5,
        )
    )


def run_runtime(
    host: str,
    port: int,
    *,
    host_home: Path,
    user_id: str,
    env_file: Path | None,
) -> int:
    from dataagent.server.app import create_runtime_app

    check_port(host, port)
    app = create_runtime_app(
        host_home=host_home,
        user_id=user_id,
        env_file=env_file,
        instance_id=_instance_id(),
        home_locked=True,
    )
    server = _http_server(app, host, port)
    server.run()
    return 0 if server.started else 1


def serve(
    runtime: PreparedRuntime | None, host: str, port: int, *, stdio_ready: bool = False
) -> int:
    from dataagent.server.app import create_app

    if stdio_ready and not os.environ.get("DATAAGENT_INSTANCE_ID"):
        raise ValueError("A launch instance identity is required for the startup protocol")
    check_port(host, port)
    configure_logging(runtime)
    app = create_app(runtime, instance_id=_instance_id(), home_locked=True)
    server = _http_server(app, host, port)
    stopped = threading.Event()

    def announce_ready():
        while not stopped.wait(0.05):
            if server.started:
                print(
                    json.dumps(
                        {
                            "type": "ready",
                            "protocol": "dataagent",
                            "instanceId": os.environ.get("DATAAGENT_INSTANCE_ID"),
                            "runtimeUrl": runtime_url(host, port),
                        }
                    ),
                    flush=True,
                )
                return

    def watch_frontend():
        try:
            while sys.stdin.buffer.read(1):
                pass
        finally:
            if not stopped.is_set():
                server.should_exit = True

    if stdio_ready:
        threading.Thread(target=announce_ready, daemon=True).start()
        threading.Thread(target=watch_frontend, daemon=True).start()
    try:
        server.run()
    finally:
        stopped.set()
    return 0 if server.started else 1


def serve_a2a(runtime: PreparedRuntime, args) -> int:
    """Expose this runtime over A2A. Holds the same workspace lock as ``serve``."""
    from dataagent.server.a2a import run_a2a_server
    from dataagent.server.a2a.agent_card import JSONRPC_PATH

    host = args.host or runtime.settings.server.host
    port = args.port or runtime.settings.server.port
    runtime = replace(runtime, a2a_auth_token=args.auth_token or runtime.a2a_auth_token)
    check_port(host, port)
    configure_logging(runtime)
    logging.getLogger("dataagent.a2a").info(
        "A2A JSON-RPC %s%s", http_origin(host, port), JSONRPC_PATH
    )
    run_a2a_server(
        runtime,
        host=host,
        port=port,
        auth_token=args.auth_token or runtime.a2a_auth_token,
        home_locked=True,
    )
    return 0


def _run_reload(argv, host: str, port: int) -> int:
    payload = list(argv) if argv is not None else sys.argv[1:]
    os.environ["DATAAGENT_SERVE_ARGV"] = json.dumps(payload)
    try:
        check_port(host, port)
    except Exception as error:
        logging.getLogger("dataagent.startup").error(
            "Reload startup failed: %s",
            safe_error(error)["message"],
            extra={"stage": "start", "stack": diagnostic_traceback(error)},
        )
        print(f"DataAgent: {safe_error(error, ())['message']}", file=sys.stderr)
        return 1
    import uvicorn

    uvicorn.run(
        "dataagent.cli:reload_app",
        factory=True,
        host=host,
        port=port,
        reload=True,
        reload_dirs=[str(SOURCE_ROOT)],
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=5,
    )
    return 0


def _start_backend(args, argv, home: Path) -> int:
    runtime = None
    rest_address = None
    try:
        from dataagent.server.sessions import home_lock

        # Lock before initialization. The reload supervisor holds it across child restarts.
        with home_lock(home, multi_agent=args.command == "runtime"):
            if args.command == "runtime":
                opaque_id(args.user, "user id")
                listener = ServerSettings(host=args.host, port=args.port)
                rest_address = listener.host, listener.port
                return run_runtime(
                    *rest_address,
                    host_home=home,
                    user_id=args.user,
                    env_file=args.env_file,
                )
            runtime = _prepare(args)
            if args.command == "serve-a2a":
                if runtime is None:
                    return 1
                return serve_a2a(runtime, args)
            if args.stdio_ready and runtime is None:
                return 1
            rest_address = _listen(runtime, args.config, args.env_file)
            if args.reload:
                return _run_reload(argv, *rest_address)
            return serve(runtime, *rest_address, stdio_ready=args.stdio_ready)
    except KeyboardInterrupt:
        return 130
    except SystemExit as error:
        if rest_address is None or not error.code:
            raise
        logging.getLogger("dataagent.startup").error(
            "REST listener failed to start on %s", http_origin(*rest_address)
        )
        return 1
    except Exception as error:
        secrets = runtime.redaction_secrets if runtime is not None else ()
        logging.getLogger("dataagent.startup").error(
            "Backend startup failed: %s",
            safe_error(error, secrets)["message"],
            extra={"stage": "start", "stack": diagnostic_traceback(error, secrets)},
        )
        return 1


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "history-sql":
        configure_logging()
        return import_module("dataagent.plugins.de-agent.scripts.history_sql").run(args)
    try:
        is_runtime = args.command == "runtime"
        if is_runtime and args.env_file is not None:
            args.env_file = Path(args.env_file).expanduser().resolve()
        with configured_backend_home(args.env_file, validate_env_file=is_runtime) as home:
            configure_logging()
            return _start_backend(args, argv, home)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"DataAgent: {safe_error(error)['message']}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
