"""
RTSP helpers shared by the API process and the worker.

Credentials are never stored inside the URL: the instance keeps a clean
`rtsp://host:port/path` in source_value and the username/password in their
own columns. They are only joined back together, percent-encoded, at the
moment FFmpeg opens the stream (inside the worker process, or for a one-off
connection test). That way the password never appears in the API's JSON,
the logs, syslog, or the UI's source label.

Authentication: FFmpeg's RTSP client handles both Basic and Digest auth
from credentials in the URL — it answers the camera's 401 challenge with
whichever scheme the camera asks for. Percent-encoding the username and
password keeps characters like @ : / # ? % in a password from being
mistaken for URL syntax (FFmpeg decodes them before building the auth
header).
"""

import os
import json
import shutil
import subprocess
from urllib.parse import urlsplit, urlunsplit, quote, unquote

RTSP_SCHEMES = ("rtsp", "rtsps")
RTSP_TRANSPORTS = ("tcp", "udp")

# How long a connection test may take before it is reported as a timeout
RTSP_TEST_TIMEOUT_S = 10


def is_rtsp_url(url: str) -> bool:
    try:
        return urlsplit(str(url).strip()).scheme.lower() in RTSP_SCHEMES
    except ValueError:
        return False


def _netloc_host(parts) -> str:
    """host[:port] of a split URL, with any userinfo dropped (IPv6 kept
    bracketed)."""
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host


def split_credentials(url: str):
    """Split `rtsp://user:pass@host/path` into (clean_url, user, password).

    user/password are None when the URL carries none, so callers can tell
    "no credentials in the URL" apart from "empty password"."""
    url = str(url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, None, None
    if "@" not in parts.netloc:
        return url, None, None
    user = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    clean = urlunsplit(parts._replace(netloc=_netloc_host(parts)))
    return clean, user, password


def build_auth_url(url: str, username: str = "", password: str = "") -> str:
    """Return `url` with percent-encoded credentials inserted. Credentials
    already in `url` are replaced. No username → URL returned without
    credentials (a password alone can't be sent over RTSP auth)."""
    clean, _, _ = split_credentials(url)
    if not username:
        return clean
    parts = urlsplit(clean)
    userinfo = quote(username, safe="")
    if password:
        userinfo += ":" + quote(password, safe="")
    return urlunsplit(parts._replace(netloc=f"{userinfo}@{_netloc_host(parts)}"))


def redact_url(url: str) -> str:
    """URL safe for logs/UI: credentials replaced by `***`."""
    clean, user, password = split_credentials(url)
    if user is None and password is None:
        return clean
    parts = urlsplit(clean)
    return urlunsplit(parts._replace(netloc=f"***@{_netloc_host(parts)}"))


def ffmpeg_capture_options(transport: str) -> str:
    """OPENCV_FFMPEG_CAPTURE_OPTIONS for an RTSP capture: forced transport
    (TCP survives NAT/firewalls and never tears frames from lost UDP
    packets), low-latency demux, and multi-threaded decode."""
    transport = transport if transport in RTSP_TRANSPORTS else "tcp"
    return (f"rtsp_transport;{transport}|fflags;nobuffer|flags;low_delay"
            "|threads;auto")


def _classify_ffmpeg_error(stderr: str) -> str:
    s = stderr.lower()
    if "401" in s or "unauthorized" in s:
        return "Authentication failed (401 Unauthorized) — check the username and password"
    if "403" in s or "forbidden" in s:
        return "Access denied (403 Forbidden) — this account may lack permission for the stream"
    if "404" in s or "not found" in s:
        return "Stream not found (404) — check the path after the host (e.g. /stream1)"
    if "connection refused" in s:
        return "Connection refused — check the host and port (RTSP default is 554)"
    if "timed out" in s or "timeout" in s:
        return "Timed out — the camera is unreachable, or try the other transport (TCP/UDP)"
    if "no route to host" in s or "network is unreachable" in s:
        return "Host unreachable — check the IP address and network"
    if "name or service not known" in s or "failed to resolve" in s:
        return "Hostname could not be resolved"
    line = next((ln for ln in reversed(stderr.strip().splitlines()) if ln.strip()), "")
    return line[:300] or "Could not open the stream"


def test_stream(url: str, username: str = "", password: str = "",
                transport: str = "tcp", timeout: float = RTSP_TEST_TIMEOUT_S) -> dict:
    """Try to open an RTSP stream once. Returns
    {"ok": True, "width", "height", "codec", "fps"} or {"ok": False, "error"}.

    Uses ffprobe when installed — it reports *why* a connection failed
    (401 vs 404 vs refused), which is what makes auth problems diagnosable.
    Falls back to OpenCV, which can only say whether it opened."""
    auth_url = build_auth_url(url, username, password)
    transport = transport if transport in RTSP_TRANSPORTS else "tcp"

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        # No -timeout flag: its meaning for RTSP changed between FFmpeg 4
        # (listen timeout — would turn ffprobe into a server) and 5+ (socket
        # timeout). The subprocess timeout bounds the probe either way.
        cmd = [ffprobe, "-v", "error", "-rtsp_transport", transport,
               "-select_streams", "v:0",
               "-show_entries", "stream=codec_name,width,height,avg_frame_rate",
               "-of", "json", auth_url]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": _classify_ffmpeg_error("timed out")}
        stderr = result.stderr.decode("utf-8", "replace")
        # Never echo the credentialed URL back
        stderr = stderr.replace(auth_url, redact_url(auth_url))
        if result.returncode != 0:
            return {"ok": False, "error": _classify_ffmpeg_error(stderr)}
        try:
            streams = json.loads(result.stdout or b"{}").get("streams") or []
        except ValueError:
            streams = []
        if not streams:
            return {"ok": False, "error": "Connected, but the stream has no video track"}
        s = streams[0]
        fps = None
        try:
            n, d = (s.get("avg_frame_rate") or "0/0").split("/")
            fps = round(int(n) / int(d), 2) if int(d) else None
        except (ValueError, ZeroDivisionError):
            pass
        return {"ok": True, "width": s.get("width"), "height": s.get("height"),
                "codec": s.get("codec_name"), "fps": fps}

    # --- OpenCV fallback (no ffprobe): opens, but can't say why it failed ---
    try:
        import cv2
    except ImportError:
        return {"ok": False, "error": "Neither ffprobe nor OpenCV is available to test the stream"}
    prev = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS")
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = ffmpeg_capture_options(transport)
    try:
        cap = cv2.VideoCapture(auth_url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(timeout * 1000),
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(timeout * 1000),
        ])
        try:
            if not cap.isOpened():
                return {"ok": False, "error": (
                    "Could not open the stream — check the URL, credentials and "
                    "network (install ffmpeg for a more specific error)")}
            ok, frame = cap.read()
            if not ok or frame is None:
                return {"ok": False, "error": "Connected, but no video frames arrived"}
            fps = cap.get(cv2.CAP_PROP_FPS)
            return {"ok": True, "width": int(frame.shape[1]), "height": int(frame.shape[0]),
                    "codec": None, "fps": round(fps, 2) if fps and fps < 1000 else None}
        finally:
            cap.release()
    finally:
        if prev is None:
            os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)
        else:
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = prev
