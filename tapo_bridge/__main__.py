import argparse
import fcntl
import getpass
import logging
import os
import secrets
from pathlib import Path

import uvicorn

from .app import create_app
from .config import private_dir
from .db import DB
from .listener import authority_host, parse_public_origin
from .security import SecretFiles, store_admin


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="tapo-bridge")
    parser.add_argument("--state", type=Path, default=Path(os.environ.get("TAPO_STATE", "./state")))
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default=os.environ.get("TAPO_BIND", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=os.environ.get("TAPO_PORT", "8080"))
    admin = sub.add_parser("admin")
    admin.add_argument("--generate", action="store_true")
    sub.add_parser("migrate")
    args = parser.parse_args()
    state = private_dir(args.state.resolve())
    if args.command == "admin":
        password = (
            secrets.token_urlsafe(24) if args.generate else getpass.getpass("Administrator password: ")
        )
        if not args.generate and password != getpass.getpass("Repeat password: "):
            parser.error("passwords differ")
        try:
            store_admin(SecretFiles(private_dir(state / "secrets")), password)
        except ValueError:
            parser.error("password must be 14–256 characters")
        if args.generate:
            print(password)
    elif args.command == "migrate":
        with (state / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            DB(state / "bridge.sqlite3").close()
    else:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ.pop(key, None)
        origin = os.environ.get("TAPO_PUBLIC_ORIGIN", "")
        wildcard_listener = args.host in {"0.0.0.0", "::"}
        allowed_hosts = {"127.0.0.1", "::1", "localhost"}

        def normalized_host(value):
            host = authority_host(f"[{value}]" if ":" in value and not value.startswith("[") else value)
            if not host:
                parser.error("Listener host and TAPO_ALLOWED_HOSTS must use DNS names or IP addresses")
            return host

        if not wildcard_listener:
            allowed_hosts.add(normalized_host(args.host))
        if origin:
            try:
                origin, host = parse_public_origin(origin)
            except ValueError:
                parser.error("TAPO_PUBLIC_ORIGIN requires a scheme and host, with an optional port")
            allowed_hosts.add(host)
        allowed_hosts.update(
            normalized_host(host.strip())
            for host in os.environ.get("TAPO_ALLOWED_HOSTS", "").split(",")
            if host.strip()
        )
        app = create_app(
            state,
            secure_cookie=origin.startswith("https://") or os.environ.get("TAPO_SECURE_COOKIE") == "1",
            public_origin=origin,
            exit_on_worker_failure=True,
            allowed_hosts=allowed_hosts,
            wildcard_listener=wildcard_listener,
        )
        uvicorn.run(
            app, host=args.host, port=args.port, access_log=False, proxy_headers=False, workers=1
        )


if __name__ == "__main__":
    main()
