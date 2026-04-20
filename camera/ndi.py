"""ctypes bindings for libndi — patched Android arm64 NDI SDK v6.

Provides the same surface as ndi-python so ndi_sender.py needs no changes.
"""

import ctypes
import os

_LIB_DIR = os.path.join(os.path.dirname(__file__), "lib")

# Load Android compatibility stubs and system libs with RTLD_GLOBAL so their
# symbols are visible when libndi.so resolves its imports.  The lib/ directory
# contains unversioned symlinks (libdl.so → libdl.so.2, etc.) that satisfy the
# Android-style NEEDED entries in the patched libndi.so.
ctypes.CDLL(os.path.join(_LIB_DIR, "libm.so"),  ctypes.RTLD_GLOBAL)
ctypes.CDLL(os.path.join(_LIB_DIR, "libc.so"),  ctypes.RTLD_GLOBAL)
ctypes.CDLL(os.path.join(_LIB_DIR, "libdl.so"), ctypes.RTLD_GLOBAL)
ctypes.CDLL(os.path.join(_LIB_DIR, "android_stubs.so"), ctypes.RTLD_GLOBAL)

# RTLD_DEEPBIND (8) makes libndi.so search its own dependency scope first,
# so our libc.so pthread wrappers take priority over glibc's misalignment-prone ones.
_RTLD_DEEPBIND = 8
_lib = ctypes.CDLL(os.path.join(_LIB_DIR, "libndi.so"), _RTLD_DEEPBIND)

# ── Constants ─────────────────────────────────────────────────────────────────

def _fourcc(a, b, c, d):
    return (ord(a) | (ord(b) << 8) | (ord(c) << 16) | (ord(d) << 24))

FOURCC_VIDEO_TYPE_UYVY = _fourcc('U', 'Y', 'V', 'Y')
FOURCC_VIDEO_TYPE_BGRA = _fourcc('B', 'G', 'R', 'A')
FOURCC_VIDEO_TYPE_BGRX = _fourcc('B', 'G', 'R', 'X')
FOURCC_VIDEO_TYPE_RGBA = _fourcc('R', 'G', 'B', 'A')

_TIMECODE_SYNTHESIZE = 0x7FFFFFFFFFFFFFFF
_FRAME_FORMAT_PROGRESSIVE = 1

# ── Structs ───────────────────────────────────────────────────────────────────

class SendCreate(ctypes.Structure):
    """Maps to NDIlib_send_create_t."""
    _fields_ = [
        ("p_ndi_name",  ctypes.c_char_p),
        ("p_groups",    ctypes.c_char_p),
        ("clock_video", ctypes.c_bool),
        ("clock_audio", ctypes.c_bool),
    ]

    def __init__(self):
        super().__init__()
        self.p_groups    = None
        self.clock_video = True
        self.clock_audio = True
        self._name_buf   = b""

    @property
    def ndi_name(self) -> str:
        return self._name_buf.decode()

    @ndi_name.setter
    def ndi_name(self, value: str):
        self._name_buf = value.encode() if isinstance(value, str) else value
        self.p_ndi_name = self._name_buf


class VideoFrameV2(ctypes.Structure):
    """Maps to NDIlib_video_frame_v2_t (aarch64 layout, 72 bytes).

    Offsets (verified against struct definition in Processing.NDI.structs.h):
      0  xres                int
      4  yres                int
      8  FourCC              uint32
     12  frame_rate_N        int
     16  frame_rate_D        int
     20  picture_aspect_ratio float
     24  frame_format_type   int   (enum)
     28  <padding 4 bytes>
     32  timecode            int64
     40  p_data              void*
     48  line_stride_in_bytes int
     52  <padding 4 bytes>
     56  p_metadata          char*
     64  timestamp           int64
    """
    _fields_ = [
        ("xres",                    ctypes.c_int),
        ("yres",                    ctypes.c_int),
        ("FourCC",                  ctypes.c_uint32),
        ("frame_rate_N",            ctypes.c_int),
        ("frame_rate_D",            ctypes.c_int),
        ("picture_aspect_ratio",    ctypes.c_float),
        ("frame_format_type",       ctypes.c_int),
        ("timecode",                ctypes.c_int64),   # ctypes pads 4 bytes before this
        ("p_data",                  ctypes.c_void_p),
        ("line_stride_in_bytes",    ctypes.c_int),
        ("p_metadata",              ctypes.c_char_p),  # ctypes pads 4 bytes before this
        ("timestamp",               ctypes.c_int64),
    ]

    def __init__(self):
        super().__init__()
        self.frame_format_type = _FRAME_FORMAT_PROGRESSIVE
        self.timecode          = _TIMECODE_SYNTHESIZE
        self.p_metadata        = None
        self.timestamp         = 0
        self._data_buf         = None

    @property
    def data(self):
        return self._data_buf

    @data.setter
    def data(self, value: bytes):
        # Keep a ctypes array alive for the duration of this frame
        self._data_buf = (ctypes.c_uint8 * len(value)).from_buffer_copy(value)
        self.p_data = ctypes.cast(self._data_buf, ctypes.c_void_p)


# ── Function bindings ─────────────────────────────────────────────────────────

_lib.NDIlib_initialize.restype  = ctypes.c_bool
_lib.NDIlib_initialize.argtypes = []

_lib.NDIlib_destroy.restype  = None
_lib.NDIlib_destroy.argtypes = []

_lib.NDIlib_send_create.restype  = ctypes.c_void_p
_lib.NDIlib_send_create.argtypes = [ctypes.POINTER(SendCreate)]

_lib.NDIlib_send_destroy.restype  = None
_lib.NDIlib_send_destroy.argtypes = [ctypes.c_void_p]

_lib.NDIlib_send_send_video_v2.restype  = None
_lib.NDIlib_send_send_video_v2.argtypes = [ctypes.c_void_p, ctypes.POINTER(VideoFrameV2)]

# ── Public API (mirrors ndi-python surface) ───────────────────────────────────

def initialize() -> bool:
    return bool(_lib.NDIlib_initialize())

def destroy():
    _lib.NDIlib_destroy()

def send_create(settings: SendCreate):
    """Returns an opaque sender handle (int/void*), or 0 on failure."""
    return _lib.NDIlib_send_create(ctypes.byref(settings))

def send_destroy(instance):
    if instance:
        _lib.NDIlib_send_destroy(instance)

def send_send_video_v2(instance, frame: VideoFrameV2):
    _lib.NDIlib_send_send_video_v2(instance, ctypes.byref(frame))
