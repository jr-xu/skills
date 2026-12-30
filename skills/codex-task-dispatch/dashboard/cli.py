#!/usr/local/bin/python3 -B
"""Launch a local read-only monitor."""
import argparse
from pathlib import Path
import signal
import sys
from threading import Thread
import webbrowser

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE / "scripts")]

from dashboard.server import HOSTS, create_server


def _port(value):
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口需在 0..65535 之间")
    return port


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", choices=HOSTS, default=HOSTS[0])
    parser.add_argument("--port", type=_port, default=8765)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--home", type=Path)
    args = parser.parse_args(argv)
    try:
        server = create_server(args.host, args.port, args.root, args.home)
    except OSError as exc:
        parser.error(str(exc))
    with server:
        host = "[::1]" if args.host == "::1" else args.host
        url = f"http://{host}:{server.server_address[1]}"
        # shutdown() must run on a different thread from serve_forever().
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop(signum, frame):
            server.shutdown_event.set()
            server.shutdown()

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        print(f"TaskBoard Monitor listening on {url} (read-only, root={server.service.root})", flush=True)
        if not args.no_open:
            Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        thread.join()


if __name__ == "__main__":
    main()
