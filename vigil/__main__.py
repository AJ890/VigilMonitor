"""Command line: `python -m vigil [serve]` and `python -m vigil demo`."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import __version__

log = logging.getLogger("vigil")
TESTDATA = Path(__file__).resolve().parent.parent / "testdata"


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="vigil", description="A low-power, self-hosted RTSP camera monitor.")
    p.add_argument("command", nargs="?", choices=("serve", "demo", "reset-password"), default="serve",
                   help="serve (default); demo: three looping test cameras, kept apart in ./demo-data; "
                        "reset-password: set a new password for a user who is locked out")
    p.add_argument("--user", help="reset-password only: the user name")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to listen on; 0.0.0.0 makes Vigil reachable from other devices (default: %(default)s)")
    p.add_argument("--port", type=int, default=8088, help="default: %(default)s")
    p.add_argument("--data", type=Path, help="folder for the database and recordings (default: ./data)")
    p.add_argument("--models", type=Path, default=Path("models"), help="folder with detection models (default: ./models)")
    p.add_argument("--tls-cert", type=Path, help="certificate chain (PEM) to serve https")
    p.add_argument("--tls-key", type=Path, help="private key (PEM) of the certificate")
    p.add_argument("--trust-proxy", nargs="?", const="127.0.0.1,::1", metavar="ADDRESSES",
                   help="believe X-Forwarded-* headers from a reverse proxy at these addresses (default: this machine)")
    p.add_argument("--rtsp-port", type=int, default=18554,
                   help="demo only: port of the test cameras; keep it the same between runs (default: %(default)s)")
    p.add_argument("--verbose", action="store_true", help="log more details")
    p.add_argument("--version", action="version", version=f"Vigil {__version__}")
    args = p.parse_args(argv)
    if bool(args.tls_cert) != bool(args.tls_key):
        p.error("--tls-cert and --tls-key belong together")
    if not (0 <= args.port <= 65535 and 1 <= args.rtsp_port <= 65535):
        p.error("a port is a number up to 65535")
    args.data = args.data or Path("demo-data" if args.command == "demo" else "data")
    return args


def listen(host: str, port: int) -> socket.socket:
    """Taking the port before anything else starts means a second copy fails at once and touches nothing."""
    family, kind, proto, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)[0]
    sock = socket.socket(family, kind, proto)
    try:
        # On Windows SO_REUSEADDR would let two servers share a port.
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR if exclusive is None else exclusive, 1)
        sock.bind(address)
    except OSError:
        sock.close()
        raise
    return sock


def welcome(args: argparse.Namespace, port: int, setup_token: str) -> str:
    scheme = "https" if args.tls_cert else "http"
    everywhere = args.host in ("0.0.0.0", "::", "")
    contained = everywhere and _in_container()
    lines = [f"Vigil {__version__} is running: {scheme}://{'localhost' if everywhere else _bracket(args.host)}:{port}"]
    if contained:
        # Its own address and port mean nothing outside, and only Docker knows what was opened to whom.
        lines.append("  This is a container: from other devices use the address of the computer it runs on, if its port is open to them.")
    elif everywhere:
        lines += [f"  from other devices: {scheme}://{ip}:{port}" for ip in _lan_addresses()]
    if setup_token:
        # The part after # never leaves the browser, so the token stays out of proxy logs.
        here = "localhost" if everywhere or args.host in ("127.0.0.1", "::1") else _bracket(args.host)
        lines += ["Open this one-time link to create the administrator account:",
                  f"  {scheme}://{here}:{port}/#setup={setup_token}",
                  f"  From another device, setup asks for this token: {setup_token}"]
    if scheme == "http" and args.host not in ("127.0.0.1", "::1", "localhost") and not args.trust_proxy:
        lines.append(("  For other devices, passwords and video cross" if contained else "  Passwords and video cross")
                     + " your network unencrypted. Use --tls-cert and --tls-key to protect them,\n"
                     "  and never forward this port to the internet.")
    return "\n".join([*lines, "Press Ctrl+C to stop."])


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _in_container() -> bool:
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _lan_addresses() -> list[str]:
    import psutil
    found = [a.address for name in psutil.net_if_addrs().values() for a in name if a.family == socket.AF_INET]
    return [ip for ip in found if not ip.startswith(("127.", "169.254."))][:4]


class Demo:
    """Looping clips behind a local RTSP relay, so that Vigil sees them as real cameras."""
    # name, id, recording mode, and how the test clip is changed so that the three look like different places
    CAMERAS = (
        ("Plaza", "plaza", "continuous", None),
        ("Side path", "side-path", "motion", (20, "crop=420:315:0:110,hflip")),
        ("Road at night", "road", "objects", (40, "crop=448:336:320:40,hue=s=0.15,eq=brightness=-0.18:contrast=0.85")),
    )
    FPS = 10

    def __init__(self, data: Path, port: int) -> None:
        from .rtspd import RtspRelay
        self.source = TESTDATA / "vtest.avi"
        if not self.source.is_file():
            raise FileNotFoundError(f"The demo needs the test clip {self.source}")
        self.clips = data / "clips"
        self.relay = RtspRelay("127.0.0.1", port)
        self._processes: dict[str, Any] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._supervise, name="demo", daemon=True)

    def start(self) -> None:
        try:
            self.relay.start()
        except OSError:
            raise RuntimeError(f"port {self.relay.port} for the test cameras cannot be used. Is another "
                               "demo running? For a second one use --port, --data and --rtsp-port.") from None
        self._files = {cam_id: self._clip(cam_id, change) for _, cam_id, _, change in self.CAMERAS}
        self._publish()
        # Otherwise the first connection may find no stream yet and report a wrong address.
        wanted, deadline = 2 * len(self.CAMERAS), time.monotonic() + 20
        while len(self.relay.paths()) < wanted and time.monotonic() < deadline:
            time.sleep(0.1)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(10)
        for process in self._processes.values():
            process.terminate()
        for process in self._processes.values():
            process.wait(5)
        self.relay.stop()

    def _clip(self, cam_id: str, change: tuple[int, str] | None) -> Path:
        """Prepared once and kept, so that later starts are quick."""
        if change is None:
            return self.source
        from .media import ffmpeg
        self.clips.mkdir(parents=True, exist_ok=True)
        path, partial = self.clips / f"{cam_id}.mp4", self.clips / f"{cam_id}.part.mp4"
        if not path.is_file():
            start, filters = change
            done = ffmpeg.run(["-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-ss", start, "-i", self.source,
                               "-vf", f"{filters},scale=768:576,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
                               "-crf", "18", "-an", partial], 120)
            if done.returncode:
                raise RuntimeError("FFmpeg could not prepare the demo clip: " + ffmpeg.explain(done.stderr.decode("utf-8", "replace")))
            partial.replace(path)
        return path

    def _publish(self) -> None:
        from .rtspd import publish_clip
        for cam_id, clip in self._files.items():
            running = self._processes.get(cam_id)
            if running is None or running.poll() is not None:
                self._processes[cam_id] = publish_clip(self.relay, cam_id, clip, (768, 576), self.FPS, "1500k",
                                                       sub=(f"{cam_id}-sub", (640, 480), "500k"))

    def _supervise(self) -> None:
        while not self._stop.wait(5):
            try:
                self._publish()
            except OSError:
                log.exception("A demo camera could not be restarted")

    def add_cameras(self, ctx: Any) -> None:
        """Only on the first run: afterwards the cameras belong to the user."""
        from .models import Camera, DetectConfig, RecordConfig, Zone
        if ctx.db.cameras():
            return
        zones = [Zone(id="zone-lawn", name="Lawn", points=[(0, .43), (.25, .48), (.56, .67), (1, .9), (1, 1), (0, 1)]),
                 Zone(id="zone-path", name="Footpath", loiter_seconds=20,
                      points=[(0, .30), (.6, .32), (1, .42), (1, .88), (.56, .65), (.25, .46), (0, .41)]),
                 Zone(id="line-plaza", name="Plaza crossing", kind="line", points=[(.60, .28), (.50, .66)])]
        for order, (name, cam_id, mode, _) in enumerate(self.CAMERAS):
            ctx.db.save_camera(Camera(id=cam_id, name=name, order=order, audio=False,
                                      main_url=self.relay.url(cam_id), sub_url=self.relay.url(f"{cam_id}-sub"),
                                      detect=DetectConfig(objects=["person", "car", "truck", "bicycle", "dog"]),
                                      record=RecordConfig(mode=mode, retain_days=1, event_retain_days=3),
                                      zones=zones if order == 0 else []))


def _terminate(*_: Any) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    if args.command == "reset-password":
        return reset_password(args)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for noisy in ("uvicorn.error", "httpx", "httpcore", "asyncio", "smbprotocol", "smbclient", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    import uvicorn

    from .api.app import create_app
    from .manager import Context, Manager

    # The server hands these signals back to us after it has closed; the default action would skip our own clean-up.
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _terminate)

    manager = demo = None
    try:
        try:
            sock = listen(args.host, args.port)
        except OSError as e:
            return _fail(f"Cannot listen on {args.host} port {args.port}: {e.strerror or e}. "
                         "Another program may be using it; choose another one with --port.")
        # The database holds passwords and the folders hold footage: other accounts on this machine have no business
        # there. Only while they are created, because copies on a shared NAS folder must stay readable for others.
        umask = os.umask(0o077)
        try:
            ctx = Context(args.data, args.models)
        finally:
            os.umask(umask)
        manager = Manager(ctx)
        app = create_app(ctx, manager, trust_proxy=bool(args.trust_proxy))
        config = uvicorn.Config(
            app, log_config=None, access_log=False, server_header=False, timeout_graceful_shutdown=5,
            ws_per_message_deflate=False,  # video does not shrink, compressing it would only burn CPU
            ws_max_size=64 * 1024, proxy_headers=bool(args.trust_proxy), forwarded_allow_ips=args.trust_proxy,
            ssl_certfile=args.tls_cert, ssl_keyfile=args.tls_key)
        try:
            config.load()
        except (OSError, ssl.SSLError) as e:
            return _fail(f"The TLS certificate or key cannot be used: {e}")
        if args.command == "demo":
            print("Preparing the demo cameras...", flush=True)
            demo = Demo(ctx.data, args.rtsp_port)
            try:
                demo.start()
            except (OSError, RuntimeError) as e:
                return _fail(f"The demo cannot start: {e}")
            demo.add_cameras(ctx)
        manager.start()
        print(welcome(args, sock.getsockname()[1], app.state.api.auth.setup_token), flush=True)
        server = uvicorn.Server(config)
        server.run(sockets=[sock])
        return 0 if server.started else 1
    except KeyboardInterrupt:
        return 0
    finally:
        if manager:
            print("Stopping...", flush=True)
            manager.stop()
        if demo:
            demo.stop()


def reset_password(args: argparse.Namespace) -> int:
    """For whoever can already read the data folder, which is all the authority this needs."""
    import getpass

    from .api.auth import Auth, hash_password
    from .db import DB
    path = args.data / "vigil.db"
    if not path.is_file():
        return _fail(f"There is no database at {path}. Choose the folder with --data.")
    db = DB(path)
    try:
        user = db.one("SELECT id, username FROM users WHERE username=?", (args.user or "",))
        if not user:
            names = ", ".join(r["username"] for r in db.all("SELECT username FROM users ORDER BY username"))
            return _fail(f"Say which user with --user. Users: {names or 'none yet'}")
        password = getpass.getpass(f"New password for {user['username']} (10 characters or more): ")
        if len(password) < 10:
            return _fail("The password needs at least 10 characters. Nothing was changed.")
        if getpass.getpass("Again: ") != password:
            return _fail("The passwords differ. Nothing was changed.")
        Auth(db).set_password(user["id"], hash_password(password))
        print("Password changed. All of this user's sessions were ended.")
        return 0
    finally:
        db.close()


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
