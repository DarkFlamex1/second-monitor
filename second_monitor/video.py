"""Video of the screen, made on an NVIDIA card without leaving it."""
import ctypes as C
import glob
import os
import weakref
from concurrent.futures import ThreadPoolExecutor

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libvideo.so")
QUALITY = b"20"      # lower is better; exact pixels follow when it is still


class VideoError(Exception):
    pass


def load():
    if not os.path.exists(LIB):
        raise VideoError("the video part is not built, run ./build-video")
    try:
        lib = C.CDLL(LIB)
    except OSError as e:
        raise VideoError(f"the video part does not load, run ./build-video "
                         f"again: {e}")
    ptr, num = C.c_void_p, C.c_int
    lib.video_problem.restype = C.c_char_p
    lib.video_open.restype = ptr
    lib.video_open.argtypes = [C.c_char_p, num, num, C.c_uint32, C.c_char_p]
    lib.video_close.argtypes = [ptr]
    lib.video_close.restype = None
    lib.video_buffer.argtypes = [ptr, C.POINTER(C.c_uint32),
                                 C.POINTER(C.c_uint32), C.POINTER(C.c_uint64)]
    lib.video_encode.argtypes = [ptr, num, num, C.POINTER(ptr),
                                 C.POINTER(C.c_double)]
    return lib


def node_of(device):
    """The file of the NVIDIA card with this device number."""
    here = f"/sys/dev/char/{os.major(device)}:{os.minor(device)}/device"
    driver = os.path.basename(os.path.realpath(here + "/driver"))
    nodes = glob.glob(here + "/drm/renderD*")
    if driver != "nvidia" or not nodes:
        raise VideoError("the desktop does not run on an NVIDIA card")
    return "/dev/dri/" + os.path.basename(nodes[0])


class Video:
    """The encoder for one size, and the buffers it reads from."""

    def __init__(self, device, fourcc, w, h):
        self.at = None
        self.lib = load()
        self.spec = fourcc, w, h
        self.count = 0
        self.spare = []        # numbers of buffers that are free to use
        self.fresh = True      # the next frame has to be a whole picture
        # everything happens in here: OpenGL is slow to change threads
        self.thread = ThreadPoolExecutor(1, "video")
        self.at = self.call(self.lib.video_open, node_of(device).encode(),
                            w, h, fourcc, QUALITY)

    def call(self, what, *args):
        def work():
            got = what(*args)
            # none is a failed start; sizes and files are never negative
            return got, None if got is not None and got >= 0 else \
                self.lib.video_problem().decode()
        got, problem = self.thread.submit(work).result()
        if problem is not None:
            raise VideoError(problem)
        return got

    def __del__(self):
        if self.at:
            try:
                self.thread.submit(self.lib.video_close, self.at)
            except RuntimeError:  # Python is ending
                return
        if hasattr(self, "thread"):
            self.thread.shutdown(wait=False)

    def buffer(self):
        """Returns (number, file, stride, offset, modifier) of a new one."""
        stride, offset, mod = C.c_uint32(), C.c_uint32(), C.c_uint64()
        fd = self.call(self.lib.video_buffer, self.at, C.byref(stride),
                       C.byref(offset), C.byref(mod))
        self.count += 1
        return self.count - 1, fd, stride.value, offset.value, mod.value

    def encode(self, number, key):
        """Returns (is it a whole picture, data, ms to copy, ms to encode)."""
        def work():
            size = self.lib.video_encode(self.at, number, whole,
                                         C.byref(data), took)
            if size > 0:  # the next frame uses the same memory
                kept.append(C.string_at(data.value, size))
            return size

        data, took, kept = C.c_void_p(), (C.c_double * 2)(), []
        whole = key or self.fresh
        self.call(work)
        if not kept:
            raise VideoError("the encoder gave nothing")
        self.fresh = False
        return whole, kept[0], took[0], took[1]


class Picture:
    """A captured picture that is still on the card."""

    def __init__(self, video, number):
        self.video, self.number = video, number
        # the compositor may draw there again once nobody uses the picture
        weakref.finalize(self, video.spare.append, number).atexit = False

    def encode(self, key):
        return self.video.encode(self.number, key)
