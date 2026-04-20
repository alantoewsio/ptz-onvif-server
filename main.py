"""PTZ ONVIF Server — main entry point."""
import asyncio
import contextlib
import logging
import os
import sys

import aiofiles
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

sys.path.insert(0, os.path.dirname(__file__))

from camera.manager import CameraManager
from config import AppConfig, CameraConfig
from onvif.discovery import WSDiscovery
from onvif.soap import ONVIFHandler
from rtsp.server import RTSPServer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)

# ── App setup ─────────────────────────────────────────────────────────────────

config = AppConfig.load()
cam_mgr = CameraManager(config)
onvif_handler = ONVIFHandler(config, cam_mgr, config.rtsp_port)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    host = config.get_host()
    log.info("Host IP: %s", host)

    await cam_mgr.start_all()

    rtsp_server = RTSPServer(config.get_host, config.rtsp_port, cam_mgr)
    rtsp_handle = await rtsp_server.start()

    discovery = WSDiscovery(config.get_host, config.onvif_port)
    await discovery.start()

    log.info("ONVIF device service: http://%s:%d/onvif/device_service", host, config.onvif_port)
    log.info("Web UI: http://%s:%d/", host, config.web_port)

    yield  # app runs here

    await cam_mgr.stop_all()
    rtsp_handle.close()
    await rtsp_handle.wait_closed()
    discovery.stop()


app = FastAPI(title="PTZ ONVIF Server", lifespan=lifespan)
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "web/templates"))

# ── ONVIF SOAP endpoints ───────────────────────────────────────────────────────

ONVIF_CONTENT_TYPE = "application/soap+xml; charset=utf-8"


async def _onvif_endpoint(request: Request) -> Response:
    body = await request.body()
    soap_action = request.headers.get("SOAPAction", "")
    result, status = onvif_handler.handle(body, soap_action)
    return Response(content=result, status_code=status, media_type=ONVIF_CONTENT_TYPE)


@app.post("/onvif/device_service")
async def device_service(request: Request):
    return await _onvif_endpoint(request)


@app.post("/onvif/media_service")
async def media_service(request: Request):
    return await _onvif_endpoint(request)


@app.post("/onvif/ptz_service")
async def ptz_service(request: Request):
    return await _onvif_endpoint(request)


# Some controllers POST to any path; catch-all for ONVIF paths
@app.post("/onvif/{path:path}")
async def onvif_catchall(request: Request, path: str):
    return await _onvif_endpoint(request)


# ── Camera API ─────────────────────────────────────────────────────────────────

@app.get("/api/cameras")
async def api_cameras():
    result = []
    for cam in config.cameras:
        result.append({
            "id": cam.id,
            "name": cam.name,
            "device": cam.device,
            "width": cam.width,
            "height": cam.height,
            "framerate": cam.framerate,
            "bitrate": cam.bitrate,
            "input_format": cam.input_format,
            "streaming": cam_mgr.is_streaming(cam.id),
            "enabled": cam_mgr.is_manually_enabled(cam.id),
            "rtsp_url": f"rtsp://{config.get_host()}:{config.rtsp_port}/camera/{cam.id}",
            "rtsp_clients": cam_mgr.rtsp_client_count(cam.id),
            "ndi_enabled": cam.ndi_enabled,
            "ndi_streaming": cam_mgr.is_ndi_streaming(cam.id),
        })
    return result


@app.put("/api/cameras/{cam_id}")
async def api_update_camera(cam_id: str, request: Request):
    data = await request.json()
    cam = cam_mgr.get_camera(cam_id)
    if not cam:
        return JSONResponse({"error": "Camera not found"}, status_code=404)
    updated = CameraConfig(
        id=cam.id,
        name=data.get("name", cam.name),
        device=cam.device,
        width=int(data.get("width", cam.width)),
        height=int(data.get("height", cam.height)),
        framerate=int(data.get("framerate", cam.framerate)),
        bitrate=int(data.get("bitrate", cam.bitrate)),
        input_format=data.get("input_format", cam.input_format),
        ndi_enabled=bool(data.get("ndi_enabled", cam.ndi_enabled)),
    )
    config.update_camera(updated)
    await cam_mgr.restart_stream(cam_id)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/power")
async def api_camera_power(cam_id: str, request: Request):
    data = await request.json()
    enabled = bool(data.get("enabled", False))
    if not cam_mgr.get_camera(cam_id):
        return JSONResponse({"error": "Camera not found"}, status_code=404)
    cam_mgr.set_manual_enabled(cam_id, enabled)
    return {"ok": True, "enabled": enabled}


@app.post("/api/cameras/{cam_id}/restart")
async def api_restart_stream(cam_id: str):
    await cam_mgr.restart_stream(cam_id)
    return {"ok": True}


@app.get("/api/cameras/{cam_id}/controls")
async def api_get_controls(cam_id: str):
    controls = cam_mgr.get_image_controls(cam_id)
    return controls


@app.post("/api/cameras/{cam_id}/controls")
async def api_set_controls(cam_id: str, request: Request):
    data = await request.json()
    for ctrl, value in data.items():
        cam_mgr.set_image_control(cam_id, ctrl, int(value))
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/ptz/move")
async def api_ptz_move(cam_id: str, request: Request):
    data = await request.json()
    mode = data.get("mode", "continuous")
    pan = float(data.get("pan", 0))
    tilt = float(data.get("tilt", 0))
    zoom = float(data.get("zoom", 0))
    if mode == "continuous":
        cam_mgr.continuous_move(cam_id, pan, tilt, zoom)
    elif mode == "relative":
        cam_mgr.relative_move(cam_id, pan, tilt, zoom)
    elif mode == "absolute":
        cam_mgr.absolute_move(cam_id, pan, tilt, zoom)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/ptz/stop")
async def api_ptz_stop(cam_id: str):
    cam_mgr.stop_move(cam_id)
    return {"ok": True}


@app.get("/api/cameras/{cam_id}/presets")
async def api_get_presets(cam_id: str):
    return cam_mgr.get_presets(cam_id)


@app.post("/api/cameras/{cam_id}/presets")
async def api_set_preset(cam_id: str, request: Request):
    data = await request.json()
    token = cam_mgr.set_preset(
        cam_id,
        name=data.get("name", ""),
        token=data.get("token", ""),
    )
    return {"token": token}


@app.post("/api/cameras/{cam_id}/presets/{preset_token}/goto")
async def api_goto_preset(cam_id: str, preset_token: str):
    cam_mgr.goto_preset(cam_id, preset_token)
    return {"ok": True}


@app.delete("/api/cameras/{cam_id}/presets/{preset_token}")
async def api_remove_preset(cam_id: str, preset_token: str):
    cam_mgr.remove_preset(cam_id, preset_token)
    return {"ok": True}


@app.get("/api/ndi/available")
async def api_ndi_available():
    try:
        import ndi  # noqa: F401
        return {"available": True}
    except ImportError:
        pass
    try:
        import camera.ndi  # noqa: F401
        return {"available": True}
    except Exception:
        return {"available": False}


@app.get("/api/status")
async def api_status():
    return {
        "host": config.get_host(),
        "onvif_port": config.onvif_port,
        "rtsp_port": config.rtsp_port,
        "cameras": len(config.cameras),
        "rtsp_clients": cam_mgr.all_rtsp_clients(),
    }


# ── Camera preview ─────────────────────────────────────────────────────────────

@app.get("/camera/{cam_id}/preview")
async def camera_preview(cam_id: str):
    """MJPEG stream from preview JPEG updated by FFmpeg."""
    preview_path = f"/tmp/ptz_preview_{cam_id}.jpg"

    async def generate():
        while True:
            try:
                async with aiofiles.open(preview_path, "rb") as f:
                    frame = await f.read()
                if frame:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
            except (FileNotFoundError, IOError):
                # Send a grey placeholder until FFmpeg starts
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + _placeholder_jpeg() + b"\r\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(
        generate(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.get("/camera/{cam_id}/snapshot")
async def camera_snapshot(cam_id: str):
    """Single JPEG snapshot."""
    preview_path = f"/tmp/ptz_preview_{cam_id}.jpg"
    try:
        async with aiofiles.open(preview_path, "rb") as f:
            data = await f.read()
        return Response(content=data, media_type="image/jpeg")
    except (FileNotFoundError, IOError):
        return Response(content=_placeholder_jpeg(), media_type="image/jpeg")


def _placeholder_jpeg() -> bytes:
    """Minimal valid 1x1 grey JPEG."""
    return (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t"
        b"\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a"
        b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\x1e"
        b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
        b"\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b"
        b"\xff\xc4\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04"
        b"\x04\x00\x00\x01}\x01\x02\x03\x00\x04\x11\x05\x12!1A\x06\x13Qa"
        b'\x07"q\x142\x81\x91\xa1\x08#B\xb1\xc1\x15R\xd1\xf0$3br'
        b"\x82\t\n\x16\x17\x18\x19\x1a%&'()*456789:CDEFGHIJ"
        b"STUVWXYZ\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xfb\xd3\xff\xd9"
    )


# ── Web UI ─────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {"config": config, "host": config.get_host()},
    )


if __name__ == "__main__":
    import uvicorn

    async def serve():
        onvif_cfg = uvicorn.Config(app, host="0.0.0.0", port=config.onvif_port,
                                   log_level="info", lifespan="on")
        web_cfg = uvicorn.Config(app, host="0.0.0.0", port=config.web_port,
                                 log_level="info", lifespan="off")
        onvif_srv = uvicorn.Server(onvif_cfg)
        web_srv = uvicorn.Server(web_cfg)
        # Only the ONVIF server drives the lifespan (startup/shutdown hooks)
        await asyncio.gather(onvif_srv.serve(), web_srv.serve())

    asyncio.run(serve())
