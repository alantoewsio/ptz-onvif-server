"""Minimal RTSP 1.0 server for delivering H264 streams to PTZ controllers."""
import asyncio
import logging
import time
import uuid
from typing import Optional
from urllib.parse import urlparse

log = logging.getLogger(__name__)

MAX_CLIENTS_PER_CAMERA = 2


class RTSPServer:
    def __init__(self, get_host, port: int, camera_manager):
        self._get_host = get_host
        self.port = port
        self.cam_mgr = camera_manager

    async def start(self):
        server = await asyncio.start_server(
            self._handle_client, "0.0.0.0", self.port
        )
        log.info("RTSP server listening on rtsp://%s:%d", self._get_host(), self.port)
        return server

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername", ("unknown", 0))
        log.info("RTSP connection from %s:%d", peer[0], peer[1])
        session = RTSPSession(reader, writer, self._get_host(), self.port, self.cam_mgr)
        try:
            await session.handle()
        except Exception as e:
            log.debug("RTSP session error: %s", e)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            log.info("RTSP disconnected: %s:%d", peer[0], peer[1])


class RTSPSession:
    def __init__(self, reader, writer, server_host, server_port, cam_mgr):
        self.reader = reader
        self.writer = writer
        self.server_host = server_host
        self.server_port = server_port
        self.cam_mgr = cam_mgr
        self.session_id = uuid.uuid4().hex[:12]
        self.state = "INIT"   # INIT -> READY -> PLAYING
        self.cam_id: Optional[str] = None
        self.client_ip = writer.get_extra_info("peername", ("127.0.0.1", 0))[0]
        self.client_rtp_port: int = 0
        self.client_rtcp_port: int = 0
        # TCP interleaved transport
        self.use_tcp: bool = False
        self.interleaved_rtp: int = 0
        self.interleaved_rtcp: int = 1
        self._rtp_queue: Optional[asyncio.Queue] = None
        self._pump_task: Optional[asyncio.Task] = None

    async def handle(self):
        try:
            while True:
                req = await self._read_request()
                if req is None:
                    break
                log.debug("RTSP %s %s", req["method"], req["url"])
                resp = await self._dispatch(req)
                self.writer.write(resp.encode("utf-8"))
                await self.writer.drain()
        finally:
            if self._pump_task and not self._pump_task.done():
                self._pump_task.cancel()
            if self.cam_id and self.state == "PLAYING":
                self.cam_mgr.remove_rtsp_client(self.cam_id, self.session_id)

    async def _read_request(self) -> Optional[dict]:
        """Read one RTSP request; skips interleaved binary frames ($-prefixed)."""
        lines = []
        while True:
            try:
                raw = await self.reader.readline()
            except Exception:
                return None
            if not raw:
                return None

            # Interleaved binary frame from client (e.g. RTCP feedback over TCP)
            if raw[0:1] == b'\x24':  # '$'
                if len(raw) >= 4:
                    frame_len = (raw[2] << 8) | raw[3]
                    already = len(raw) - 4
                    remaining = frame_len - already
                    if remaining > 0:
                        try:
                            await self.reader.readexactly(remaining)
                        except Exception:
                            return None
                continue

            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "":
                if lines:
                    break
                continue
            lines.append(line)
            if len(lines) > 128:
                return None

        if not lines:
            return None

        parts = lines[0].split(" ", 2)
        if len(parts) < 2:
            return None

        method = parts[0]
        url = parts[1]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ": " in line:
                k, _, v = line.partition(": ")
                headers[k.strip()] = v.strip()

        content_len = int(headers.get("Content-Length", 0))
        if content_len > 0:
            await self.reader.read(content_len)

        return {"method": method, "url": url, "headers": headers}

    async def _dispatch(self, req: dict) -> str:
        method = req["method"]
        cseq = req["headers"].get("CSeq", "0")
        handlers = {
            "OPTIONS":       self._options,
            "DESCRIBE":      self._describe,
            "SETUP":         self._setup,
            "PLAY":          self._play,
            "PAUSE":         self._pause,
            "TEARDOWN":      self._teardown,
            "GET_PARAMETER": self._get_parameter,
            "SET_PARAMETER": self._set_parameter,
        }
        handler = handlers.get(method, self._not_implemented)
        try:
            return await handler(req, cseq)
        except Exception as e:
            log.error("RTSP handler %s error: %s", method, e)
            return self._response(500, "Internal Server Error", cseq)

    # ── Response builder ──────────────────────────────────────────────────────

    def _response(self, code: int, text: str, cseq, extra: dict = None, body: str = None) -> str:
        lines = [
            f"RTSP/1.0 {code} {text}",
            f"CSeq: {cseq}",
            "Server: PTZ-ONVIF-Server/1.0",
            f"Date: {_rfc1123_now()}",
        ]
        if self.session_id and self.state not in ("INIT",):
            lines.append(f"Session: {self.session_id};timeout=60")
        if extra:
            for k, v in extra.items():
                if k != "Session":
                    lines.append(f"{k}: {v}")
        if body:
            body_bytes = body.encode("utf-8")
            lines.append(f"Content-Length: {len(body_bytes)}")
            lines.append("Content-Type: application/sdp")
        response = "\r\n".join(lines) + "\r\n\r\n"
        if body:
            response += body
        return response

    # ── RTSP method handlers ──────────────────────────────────────────────────

    async def _options(self, req, cseq) -> str:
        return self._response(200, "OK", cseq, {
            "Public": "OPTIONS, DESCRIBE, SETUP, PLAY, PAUSE, TEARDOWN, GET_PARAMETER, SET_PARAMETER"
        })

    async def _describe(self, req, cseq) -> str:
        cam_id = _cam_id_from_url(req["url"])
        cam = self.cam_mgr.get_camera(cam_id)
        if not cam:
            if self.cam_mgr.config.cameras:
                cam = self.cam_mgr.config.cameras[0]
                cam_id = cam.id
            else:
                return self._response(404, "Not Found", cseq)

        if self.cam_mgr.rtsp_client_count(cam_id) >= MAX_CLIENTS_PER_CAMERA:
            return self._response(503, "Service Unavailable", cseq)

        self.cam_id = cam_id
        base_url = f"rtsp://{self.server_host}:{self.server_port}/camera/{cam_id}"
        sdp = _make_sdp(cam, self.server_host, base_url)
        return self._response(200, "OK", cseq, {
            "Content-Base": f"{base_url}/",
        }, sdp)

    async def _setup(self, req, cseq) -> str:
        if not self.cam_id:
            self.cam_id = _cam_id_from_url(req["url"])

        transport_hdr = req["headers"].get("Transport", "")
        log.info("RTSP SETUP Transport: %r", transport_hdr)

        if "TCP" in transport_hdr or "tcp" in transport_hdr:
            # TCP interleaved mode: RTP/RTCP carried in-band over the RTSP connection
            self.use_tcp = True
            for part in transport_hdr.split(";"):
                part = part.strip()
                if part.startswith("interleaved="):
                    channels = part.split("=", 1)[1].split("-")
                    try:
                        self.interleaved_rtp = int(channels[0])
                        self.interleaved_rtcp = int(channels[1]) if len(channels) > 1 else int(channels[0]) + 1
                    except ValueError:
                        pass
            transport_resp = (
                f"RTP/AVP/TCP;unicast;"
                f"interleaved={self.interleaved_rtp}-{self.interleaved_rtcp}"
            )
        else:
            # UDP mode
            self.use_tcp = False
            rtp_port, rtcp_port = _parse_client_ports(transport_hdr)
            if not rtp_port:
                log.info("RTSP SETUP 461: no client_port in Transport: %r", transport_hdr)
                return self._response(461, "Unsupported Transport", cseq)
            self.client_rtp_port = rtp_port
            self.client_rtcp_port = rtcp_port
            transport_resp = (
                f"RTP/AVP;unicast;"
                f"client_port={rtp_port}-{rtcp_port};"
                f"server_port=5200-5201"
            )

        self.state = "READY"
        return self._response(200, "OK", cseq, {"Transport": transport_resp})

    async def _play(self, req, cseq) -> str:
        if not self.cam_id or self.state not in ("READY", "PLAYING"):
            return self._response(455, "Method Not Valid in This State", cseq)

        if self.state != "PLAYING":
            if self.use_tcp:
                self._rtp_queue = asyncio.Queue(maxsize=256)
                ok = self.cam_mgr.add_rtsp_client_tcp(self.cam_id, self.session_id, self._rtp_queue)
            else:
                from camera.manager import RTSPClient
                client = RTSPClient(
                    session_id=self.session_id,
                    ip=self.client_ip,
                    rtp_port=self.client_rtp_port,
                    rtcp_port=self.client_rtcp_port,
                )
                ok = self.cam_mgr.add_rtsp_client(self.cam_id, client)
            if not ok:
                return self._response(503, "Service Unavailable", cseq)

        self.state = "PLAYING"

        if self.use_tcp and self._pump_task is None:
            self._pump_task = asyncio.create_task(self._tcp_rtp_pump())

        transport_info = "tcp" if self.use_tcp else f"udp:{self.client_rtp_port}"
        log.info("RTSP PLAY: session=%s camera=%s -> %s (%s)",
                 self.session_id, self.cam_id, self.client_ip, transport_info)
        return self._response(200, "OK", cseq, {
            "Range": "npt=0.000-",
            "RTP-Info": f"url=rtsp://{self.server_host}:{self.server_port}/camera/{self.cam_id}/trackID=0;seq=1;rtptime=0",
        })

    async def _tcp_rtp_pump(self):
        """Forward RTP packets from the relay queue to the client over the RTSP TCP connection."""
        ch = self.interleaved_rtp
        try:
            while self.state == "PLAYING":
                try:
                    data = await asyncio.wait_for(self._rtp_queue.get(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
                # Interleaved frame: $ + channel(1B) + length(2B big-endian) + data
                header = bytes([0x24, ch, (len(data) >> 8) & 0xFF, len(data) & 0xFF])
                self.writer.write(header + data)
                await self.writer.drain()
        except Exception as e:
            log.debug("TCP RTP pump ended: %s", e)

    async def _pause(self, req, cseq) -> str:
        if self.cam_id and self.state == "PLAYING":
            self.cam_mgr.remove_rtsp_client(self.cam_id, self.session_id)
            if self._pump_task and not self._pump_task.done():
                self._pump_task.cancel()
                self._pump_task = None
            self.state = "READY"
        return self._response(200, "OK", cseq)

    async def _teardown(self, req, cseq) -> str:
        if self.cam_id and self.state == "PLAYING":
            self.cam_mgr.remove_rtsp_client(self.cam_id, self.session_id)
        if self._pump_task and not self._pump_task.done():
            self._pump_task.cancel()
            self._pump_task = None
        self.state = "INIT"
        return self._response(200, "OK", cseq)

    async def _get_parameter(self, req, cseq) -> str:
        return self._response(200, "OK", cseq)

    async def _set_parameter(self, req, cseq) -> str:
        return self._response(200, "OK", cseq)

    async def _not_implemented(self, req, cseq) -> str:
        return self._response(501, "Not Implemented", cseq)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _cam_id_from_url(url: str) -> str:
    """Extract camera ID from any RTSP URL, including .../camera/cam0/trackID=0."""
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    try:
        idx = parts.index("camera")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    except ValueError:
        pass
    for part in reversed(parts):
        if not part.startswith("trackID") and not part.startswith("streamid"):
            return part
    return "cam0"


def _parse_client_ports(transport: str):
    for part in transport.split(";"):
        part = part.strip()
        if part.startswith("client_port="):
            ports = part.split("=", 1)[1].split("-")
            try:
                rtp = int(ports[0])
                rtcp = int(ports[1]) if len(ports) > 1 else rtp + 1
                return rtp, rtcp
            except ValueError:
                pass
    return None, None


def _make_sdp(cam, server_host: str, base_url: str) -> str:
    ts = int(time.time())
    return (
        f"v=0\r\n"
        f"o=- {ts} {ts} IN IP4 {server_host}\r\n"
        f"s={cam.name}\r\n"
        f"c=IN IP4 {server_host}\r\n"
        f"t=0 0\r\n"
        f"a=control:{base_url}\r\n"
        f"m=video 0 RTP/AVP 96\r\n"
        f"a=control:{base_url}/trackID=0\r\n"
        f"a=rtpmap:96 H264/90000\r\n"
        f"a=fmtp:96 packetization-mode=1\r\n"
    )


def _rfc1123_now() -> str:
    import email.utils
    return email.utils.formatdate(usegmt=True)
