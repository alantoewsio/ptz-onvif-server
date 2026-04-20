"""Camera manager: V4L2 PTZ control + FFmpeg streaming pipeline."""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

_PRESETS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "presets.json")

from config import CameraConfig

log = logging.getLogger(__name__)

RELAY_BASE_PORT = 5100  # FFmpeg sends RTP here; relay forwards to RTSP clients


@dataclass
class PTZState:
    pan: float = 0.0    # -1.0 to 1.0
    tilt: float = 0.0   # -1.0 to 1.0
    zoom: float = 0.0   # 0.0 to 1.0 (maps to zoom_absolute 100-1000)
    moving_pan: bool = False
    moving_tilt: bool = False
    moving_zoom: bool = False
    pan_speed: int = 0  # current active v4l2 speed (-1, 0, 1)
    tilt_speed: int = 0
    move_start: float = field(default_factory=time.time)

# Position units per second at speed=1 — derived from relative_move: duration = delta * 2.0
_PT_RATE = 0.2194  # calibrated: 2.0 units / 9.12s full-range traversal


@dataclass
class RTSPClient:
    session_id: str
    ip: str
    rtp_port: int
    rtcp_port: int
    added_at: float = field(default_factory=time.time)


class CameraManager:
    def __init__(self, config):
        self.config = config
        self._ffmpeg_procs: Dict[str, Optional[asyncio.subprocess.Process]] = {}
        self._relay_protocols: Dict[str, "RTPRelayProtocol"] = {}
        self._relay_transports: Dict[str, asyncio.BaseTransport] = {}
        self._rtsp_clients: Dict[str, Dict[str, RTSPClient]] = {}
        self._ptz_state: Dict[str, PTZState] = {}
        self._stop_tasks: Dict[str, asyncio.Task] = {}   # zoom tasks
        self._pt_tasks: Dict[str, asyncio.Task] = {}     # pan/tilt goto tasks
        self._intentionally_stopped: set = set()
        self._manual_on: set = set()
        self._auto_stop_tasks: Dict[str, asyncio.Task] = {}
        self._presets: Dict[str, Dict[str, dict]] = {}
        self._preset_counter: Dict[str, int] = {}
        self._ndi_procs: Dict[str, Optional[asyncio.subprocess.Process]] = {}
        self._load_presets()

    def get_camera(self, cam_id: str) -> Optional[CameraConfig]:
        for cam in self.config.cameras:
            if cam.id == cam_id:
                return cam
        return None

    def get_relay_recv_port(self, cam_id: str) -> int:
        idx = next((i for i, c in enumerate(self.config.cameras) if c.id == cam_id), 0)
        return RELAY_BASE_PORT + idx * 2

    def ptz_state(self, cam_id: str) -> PTZState:
        if cam_id not in self._ptz_state:
            self._ptz_state[cam_id] = PTZState()
        return self._ptz_state[cam_id]

    # ── Manual power control ──────────────────────────────────────────────────

    def is_manually_enabled(self, cam_id: str) -> bool:
        return cam_id in self._manual_on

    def set_manual_enabled(self, cam_id: str, enabled: bool):
        if enabled:
            self._manual_on.add(cam_id)
            task = self._auto_stop_tasks.pop(cam_id, None)
            if task:
                task.cancel()
            asyncio.ensure_future(self.start_stream(cam_id))
        else:
            self._manual_on.discard(cam_id)
            if self.rtsp_client_count(cam_id) == 0:
                asyncio.ensure_future(self.stop_stream(cam_id))

    # ── Preset management ─────────────────────────────────────────────────────

    def _load_presets(self):
        try:
            if os.path.exists(_PRESETS_PATH):
                with open(_PRESETS_PATH) as f:
                    data = json.load(f)
                self._presets = data.get("presets", {})
                self._preset_counter = data.get("counters", {})
        except Exception as e:
            log.warning("Failed to load presets: %s", e)

    def _save_presets(self):
        try:
            with open(_PRESETS_PATH, "w") as f:
                json.dump({"presets": self._presets, "counters": self._preset_counter}, f, indent=2)
        except Exception as e:
            log.warning("Failed to save presets: %s", e)

    def set_preset(self, cam_id: str, name: str = "", token: str = "") -> str:
        self._advance_pan_tilt(cam_id)
        state = self.ptz_state(cam_id)
        zoom = self.get_zoom_normalized(cam_id)
        if cam_id not in self._presets:
            self._presets[cam_id] = {}
        if not token or token not in self._presets[cam_id]:
            counter = self._preset_counter.get(cam_id, 0) + 1
            self._preset_counter[cam_id] = counter
            token = str(counter)
        preset_name = name or f"Preset {token}"
        self._presets[cam_id][token] = {
            "name": preset_name, "pan": state.pan, "tilt": state.tilt, "zoom": zoom,
        }
        self._save_presets()
        log.info("Preset saved: cam=%s token=%s name=%s", cam_id, token, preset_name)
        return token

    def get_presets(self, cam_id: str) -> Dict[str, dict]:
        return dict(self._presets.get(cam_id, {}))

    def goto_preset(self, cam_id: str, preset_token: str):
        preset = self._presets.get(cam_id, {}).get(preset_token)
        if not preset:
            log.warning("Preset not found: cam=%s token=%s", cam_id, preset_token)
            return
        log.info("Goto preset: cam=%s token=%s name=%s", cam_id, preset_token, preset.get("name"))
        self.absolute_move(cam_id, preset["pan"], preset["tilt"], preset["zoom"])

    def remove_preset(self, cam_id: str, preset_token: str):
        if cam_id in self._presets:
            self._presets[cam_id].pop(preset_token, None)
            self._save_presets()
            log.info("Preset removed: cam=%s token=%s", cam_id, preset_token)

    # ── PTZ control ──────────────────────────────────────────────────────────

    def _advance_pan_tilt(self, cam_id: str):
        """Integrate elapsed movement into pan/tilt position estimate."""
        state = self.ptz_state(cam_id)
        now = time.time()
        elapsed = now - state.move_start
        # Always update position (speed=0 contributes nothing) and always reset
        # move_start so the next speed change doesn't inherit stale elapsed time.
        state.pan = max(-1.0, min(1.0, state.pan + state.pan_speed * elapsed * _PT_RATE))
        state.tilt = max(-1.0, min(1.0, state.tilt + state.tilt_speed * elapsed * _PT_RATE))
        state.move_start = now

    def _v4l2_set(self, device: str, ctrl: str, value: int):
        try:
            subprocess.run(
                ["v4l2-ctl", "-d", device, f"--set-ctrl={ctrl}={value}"],
                check=True, capture_output=True, timeout=2
            )
        except Exception as e:
            log.warning("v4l2-ctl error %s=%s: %s", ctrl, value, e)

    def _v4l2_get(self, device: str, ctrl: str) -> Optional[int]:
        try:
            result = subprocess.run(
                ["v4l2-ctl", "-d", device, f"--get-ctrl={ctrl}"],
                capture_output=True, text=True, timeout=2
            )
            # Output: "ctrl_name: value"
            val = result.stdout.split(":")[-1].strip()
            return int(val)
        except Exception:
            return None

    def continuous_move(self, cam_id: str, pan: float, tilt: float, zoom: float):
        cam = self.get_camera(cam_id)
        if not cam:
            return
        state = self.ptz_state(cam_id)

        if pan != 0.0 or tilt != 0.0:
            if cam_id in self._pt_tasks:
                self._pt_tasks.pop(cam_id).cancel()
            pan_v = 1 if pan > 0.05 else (-1 if pan < -0.05 else 0)
            tilt_v = 1 if tilt > 0.05 else (-1 if tilt < -0.05 else 0)
            self._advance_pan_tilt(cam_id)
            self._v4l2_set(cam.device, "pan_speed", pan_v)
            self._v4l2_set(cam.device, "tilt_speed", tilt_v)
            state.pan_speed = pan_v
            state.tilt_speed = tilt_v
            state.move_start = time.time()
            state.moving_pan = (pan_v != 0)
            state.moving_tilt = (tilt_v != 0)

        if zoom != 0.0:
            if cam_id in self._stop_tasks:
                self._stop_tasks.pop(cam_id).cancel()
            step = max(1, int(abs(zoom) * 15)) * (1 if zoom > 0 else -1)
            task = asyncio.ensure_future(self._zoom_loop(cam_id, cam.device, step))
            self._stop_tasks[cam_id] = task
            state.moving_zoom = True

    async def _zoom_loop(self, cam_id: str, device: str, step: int):
        """Repeatedly adjusts zoom_absolute by `step` every 150 ms until cancelled."""
        try:
            while True:
                current = self._v4l2_get(device, "zoom_absolute") or 100
                new_zoom = max(100, min(1000, current + step))
                self._v4l2_set(device, "zoom_absolute", new_zoom)
                self.ptz_state(cam_id).zoom = (new_zoom - 100) / 900.0
                if new_zoom in (100, 1000):
                    break
                await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            pass

    async def _goto_pan_tilt_task(self, cam_id: str, target_pan: float, target_tilt: float):
        """Move pan/tilt toward target, stopping each axis when the position estimate arrives."""
        cam = self.get_camera(cam_id)
        if not cam:
            return
        TOLERANCE = 0.01  # stop within ~1% of range per axis
        try:
            while True:
                self._advance_pan_tilt(cam_id)
                state = self.ptz_state(cam_id)
                dp = target_pan - state.pan
                dt = target_tilt - state.tilt
                new_pan_v = 0 if abs(dp) <= TOLERANCE else (1 if dp > 0 else -1)
                new_tilt_v = 0 if abs(dt) <= TOLERANCE else (1 if dt > 0 else -1)
                if new_pan_v != state.pan_speed:
                    self._v4l2_set(cam.device, "pan_speed", new_pan_v)
                    state.pan_speed = new_pan_v
                    state.moving_pan = (new_pan_v != 0)
                if new_tilt_v != state.tilt_speed:
                    self._v4l2_set(cam.device, "tilt_speed", new_tilt_v)
                    state.tilt_speed = new_tilt_v
                    state.moving_tilt = (new_tilt_v != 0)
                if new_pan_v == 0 and new_tilt_v == 0:
                    break
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass
        finally:
            state = self.ptz_state(cam_id)
            if state.pan_speed != 0 or state.tilt_speed != 0:
                self._advance_pan_tilt(cam_id)
                self._v4l2_set(cam.device, "pan_speed", 0)
                self._v4l2_set(cam.device, "tilt_speed", 0)
                state.pan_speed = 0
                state.tilt_speed = 0
                state.moving_pan = False
                state.moving_tilt = False
            self._pt_tasks.pop(cam_id, None)

    def stop_move(self, cam_id: str, pan_tilt: bool = True, zoom: bool = True):
        cam = self.get_camera(cam_id)
        if not cam:
            return
        state = self.ptz_state(cam_id)
        if pan_tilt:
            if cam_id in self._pt_tasks:
                self._pt_tasks.pop(cam_id).cancel()
            self._advance_pan_tilt(cam_id)
            self._v4l2_set(cam.device, "pan_speed", 0)
            self._v4l2_set(cam.device, "tilt_speed", 0)
            state.pan_speed = 0
            state.tilt_speed = 0
            state.moving_pan = False
            state.moving_tilt = False
        if zoom:
            if cam_id in self._stop_tasks:
                self._stop_tasks.pop(cam_id).cancel()
            state.moving_zoom = False

    def relative_move(self, cam_id: str, pan: float, tilt: float, zoom: float):
        """Timed relative move: move at full speed for proportional duration."""
        cam = self.get_camera(cam_id)
        if not cam:
            return
        duration = max(abs(pan), abs(tilt)) * 2.0  # up to 2 seconds
        self.continuous_move(cam_id, pan, tilt, zoom)
        loop = asyncio.get_event_loop()
        loop.call_later(duration, self.stop_move, cam_id, True, False)

    def absolute_move(self, cam_id: str, pan: float, tilt: float, zoom: float):
        cam = self.get_camera(cam_id)
        if not cam:
            return
        state = self.ptz_state(cam_id)
        if zoom is not None:
            zoom_abs = int(100 + zoom * 900)
            self._v4l2_set(cam.device, "zoom_absolute", zoom_abs)
            state.zoom = zoom
        if pan is not None or tilt is not None:
            self._advance_pan_tilt(cam_id)
            if cam_id in self._pt_tasks:
                self._pt_tasks.pop(cam_id).cancel()
            target_pan = pan if pan is not None else state.pan
            target_tilt = tilt if tilt is not None else state.tilt
            task = asyncio.ensure_future(
                self._goto_pan_tilt_task(cam_id, target_pan, target_tilt)
            )
            self._pt_tasks[cam_id] = task

    def get_zoom_normalized(self, cam_id: str) -> float:
        cam = self.get_camera(cam_id)
        if not cam:
            return 0.0
        v = self._v4l2_get(cam.device, "zoom_absolute")
        if v is None:
            return 0.0
        return (v - 100) / 900.0

    def set_image_control(self, cam_id: str, ctrl: str, value: int):
        cam = self.get_camera(cam_id)
        if cam:
            self._v4l2_set(cam.device, ctrl, value)

    def get_image_controls(self, cam_id: str) -> dict:
        cam = self.get_camera(cam_id)
        if not cam:
            return {}
        controls = [
            "brightness", "contrast", "saturation", "sharpness",
            "gain", "zoom_absolute", "focus_absolute",
            "white_balance_temperature", "exposure_time_absolute",
        ]
        result = {}
        for ctrl in controls:
            v = self._v4l2_get(cam.device, ctrl)
            if v is not None:
                result[ctrl] = v
        return result

    # ── RTSP client management ────────────────────────────────────────────────

    def add_rtsp_client(self, cam_id: str, client: RTSPClient) -> bool:
        if cam_id not in self._rtsp_clients:
            self._rtsp_clients[cam_id] = {}
        if len(self._rtsp_clients[cam_id]) >= 2:
            return False
        self._rtsp_clients[cam_id][client.session_id] = client
        if cam_id in self._relay_protocols:
            self._relay_protocols[cam_id].clients[client.session_id] = (
                client.ip, client.rtp_port
            )
        task = self._auto_stop_tasks.pop(cam_id, None)
        if task:
            task.cancel()
        if not self.is_streaming(cam_id):
            asyncio.ensure_future(self.start_stream(cam_id))
        log.info("RTSP client added: %s -> %s:%d", client.session_id, client.ip, client.rtp_port)
        return True

    def add_rtsp_client_tcp(self, cam_id: str, session_id: str, queue: asyncio.Queue) -> bool:
        if cam_id not in self._rtsp_clients:
            self._rtsp_clients[cam_id] = {}
        if len(self._rtsp_clients[cam_id]) >= 2:
            return False
        self._rtsp_clients[cam_id][session_id] = RTSPClient(
            session_id=session_id, ip="tcp", rtp_port=0, rtcp_port=0
        )
        if cam_id in self._relay_protocols:
            self._relay_protocols[cam_id].tcp_clients[session_id] = queue
        task = self._auto_stop_tasks.pop(cam_id, None)
        if task:
            task.cancel()
        if not self.is_streaming(cam_id):
            asyncio.ensure_future(self.start_stream(cam_id))
        log.info("RTSP TCP client added: %s", session_id)
        return True

    def remove_rtsp_client(self, cam_id: str, session_id: str):
        if cam_id in self._rtsp_clients:
            self._rtsp_clients[cam_id].pop(session_id, None)
        if cam_id in self._relay_protocols:
            self._relay_protocols[cam_id].clients.pop(session_id, None)
            self._relay_protocols[cam_id].tcp_clients.pop(session_id, None)
        log.info("RTSP client removed: %s", session_id)
        if self.rtsp_client_count(cam_id) == 0 and cam_id not in self._manual_on:
            if cam_id not in self._auto_stop_tasks:
                task = asyncio.ensure_future(self._auto_stop_after(cam_id, delay=15))
                self._auto_stop_tasks[cam_id] = task

    async def _auto_stop_after(self, cam_id: str, delay: float = 15):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._auto_stop_tasks.pop(cam_id, None)
        if self.rtsp_client_count(cam_id) == 0 and cam_id not in self._manual_on:
            log.info("Auto-stopping stream for %s (no clients after %.0fs)", cam_id, delay)
            await self.stop_stream(cam_id)

    def rtsp_client_count(self, cam_id: str) -> int:
        return len(self._rtsp_clients.get(cam_id, {}))

    def all_rtsp_clients(self) -> dict:
        return {
            cam_id: [
                {"session": sid, "ip": c.ip, "rtp_port": c.rtp_port}
                for sid, c in clients.items()
            ]
            for cam_id, clients in self._rtsp_clients.items()
        }

    # ── NDI output ────────────────────────────────────────────────────────────

    def _ndi_fifo_path(self, cam_id: str) -> str:
        return f"/tmp/ptz_ndi_{cam_id}.yuv"

    def is_ndi_streaming(self, cam_id: str) -> bool:
        proc = self._ndi_procs.get(cam_id)
        return proc is not None and proc.returncode is None

    async def _start_ndi(self, cam_id: str) -> bool:
        """Create FIFO and start ndi_sender.py. Returns True if the sender started OK."""
        cam = self.get_camera(cam_id)
        if not cam:
            return False
        fifo_path = self._ndi_fifo_path(cam_id)
        try:
            if not os.path.exists(fifo_path):
                os.mkfifo(fifo_path)
        except OSError as e:
            log.error("Failed to create NDI FIFO for %s: %s", cam_id, e)
            return False

        script = os.path.join(os.path.dirname(__file__), "ndi_sender.py")
        ndi_w = min(cam.width, 1280)
        ndi_h = ndi_w * cam.height // cam.width
        ndi_h += ndi_h % 2
        proc = await asyncio.create_subprocess_exec(
            sys.executable, script,
            fifo_path, str(ndi_w), str(ndi_h), str(cam.framerate), cam.name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._ndi_procs[cam_id] = proc
        asyncio.create_task(self._monitor_ndi(cam_id, proc))

        # Brief wait to detect early exit (missing library, SDK not found, etc.)
        await asyncio.sleep(0.6)
        if proc.returncode is not None:
            log.warning(
                "NDI sender for %s exited early (rc=%d) — streaming without NDI",
                cam_id, proc.returncode,
            )
            self._ndi_procs[cam_id] = None
            try:
                os.unlink(fifo_path)
            except OSError:
                pass
            return False

        log.info("NDI sender started for %s (pid=%d)", cam_id, proc.pid)
        return True

    async def _stop_ndi(self, cam_id: str):
        proc = self._ndi_procs.pop(cam_id, None)
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
        try:
            os.unlink(self._ndi_fifo_path(cam_id))
        except OSError:
            pass

    async def _monitor_ndi(self, cam_id: str, proc: asyncio.subprocess.Process):
        stderr_lines = []
        try:
            async for line in proc.stderr:
                decoded = line.decode(errors="replace").rstrip()
                if decoded:
                    stderr_lines.append(decoded)
                    if len(stderr_lines) > 10:
                        stderr_lines.pop(0)
        except Exception:
            pass
        await proc.wait()
        if self._ndi_procs.get(cam_id) is proc:
            self._ndi_procs[cam_id] = None
        log.info("NDI sender for %s exited (rc=%d)", cam_id, proc.returncode)
        if stderr_lines:
            log.info("NDI sender output:\n%s", "\n".join(stderr_lines[-5:]))

    # ── FFmpeg streaming pipeline ─────────────────────────────────────────────

    async def start_stream(self, cam_id: str):
        self._intentionally_stopped.discard(cam_id)
        if self._ffmpeg_procs.get(cam_id) is not None:
            return
        cam = self.get_camera(cam_id)
        if not cam:
            return

        recv_port = self.get_relay_recv_port(cam_id)
        preview_path = f"/tmp/ptz_preview_{cam_id}.jpg"

        # Start NDI sender before FFmpeg so the FIFO read end is open when FFmpeg writes
        use_ndi = False
        if cam.ndi_enabled and not self.is_ndi_streaming(cam_id):
            use_ndi = await self._start_ndi(cam_id)

        ndi_pipe = self._ndi_fifo_path(cam_id) if use_ndi else None
        if ndi_pipe:
            # Scale NDI to 720p max — halves bandwidth (~100→~50 Mbps over WiFi)
            # and halves SpeedHQ encoding time, without affecting the RTSP stream.
            ndi_w = min(cam.width, 1280)
            ndi_h = ndi_w * cam.height // cam.width
            ndi_h += ndi_h % 2  # ensure even
            filter_str = (
                f"[0:v]split=3[rtp][web_in][ndi_src];"
                f"[web_in]fps=5,scale=640:-1[web];"
                f"[ndi_src]scale={ndi_w}:{ndi_h}[ndi]"
            )
        else:
            ndi_w = ndi_h = 0
            filter_str = "[0:v]split=2[rtp][web_in];[web_in]fps=5,scale=640:-1[web]"

        cmd = [
            "ffmpeg", "-y",
            "-fflags", "+nobuffer",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-f", "v4l2",
            "-input_format", cam.input_format,
            "-video_size", f"{cam.width}x{cam.height}",
            "-framerate", str(cam.framerate),
            "-i", cam.device,
            "-filter_complex", filter_str,
            "-map", "[rtp]",
            "-c:v", "libx264",
            "-tune", "zerolatency",
            "-preset", "ultrafast",
            "-b:v", f"{cam.bitrate}k",
            "-g", str(cam.framerate),
            "-bsf:v", "dump_extra",
            "-f", "rtp",
            f"rtp://127.0.0.1:{recv_port}",
            "-map", "[web]",
            "-c:v", "mjpeg",
            "-q:v", "5",
            "-f", "image2",
            "-update", "1",
            preview_path,
        ]

        if ndi_pipe:
            cmd += ["-map", "[ndi]", "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                    "-f", "rawvideo", ndi_pipe]

        log.info("Starting FFmpeg for %s: port=%d%s", cam_id, recv_port, " +NDI" if ndi_pipe else "")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._ffmpeg_procs[cam_id] = proc
        asyncio.create_task(self._monitor_ffmpeg(cam_id, proc))

        # Start RTP relay (no-op if already running from a previous start)
        if cam_id not in self._relay_transports:
            await self._start_relay(cam_id, recv_port)

    async def _monitor_ffmpeg(self, cam_id: str, proc: asyncio.subprocess.Process):
        stderr_lines = []
        try:
            async for line in proc.stderr:
                decoded = line.decode(errors="replace").rstrip()
                if decoded:
                    stderr_lines.append(decoded)
                    if len(stderr_lines) > 20:
                        stderr_lines.pop(0)
        except Exception:
            pass
        await proc.wait()
        log.warning("FFmpeg for %s exited (rc=%d)", cam_id, proc.returncode)
        if stderr_lines:
            log.warning("Last FFmpeg output:\n%s", "\n".join(stderr_lines[-10:]))

        # Only act if this proc is still the current one (not already replaced by restart)
        if self._ffmpeg_procs.get(cam_id) is not proc:
            return
        self._ffmpeg_procs[cam_id] = None
        if cam_id not in self._intentionally_stopped:
            await asyncio.sleep(5)
            log.info("Auto-restarting FFmpeg for %s", cam_id)
            await self.start_stream(cam_id)

    async def stop_stream(self, cam_id: str):
        self._intentionally_stopped.add(cam_id)
        proc = self._ffmpeg_procs.get(cam_id)
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
        self._ffmpeg_procs[cam_id] = None
        # Stop NDI sender after FFmpeg so we don't trigger SIGPIPE while FFmpeg is writing
        await self._stop_ndi(cam_id)

    async def restart_stream(self, cam_id: str):
        await self.stop_stream(cam_id)
        await asyncio.sleep(0.5)
        await self.start_stream(cam_id)

    def is_streaming(self, cam_id: str) -> bool:
        proc = self._ffmpeg_procs.get(cam_id)
        return proc is not None and proc.returncode is None

    async def _start_relay(self, cam_id: str, recv_port: int):
        loop = asyncio.get_event_loop()
        protocol = RTPRelayProtocol()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=("0.0.0.0", recv_port),
        )
        self._relay_protocols[cam_id] = protocol
        self._relay_transports[cam_id] = transport
        log.info("RTP relay started for %s on port %d", cam_id, recv_port)

    async def start_all(self):
        for cam in self.config.cameras:
            recv_port = self.get_relay_recv_port(cam.id)
            if cam.id not in self._relay_transports:
                await self._start_relay(cam.id, recv_port)

    async def stop_all(self):
        for task in list(self._auto_stop_tasks.values()):
            task.cancel()
        self._auto_stop_tasks.clear()
        for cam in self.config.cameras:
            await self.stop_stream(cam.id)
        for transport in self._relay_transports.values():
            transport.close()


class RTPRelayProtocol(asyncio.DatagramProtocol):
    """Receives RTP from local FFmpeg, forwards to registered RTSP clients."""

    def __init__(self):
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.clients: Dict[str, Tuple[str, int]] = {}        # UDP: session_id -> (ip, port)
        self.tcp_clients: Dict[str, asyncio.Queue] = {}      # TCP: session_id -> queue

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        if self.transport:
            for ip, port in self.clients.values():
                try:
                    self.transport.sendto(data, (ip, port))
                except Exception:
                    pass
        for queue in self.tcp_clients.values():
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                pass

    def error_received(self, exc):
        log.debug("RTP relay error: %s", exc)

    def connection_lost(self, exc):
        pass
