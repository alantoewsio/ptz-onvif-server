import json
import os
import socket
from dataclasses import dataclass, field, asdict
from typing import List, Optional

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config.json")


@dataclass
class CameraConfig:
    id: str
    name: str
    device: str
    width: int = 1280
    height: int = 720
    framerate: int = 30
    bitrate: int = 2000
    input_format: str = "mjpeg"
    ndi_enabled: bool = False


@dataclass
class AppConfig:
    cameras: List[CameraConfig] = field(default_factory=list)
    onvif_port: int = 2000  # ONVIF SOAP + WS-Discovery
    rtsp_port: int = 8554   # RTSP (advertised in GetStreamUri; controller uses it automatically)
    web_port: int = 8080    # Web UI
    username: str = "admin"
    password: str = "admin"
    require_auth: bool = False
    host: str = ""

    def get_host(self) -> str:
        if self.host:
            return self.host
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def save(self):
        data = asdict(self)
        with open(CONFIG_FILE, "w") as f:
            json.dump(data, f, indent=2)

    def update_camera(self, cam: CameraConfig):
        for i, c in enumerate(self.cameras):
            if c.id == cam.id:
                self.cameras[i] = cam
                self.save()
                return
        self.cameras.append(cam)
        self.save()

    @classmethod
    def load(cls) -> "AppConfig":
        if not os.path.exists(CONFIG_FILE):
            cfg = cls()
            cfg._discover_cameras()
            cfg.save()
            return cfg
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        cameras = [CameraConfig(**c) for c in data.pop("cameras", [])]
        fields = {f for f in cls.__dataclass_fields__}
        cfg = cls(cameras=cameras, **{k: v for k, v in data.items() if k in fields})
        if not cfg.cameras:
            cfg._discover_cameras()
            cfg.save()
        return cfg

    def _discover_cameras(self):
        import subprocess
        result = subprocess.run(
            ["v4l2-ctl", "--list-devices"], capture_output=True, text=True
        )
        lines = result.stdout.splitlines()
        cam_idx = 0
        current_name = None
        for line in lines:
            if line and not line.startswith("\t"):
                current_name = line.split("(")[0].strip().rstrip(":")
            elif line.startswith("\t/dev/video"):
                dev = line.strip()
                if cam_idx == 0 or not any(c.device == dev for c in self.cameras):
                    cam = CameraConfig(
                        id=f"cam{cam_idx}",
                        name=current_name or f"Camera {cam_idx}",
                        device=dev,
                    )
                    # Only add capture devices (not metadata nodes)
                    if _is_capture_device(dev):
                        self.cameras.append(cam)
                        cam_idx += 1


def _is_capture_device(dev: str) -> bool:
    """Return True only for real video capture nodes (not metadata or codec nodes)."""
    import subprocess
    result = subprocess.run(
        ["v4l2-ctl", "-d", dev, "--info"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return False
    output = result.stdout
    # Only accept UVC (USB camera) drivers
    if "uvcvideo" not in output:
        return False
    # Parse Device Caps section — must include Video Capture, not just Metadata Capture
    in_dev_caps = False
    has_video_capture = False
    has_metadata_only = False
    for line in output.splitlines():
        if "Device Caps" in line and "0x" in line:
            in_dev_caps = True
            continue
        if in_dev_caps:
            stripped = line.strip()
            if not stripped:
                break
            if stripped == "Video Capture":
                has_video_capture = True
            if stripped == "Metadata Capture":
                has_metadata_only = True
    return has_video_capture and not (has_metadata_only and not has_video_capture)
