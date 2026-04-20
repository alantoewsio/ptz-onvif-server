#!/usr/bin/env python3
"""NDI sender: reads raw UYVY422 frames from a named FIFO and sends via NDI.

Usage: ndi_sender.py <fifo_path> <width> <height> <framerate> <ndi_name>

Requires ndi-python (pip install ndi-python) and the NDI SDK (libndi).
"""

import ctypes
import os
import sys
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(__name__)


def _read_frame_into(pipe, view, frame_size: int) -> bool:
    """Read exactly frame_size bytes into view; returns False on EOF."""
    pos = 0
    while pos < frame_size:
        n = pipe.readinto(view[pos:])
        if not n:
            return False
        pos += n
    return True


def main():
    if len(sys.argv) < 6:
        print(
            "Usage: ndi_sender.py <fifo_path> <width> <height> <framerate> <ndi_name>",
            file=sys.stderr,
        )
        sys.exit(1)

    fifo_path = sys.argv[1]
    width = int(sys.argv[2])
    height = int(sys.argv[3])
    framerate = int(sys.argv[4])
    ndi_name = sys.argv[5]
    frame_size = width * height * 2  # UYVY422 = 2 bytes/pixel

    try:
        import ndi as ndilib
    except ImportError:
        # Fall back to the bundled ctypes wrapper (camera/ndi.py)
        try:
            sys.path.insert(0, os.path.dirname(__file__))
            import ndi as ndilib
        except Exception as e:
            log.error("NDI not available: %s", e)
            sys.exit(2)

    if not ndilib.initialize():
        log.error("NDI initialize() failed — ensure the NDI SDK (libndi) is installed")
        sys.exit(3)

    send_settings = ndilib.SendCreate()
    send_settings.ndi_name = ndi_name
    ndi_send = ndilib.send_create(send_settings)
    if not ndi_send:
        log.error("NDI send_create() failed")
        ndilib.destroy()
        sys.exit(4)

    video_frame = ndilib.VideoFrameV2()
    video_frame.xres = width
    video_frame.yres = height
    video_frame.FourCC = ndilib.FOURCC_VIDEO_TYPE_UYVY
    video_frame.frame_rate_N = framerate
    video_frame.frame_rate_D = 1
    video_frame.line_stride_in_bytes = width * 2

    # Pre-allocate one frame buffer shared zero-copy with ctypes.
    # NDIlib_send_send_video_v2 with clock_video=True is synchronous — it
    # consumes the frame data before returning, so the buffer is safe to refill.
    frame_buf = bytearray(frame_size)
    frame_view = memoryview(frame_buf)
    ctypes_frame = (ctypes.c_uint8 * frame_size).from_buffer(frame_buf)
    video_frame._data_buf = ctypes_frame  # keep reference alive
    video_frame.p_data = ctypes.cast(ctypes_frame, ctypes.c_void_p)

    log.info("NDI sender ready: '%s' %dx%d@%d fps", ndi_name, width, height, framerate)

    try:
        # open() blocks until FFmpeg opens the write end of the FIFO
        with open(fifo_path, "rb", buffering=0) as pipe:
            log.info("NDI connected, streaming…")
            while True:
                if not _read_frame_into(pipe, frame_view, frame_size):
                    log.info("FIFO closed, stopping")
                    break
                ndilib.send_send_video_v2(ndi_send, video_frame)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.error("NDI sender error: %s", exc)
    finally:
        ndilib.send_destroy(ndi_send)
        ndilib.destroy()
        log.info("NDI sender stopped")


if __name__ == "__main__":
    main()
