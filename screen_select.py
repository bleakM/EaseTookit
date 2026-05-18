import ctypes
import io
import os
import sys
import time
import tkinter as tk
from ctypes import wintypes
from dataclasses import dataclass

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageGrab, ImageTk
except Exception:
    print("Pillow (PIL) is required. Install with: pip install pillow")
    raise


PREVIEW_CLASS_NAME = "ScreenSelectPreviewWindow"
PREVIEW_TITLE = "Screen Select Preview"

BUTTON_COUNT = 2
BUTTON_SIZE = 38
BUTTON_GAP = 4
BUTTON_MARGIN = 7
BUTTON_ICON_SIZE = 20
BUTTON_MIN_FACTOR = 1.2
BUTTON_FADE_MS = 70

PREVIEW_RADIUS = 10
PREVIEW_SHADOW_MARGIN = 24
PREVIEW_BORDER_PINNED = 3
PREVIEW_BORDER_UNPINNED = 2
AA_SCALE = 4

THEMES = {
    "light": {
        "selection": "#0078d4",
        "border_pinned": (0, 120, 212, 255),
        "border_unpinned": (150, 160, 170, 230),
        "button_bg": (243, 243, 243, 238),
        "button_hover": (232, 232, 232, 245),
        "button_pressed": (218, 218, 218, 250),
        "button_border": (0, 120, 212, 210),
        "button_icon": (0, 120, 212, 255),
        "shadow": (0, 0, 0, 78),
    },
    "dark": {
        "selection": "#43a3fe",
        "border_pinned": (67, 163, 254, 255),
        "border_unpinned": (110, 118, 130, 225),
        "button_bg": (36, 36, 36, 238),
        "button_hover": (48, 48, 48, 245),
        "button_pressed": (26, 26, 26, 250),
        "button_border": (67, 163, 254, 210),
        "button_icon": (67, 163, 254, 255),
        "shadow": (0, 0, 0, 120),
    },
}

_WINDOW_CALLBACKS: dict[str, object] = {}
_WINDOWS: dict[int, "PreviewUI"] = {}


if hasattr(wintypes, "ULONG_PTR"):
    ULONG_PTR = wintypes.ULONG_PTR
else:
    ULONG_PTR = ctypes.c_void_p

if ctypes.sizeof(ctypes.c_void_p) == 8:
    LONG_PTR = ctypes.c_longlong
else:
    LONG_PTR = ctypes.c_long

LRESULT = getattr(wintypes, "LRESULT", LONG_PTR)
WPARAM = getattr(wintypes, "WPARAM", ULONG_PTR)
LPARAM = getattr(wintypes, "LPARAM", LONG_PTR)

for _handle_name in (
    "HBITMAP",
    "HBRUSH",
    "HCURSOR",
    "HDC",
    "HGDIOBJ",
    "HICON",
    "HINSTANCE",
    "HMENU",
    "HANDLE",
    "LPVOID",
):
    if not hasattr(wintypes, _handle_name):
        setattr(wintypes, _handle_name, ctypes.c_void_p)

if not hasattr(wintypes, "ATOM"):
    wintypes.ATOM = wintypes.WORD
if not hasattr(wintypes, "COLORREF"):
    wintypes.COLORREF = wintypes.DWORD


@dataclass
class Rect:
    x1: int
    y1: int
    x2: int
    y2: int

    def normalized(self) -> "Rect":
        x1 = min(self.x1, self.x2)
        y1 = min(self.y1, self.y2)
        x2 = max(self.x1, self.x2)
        y2 = max(self.y1, self.y2)
        return Rect(x1, y1, x2, y2)

    def width(self) -> int:
        return max(0, self.normalized().x2 - self.normalized().x1)

    def height(self) -> int:
        return max(0, self.normalized().y2 - self.normalized().y1)


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class SIZE(ctypes.Structure):
    _fields_ = [
        ("cx", ctypes.c_long),
        ("cy", ctypes.c_long),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", wintypes.BYTE),
        ("BlendFlags", wintypes.BYTE),
        ("SourceConstantAlpha", wintypes.BYTE),
        ("AlphaFormat", wintypes.BYTE),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class WNDCLASSEXW(ctypes.Structure):
    pass


WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    wintypes.HWND,
    wintypes.UINT,
    WPARAM,
    LPARAM,
)

WNDCLASSEXW._fields_ = [
    ("cbSize", wintypes.UINT),
    ("style", wintypes.UINT),
    ("lpfnWndProc", WNDPROC),
    ("cbClsExtra", ctypes.c_int),
    ("cbWndExtra", ctypes.c_int),
    ("hInstance", wintypes.HINSTANCE),
    ("hIcon", wintypes.HICON),
    ("hCursor", wintypes.HCURSOR),
    ("hbrBackground", wintypes.HBRUSH),
    ("lpszMenuName", wintypes.LPCWSTR),
    ("lpszClassName", wintypes.LPCWSTR),
    ("hIconSm", wintypes.HICON),
]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


def _image_to_dib_bytes(image: Image.Image) -> bytes:
    rgb = image.convert("RGB")
    with io.BytesIO() as output:
        rgb.save(output, "BMP")
        data = output.getvalue()
    return data[14:]


def copy_image_to_clipboard(image: Image.Image) -> bool:
    data = _image_to_dib_bytes(image)
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]

    CF_DIB = 8
    GMEM_MOVEABLE = 0x0002
    GMEM_ZEROINIT = 0x0040
    if not user32.OpenClipboard(None):
        return False
    h_global = None
    try:
        user32.EmptyClipboard()
        h_global = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(data))
        if not h_global:
            return False
        ptr = kernel32.GlobalLock(h_global)
        if not ptr:
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h_global)
        if not user32.SetClipboardData(CF_DIB, h_global):
            return False
        h_global = None
        return True
    finally:
        if h_global:
            kernel32.GlobalFree(h_global)
        user32.CloseClipboard()


def self_check() -> bool:
    ok = True
    try:
        image = Image.new("RGB", (2, 2), (255, 0, 0))
        _ = _image_to_dib_bytes(image)
    except Exception as exc:
        print(f"[self-check] image encode failed: {exc}")
        ok = False
    if sys.platform == "win32":
        try:
            _ = ctypes.windll.user32
        except Exception as exc:
            print(f"[self-check] user32 unavailable: {exc}")
            ok = False
    print("[self-check] ok" if ok else "[self-check] failed")
    return ok


def setup_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except (AttributeError, OSError):
        pass
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def current_theme_name() -> str:
    if sys.platform != "win32":
        return "light"
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            apps_use_light_theme, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "dark" if int(apps_use_light_theme) == 0 else "light"
    except (OSError, ValueError):
        return "light"


def theme() -> dict[str, tuple[int, int, int, int] | str]:
    return THEMES[current_theme_name()]


def _resample_filter():
    if hasattr(Image, "Resampling"):
        return Image.Resampling.LANCZOS
    return Image.LANCZOS


def _rounded_mask(size: tuple[int, int], radius: int, scale: int = AA_SCALE) -> Image.Image:
    width, height = size
    mask = Image.new("L", (width * scale, height * scale), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    return mask.resize(size, _resample_filter())


def _rounded_border(
    size: tuple[int, int],
    radius: int,
    color: tuple[int, int, int, int],
    width: int,
    scale: int = AA_SCALE,
) -> Image.Image:
    w, h = size
    image = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    inset = max(1, width * scale) / 2
    draw.rounded_rectangle(
        (inset, inset, w * scale - 1 - inset, h * scale - 1 - inset),
        radius=radius * scale,
        outline=color,
        width=max(1, width * scale),
    )
    return image.resize(size, _resample_filter())


def _outer_rounded_border(
    size: tuple[int, int],
    radius: int,
    color: tuple[int, int, int, int],
    width: int,
    scale: int = AA_SCALE,
) -> Image.Image:
    content_w, content_h = size
    pad = width
    out_w = content_w + pad * 2
    out_h = content_h + pad * 2
    image = Image.new("RGBA", (out_w * scale, out_h * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    inset = width * scale / 2
    draw.rounded_rectangle(
        (
            pad * scale - inset,
            pad * scale - inset,
            (pad + content_w) * scale - 1 + inset,
            (pad + content_h) * scale - 1 + inset,
        ),
        radius=(radius + width) * scale,
        outline=color,
        width=max(1, width * scale),
    )
    return image.resize((out_w, out_h), _resample_filter())


def _apply_opacity(image: Image.Image, opacity: float) -> Image.Image:
    opacity = max(0.0, min(1.0, opacity))
    if opacity >= 0.999:
        return image
    out = image.copy()
    alpha = out.getchannel("A").point(lambda value: round(value * opacity))
    out.putalpha(alpha)
    return out


def _rounded_shadow_layer(
    canvas_size: tuple[int, int],
    rect: tuple[int, int, int, int],
    radius: int,
    color: tuple[int, int, int, int],
    *,
    blur: int,
    offset: tuple[int, int],
    opacity: float,
    scale: int = AA_SCALE,
) -> Image.Image:
    width, height = canvas_size
    high_size = (width * scale, height * scale)
    mask = Image.new("L", high_size, 0)
    draw = ImageDraw.Draw(mask)
    dx, dy = offset
    draw.rounded_rectangle(
        (
            (rect[0] + dx) * scale,
            (rect[1] + dy) * scale,
            (rect[2] + dx) * scale,
            (rect[3] + dy) * scale,
        ),
        radius=radius * scale,
        fill=255,
    )
    mask = mask.filter(ImageFilter.GaussianBlur(radius=blur * scale))
    mask = mask.resize(canvas_size, _resample_filter())
    max_alpha = int(color[3] * max(0.0, min(1.0, opacity)))
    mask = mask.point(lambda value: min(max_alpha, round(value * max_alpha / 255)))
    layer = Image.new("RGBA", canvas_size, color)
    layer.putalpha(mask)
    return layer


def _signed_word(value: int) -> int:
    value &= 0xFFFF
    if value & 0x8000:
        return value - 0x10000
    return value


def _lparam_screen_xy(l_param: int) -> tuple[int, int]:
    value = int(l_param) & 0xFFFFFFFF
    return _signed_word(value), _signed_word(value >> 16)


def _lparam_client_xy(l_param: int) -> tuple[int, int]:
    return _lparam_screen_xy(l_param)


def _rgba_to_bgra(image: Image.Image) -> bytes:
    return image.convert("RGBA").tobytes("raw", "BGRA")


def get_virtual_screen_rect() -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        return (0, 0, 0, 0)
    user32 = ctypes.windll.user32
    left = user32.GetSystemMetrics(76)
    top = user32.GetSystemMetrics(77)
    width = user32.GetSystemMetrics(78)
    height = user32.GetSystemMetrics(79)
    if width <= 0 or height <= 0:
        width = user32.GetSystemMetrics(0)
        height = user32.GetSystemMetrics(1)
        return (0, 0, width, height)
    return (left, top, width, height)


def _tk_geometry(width: int, height: int, x: int, y: int) -> str:
    return f"{width}x{height}{x:+d}{y:+d}"


def hide_existing_preview_windows() -> list[int]:
    if sys.platform != "win32":
        return []

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumWindows.argtypes = [ctypes.c_void_p, LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    hidden: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        class_buffer = ctypes.create_unicode_buffer(256)
        title_buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        if class_buffer.value == PREVIEW_CLASS_NAME or title_buffer.value == PREVIEW_TITLE:
            user32.ShowWindow(hwnd, 0)
            hidden.append(int(hwnd))
        return True

    enum_proc = WNDENUMPROC(callback)
    user32.EnumWindows(enum_proc, 0)
    if hidden:
        time.sleep(0.06)
    return hidden


def restore_preview_windows(windows: list[int]) -> None:
    if sys.platform != "win32" or not windows:
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    for hwnd in windows:
        if user32.IsWindow(wintypes.HWND(hwnd)):
            user32.ShowWindow(wintypes.HWND(hwnd), 4)


class SelectionUI:
    def __init__(
        self,
        root: tk.Tk,
        screenshot: Image.Image,
        screen_origin: tuple[int, int],
        theme_data: dict[str, tuple[int, int, int, int] | str],
    ):
        self.root = root
        self.screenshot = screenshot
        self.screen_origin = screen_origin
        self.theme = theme_data
        self.start = None
        self.start_point = None
        self.selection_origin = None
        self.rect = None
        self.selection = None

        self.root.attributes("-topmost", True)
        self.root.config(cursor="cross")
        self.root.overrideredirect(True)
        self.root.geometry(
            _tk_geometry(
                self.screenshot.width,
                self.screenshot.height,
                self.screen_origin[0],
                self.screen_origin[1],
            )
        )
        try:
            self.root.tk.call("tk", "scaling", 1.0)
        except Exception:
            pass

        self.canvas = tk.Canvas(self.root, highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.bg_image = ImageTk.PhotoImage(self.screenshot)
        self.canvas.create_image(0, 0, anchor=tk.NW, image=self.bg_image)

        self.rect_id = None
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Escape>", lambda _: self.root.destroy())
        self.canvas.focus_set()

    def _draw_rect(self, rect: Rect) -> None:
        r = rect.normalized()
        if self.rect_id is None:
            self.rect_id = self.canvas.create_rectangle(
                r.x1,
                r.y1,
                r.x2,
                r.y2,
                outline=str(self.theme["selection"]),
                width=2,
            )
        else:
            self.canvas.coords(self.rect_id, r.x1, r.y1, r.x2, r.y2)

    def on_press(self, event) -> None:
        self.start = (event.x, event.y)
        self.start_point = (
            self.screen_origin[0] + event.x,
            self.screen_origin[1] + event.y,
        )
        self.rect = Rect(event.x, event.y, event.x, event.y)
        self._draw_rect(self.rect)

    def on_drag(self, event) -> None:
        if not self.start:
            return
        self.rect = Rect(self.start[0], self.start[1], event.x, event.y)
        self._draw_rect(self.rect)

    def on_release(self, event) -> None:
        if not self.start:
            return
        self.rect = Rect(self.start[0], self.start[1], event.x, event.y)
        r = self.rect.normalized()
        if r.width() < 2 or r.height() < 2:
            self.root.destroy()
            return

        min_w = int(
            (BUTTON_COUNT * BUTTON_SIZE + BUTTON_GAP * (BUTTON_COUNT - 1) + BUTTON_MARGIN * 2)
            * BUTTON_MIN_FACTOR
        )
        min_h = int((BUTTON_SIZE + BUTTON_MARGIN * 2) * BUTTON_MIN_FACTOR)
        if r.width() < min_w:
            r = Rect(r.x1, r.y1, min(r.x1 + min_w, self.screenshot.width), r.y2)
        if r.height() < min_h:
            r = Rect(r.x1, r.y1, r.x2, min(r.y1 + min_h, self.screenshot.height))
        r = r.normalized()

        self.selection = self.screenshot.crop((r.x1, r.y1, r.x2, r.y2))
        self.selection_origin = (
            self.screen_origin[0] + r.x1,
            self.screen_origin[1] + r.y1,
        )
        self.root.destroy()


class PreviewUI:
    def __init__(self, image: Image.Image, origin: tuple[int, int] | None = None):
        if sys.platform != "win32":
            raise RuntimeError("PreviewUI currently supports Windows only.")

        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_api()

        self.base_image = image.convert("RGBA")
        self.origin = origin or (100, 100)
        self.theme_name = current_theme_name()
        self.theme = THEMES[self.theme_name]
        self.pinned = True

        self.shadow_margin = PREVIEW_SHADOW_MARGIN
        self.radius = PREVIEW_RADIUS
        self.content_w = self.base_image.width
        self.content_h = self.base_image.height
        self.width = self.content_w + self.shadow_margin * 2
        self.height = self.content_h + self.shadow_margin * 2
        self.x = self.origin[0] - self.shadow_margin
        self.y = self.origin[1] - self.shadow_margin
        self.content_mask = _rounded_mask((self.content_w, self.content_h), self.radius)

        self.hwnd = None
        self.hover_index = None
        self.pressed_index = None
        self.button_alpha = 0.0
        self.fade_target = 0.0
        self.fade_start_alpha = 0.0
        self.fade_start_time = 0.0
        self.tracking_mouse = False
        self.dragging = False
        self.drag_offset = POINT(0, 0)
        self.drag_start = POINT(0, 0)
        self.allow_destroy = False
        self.base_cache: dict[bool, Image.Image] = {}
        self.button_rects: list[tuple[int, int, int, int]] = []

    def _configure_api(self) -> None:
        self.user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        self.user32.RegisterClassExW.restype = wintypes.ATOM
        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        self.user32.CreateWindowExW.restype = wintypes.HWND
        self.user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        self.user32.DefWindowProcW.restype = LRESULT
        self.user32.DestroyWindow.argtypes = [wintypes.HWND]
        self.user32.DestroyWindow.restype = wintypes.BOOL
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.ShowWindow.restype = wintypes.BOOL
        self.user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        self.user32.SetWindowPos.restype = wintypes.BOOL
        self.user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self.user32.GetMessageW.restype = wintypes.BOOL
        self.user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.TranslateMessage.restype = wintypes.BOOL
        self.user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.DispatchMessageW.restype = LPARAM
        self.user32.PostQuitMessage.argtypes = [ctypes.c_int]
        self.user32.SetTimer.argtypes = [wintypes.HWND, ULONG_PTR, wintypes.UINT, ctypes.c_void_p]
        self.user32.SetTimer.restype = ULONG_PTR
        self.user32.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
        self.user32.KillTimer.restype = wintypes.BOOL
        self.user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
        self.user32.TrackMouseEvent.restype = wintypes.BOOL
        self.user32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(POINT),
            ctypes.POINTER(SIZE),
            wintypes.HDC,
            ctypes.POINTER(POINT),
            wintypes.COLORREF,
            ctypes.POINTER(BLENDFUNCTION),
            wintypes.DWORD,
        ]
        self.user32.UpdateLayeredWindow.restype = wintypes.BOOL
        self.user32.GetDC.argtypes = [wintypes.HWND]
        self.user32.GetDC.restype = wintypes.HDC
        self.user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.user32.ReleaseDC.restype = ctypes.c_int
        self.user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        self.user32.LoadCursorW.restype = wintypes.HCURSOR
        self.user32.SetCapture.argtypes = [wintypes.HWND]
        self.user32.SetCapture.restype = wintypes.HWND
        self.user32.ReleaseCapture.argtypes = []
        self.user32.ReleaseCapture.restype = wintypes.BOOL
        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        self.user32.GetCursorPos.restype = wintypes.BOOL

        self.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self.gdi32.DeleteDC.restype = wintypes.BOOL
        self.gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self.gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        self.gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL

        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

    def run(self) -> None:
        self._create_window()
        if not self.hwnd:
            return
        self._update_layered_window()
        self.user32.ShowWindow(self.hwnd, 4)
        self._set_topmost(self.pinned)
        self.user32.SetTimer(self.hwnd, 1, 16, None)
        msg = wintypes.MSG()
        while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

    def _create_window(self) -> None:
        h_instance = self.kernel32.GetModuleHandleW(None)

        def wnd_proc(hwnd, msg, w_param, l_param):
            window = _WINDOWS.get(int(hwnd))
            if window is None:
                return self.user32.DefWindowProcW(hwnd, msg, w_param, l_param)
            return window._handle_message(hwnd, msg, w_param, l_param)

        wnd_proc_callback = WNDPROC(wnd_proc)
        _WINDOW_CALLBACKS["preview"] = wnd_proc_callback

        cursor = self.user32.LoadCursorW(None, ctypes.c_wchar_p(32512))
        wnd_class = WNDCLASSEXW()
        wnd_class.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wnd_class.style = 0
        wnd_class.lpfnWndProc = wnd_proc_callback
        wnd_class.cbClsExtra = 0
        wnd_class.cbWndExtra = 0
        wnd_class.hInstance = h_instance
        wnd_class.hIcon = None
        wnd_class.hCursor = cursor
        wnd_class.hbrBackground = None
        wnd_class.lpszMenuName = None
        wnd_class.lpszClassName = PREVIEW_CLASS_NAME
        wnd_class.hIconSm = None

        atom = self.user32.RegisterClassExW(ctypes.byref(wnd_class))
        if not atom and ctypes.get_last_error() != 1410:
            print(f"Failed to register preview window. GetLastError={ctypes.get_last_error()}")
            return

        ex_style = 0x00080000 | 0x00000008 | 0x00000080
        style = 0x80000000
        hwnd = self.user32.CreateWindowExW(
            ex_style,
            PREVIEW_CLASS_NAME,
            PREVIEW_TITLE,
            style,
            self.x,
            self.y,
            self.width,
            self.height,
            None,
            None,
            h_instance,
            None,
        )
        if not hwnd:
            print(f"Failed to create preview window. GetLastError={ctypes.get_last_error()}")
            return
        self.hwnd = hwnd
        _WINDOWS[int(hwnd)] = self

    def _handle_message(self, hwnd, msg, w_param, l_param):
        WM_NCHITTEST = 0x0084
        WM_MOUSEACTIVATE = 0x0021
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_LBUTTONUP = 0x0202
        WM_MOUSELEAVE = 0x02A3
        WM_TIMER = 0x0113
        WM_CLOSE = 0x0010
        WM_DESTROY = 0x0002
        WM_CAPTURECHANGED = 0x0215
        WM_KEYDOWN = 0x0100
        VK_ESCAPE = 0x1B
        HTCLIENT = 1
        HTTRANSPARENT = -1
        MA_NOACTIVATE = 3

        if msg == WM_NCHITTEST:
            screen_x, screen_y = _lparam_screen_xy(l_param)
            return HTCLIENT if self._is_interactive_point(screen_x, screen_y) else HTTRANSPARENT
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_MOUSEMOVE:
            self._on_mouse_move()
            return 0
        if msg == WM_MOUSELEAVE:
            self.tracking_mouse = False
            if not self.dragging:
                self.hover_index = None
                self._start_button_fade(0.0)
            return 0
        if msg == WM_LBUTTONDOWN:
            self._on_left_down_from_client(l_param)
            return 0
        if msg == WM_LBUTTONUP:
            self._on_left_up_from_client(l_param)
            return 0
        if msg == WM_CAPTURECHANGED:
            self.dragging = False
            self.pressed_index = None
            return 0
        if msg == WM_TIMER:
            self._on_timer()
            return 0
        if msg == WM_KEYDOWN and int(w_param) == VK_ESCAPE:
            self._close()
            return 0
        if msg == WM_CLOSE:
            self._close()
            return 0
        if msg == WM_DESTROY:
            self.user32.KillTimer(hwnd, 1)
            _WINDOWS.pop(int(hwnd), None)
            self.user32.PostQuitMessage(0)
            return 0
        return self.user32.DefWindowProcW(hwnd, msg, w_param, l_param)

    def _cursor_pos(self) -> POINT:
        point = POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            return POINT(0, 0)
        return point

    def _set_topmost(self, topmost: bool) -> None:
        if not self.hwnd:
            return
        hwnd_pos = wintypes.HWND(-1 if topmost else -2)
        self.user32.SetWindowPos(
            self.hwnd,
            hwnd_pos,
            self.x,
            self.y,
            self.width,
            self.height,
            0x0010 | 0x0040,
        )

    def _move_to(self, x: int, y: int) -> None:
        self.x = x
        self.y = y
        self._set_topmost(self.pinned)
        self._update_layered_window()

    def _button_bar_rect(self) -> tuple[int, int, int, int]:
        bar_w = BUTTON_COUNT * BUTTON_SIZE + (BUTTON_COUNT - 1) * BUTTON_GAP
        x2 = self.shadow_margin + self.content_w - BUTTON_MARGIN
        y1 = self.shadow_margin + BUTTON_MARGIN
        return (x2 - bar_w, y1, x2, y1 + BUTTON_SIZE)

    def _button_index_at_window_point(
        self,
        x: int,
        y: int,
        *,
        require_visible: bool = False,
    ) -> int | None:
        if require_visible and self.button_alpha <= 0.05:
            return None
        left, top, right, bottom = self._button_bar_rect()
        if not (left <= x <= right and top <= y <= bottom):
            return None
        offset = x - left
        unit = BUTTON_SIZE + BUTTON_GAP
        index = offset // unit
        if index < 0 or index >= BUTTON_COUNT:
            return None
        if offset % unit > BUTTON_SIZE:
            return None
        return int(index)

    def _button_index_at_screen_point(
        self,
        screen_x: int,
        screen_y: int,
        *,
        require_visible: bool = False,
    ) -> int | None:
        return self._button_index_at_window_point(
            screen_x - self.x,
            screen_y - self.y,
            require_visible=require_visible,
        )

    def _is_inside_content(self, screen_x: int, screen_y: int) -> bool:
        local_x = screen_x - self.x - self.shadow_margin
        local_y = screen_y - self.y - self.shadow_margin
        if local_x < 0 or local_y < 0 or local_x >= self.content_w or local_y >= self.content_h:
            return False
        return self.content_mask.getpixel((int(local_x), int(local_y))) > 10

    def _is_interactive_point(self, screen_x: int, screen_y: int) -> bool:
        return (
            self._is_inside_content(screen_x, screen_y)
            or self._button_index_at_screen_point(screen_x, screen_y) is not None
        )

    def _on_mouse_move(self) -> None:
        cursor = self._cursor_pos()
        if self.dragging:
            self._move_to(cursor.x - self.drag_offset.x, cursor.y - self.drag_offset.y)
            return

        if not self.tracking_mouse and self.hwnd:
            event_track = TRACKMOUSEEVENT()
            event_track.cbSize = ctypes.sizeof(TRACKMOUSEEVENT)
            event_track.dwFlags = 0x00000002
            event_track.hwndTrack = self.hwnd
            event_track.dwHoverTime = 0
            self.user32.TrackMouseEvent(ctypes.byref(event_track))
            self.tracking_mouse = True

        hover = self._button_index_at_screen_point(cursor.x, cursor.y)
        if hover != self.hover_index:
            self.hover_index = hover
            self._update_layered_window()
        self._start_button_fade(1.0)

    def _on_left_down_from_client(self, l_param: int) -> None:
        if not self.hwnd:
            return
        client_x, client_y = _lparam_client_xy(l_param)
        self.pressed_index = self._button_index_at_window_point(client_x, client_y)
        self.user32.SetCapture(self.hwnd)
        if self.pressed_index is not None:
            self.button_alpha = 1.0
            self.fade_target = 1.0
            self.hover_index = self.pressed_index
            self._update_layered_window()
            return
        screen_x = self.x + client_x
        screen_y = self.y + client_y
        if self._is_inside_content(screen_x, screen_y):
            self.dragging = True
            self.drag_offset = POINT(client_x, client_y)
            self.drag_start = POINT(self.x, self.y)

    def _on_left_up_from_client(self, l_param: int) -> None:
        client_x, client_y = _lparam_client_xy(l_param)
        was_dragging = self.dragging
        pressed = self.pressed_index
        self.dragging = False
        self.pressed_index = None
        if self.hwnd:
            self.user32.ReleaseCapture()
        if was_dragging:
            return
        if pressed is None:
            return
        hit = self._button_index_at_window_point(client_x, client_y)
        if hit == pressed:
            self._button_action(hit)
        else:
            self._update_layered_window()

    def _button_action(self, index: int) -> None:
        if index == 0:
            if not copy_image_to_clipboard(self.base_image):
                print("Copy failed.")
        elif index == 1:
            self._close()

    def _start_button_fade(self, target: float) -> None:
        target = max(0.0, min(1.0, target))
        if abs(self.fade_target - target) < 0.01:
            return
        self.fade_target = target
        self.fade_start_alpha = self.button_alpha
        self.fade_start_time = time.perf_counter()

    def _on_timer(self) -> None:
        cursor = self._cursor_pos()
        inside = (
            self._is_inside_content(cursor.x, cursor.y)
            or self._button_index_at_screen_point(cursor.x, cursor.y) is not None
        )
        if not inside and not self.dragging:
            if self.hover_index is not None:
                self.hover_index = None
                self._update_layered_window()
            self._start_button_fade(0.0)

        if abs(self.button_alpha - self.fade_target) < 0.005:
            return
        elapsed = (time.perf_counter() - self.fade_start_time) * 1000
        progress = min(1.0, elapsed / BUTTON_FADE_MS)
        self.button_alpha = self.fade_start_alpha + (
            self.fade_target - self.fade_start_alpha
        ) * progress
        self._update_layered_window()

    def _render_base(self) -> Image.Image:
        cached = self.base_cache.get(self.pinned)
        if cached is not None:
            return cached.copy()

        canvas = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        content_rect = (
            self.shadow_margin,
            self.shadow_margin,
            self.shadow_margin + self.content_w,
            self.shadow_margin + self.content_h,
        )

        shadow_color = self.theme["shadow"]
        for blur, offset, opacity in (
            (4, (0, 1), 0.42),
            (15, (0, 5), 0.30),
        ):
            shadow = _rounded_shadow_layer(
                (self.width, self.height),
                content_rect,
                self.radius,
                shadow_color,
                blur=blur,
                offset=offset,
                opacity=opacity,
            )
            canvas.alpha_composite(shadow)

        rounded = self.base_image.copy()
        rounded.putalpha(self.content_mask)
        canvas.alpha_composite(rounded, (self.shadow_margin, self.shadow_margin))

        border_color = (
            self.theme["border_pinned"]
            if self.pinned
            else self.theme["border_unpinned"]
        )
        border_width = PREVIEW_BORDER_PINNED if self.pinned else PREVIEW_BORDER_UNPINNED
        border = _outer_rounded_border(
            (self.content_w, self.content_h),
            self.radius,
            border_color,
            border_width,
        )
        canvas.alpha_composite(
            border,
            (self.shadow_margin - border_width, self.shadow_margin - border_width),
        )

        self.base_cache[self.pinned] = canvas
        return canvas.copy()

    def _make_icon(self, name: str, active: bool = True) -> Image.Image:
        scale = AA_SCALE
        size = BUTTON_ICON_SIZE
        image = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        color = self.theme["button_icon"]
        if not active:
            color = (color[0], color[1], color[2], 145)
        w = max(2, round(1.7 * scale))
        s = scale

        if name == "copy":
            draw.rounded_rectangle(
                (7 * s, 4 * s, 17 * s, 14 * s),
                radius=2 * s,
                outline=color,
                width=w,
            )
            draw.rounded_rectangle(
                (4 * s, 7 * s, 14 * s, 17 * s),
                radius=2 * s,
                outline=color,
                width=w,
            )
        elif name == "close":
            draw.line((5 * s, 5 * s, 15 * s, 15 * s), fill=color, width=w)
            draw.line((15 * s, 5 * s, 5 * s, 15 * s), fill=color, width=w)

        return image.resize((size, size), _resample_filter())

    def _render_toolbar(self) -> Image.Image:
        bar_w = BUTTON_COUNT * BUTTON_SIZE + (BUTTON_COUNT - 1) * BUTTON_GAP
        bar = Image.new("RGBA", (bar_w, BUTTON_SIZE), (0, 0, 0, 0))
        self.button_rects = []
        icons = ("copy", "close")
        for index, name in enumerate(icons):
            x = index * (BUTTON_SIZE + BUTTON_GAP)
            state_color = self.theme["button_bg"]
            if self.pressed_index == index:
                state_color = self.theme["button_pressed"]
            elif self.hover_index == index:
                state_color = self.theme["button_hover"]

            button = Image.new("RGBA", (BUTTON_SIZE, BUTTON_SIZE), (0, 0, 0, 0))
            draw = ImageDraw.Draw(button)
            draw.rounded_rectangle(
                (0, 0, BUTTON_SIZE - 1, BUTTON_SIZE - 1),
                radius=8,
                fill=state_color,
                outline=self.theme["button_border"],
                width=1,
            )
            icon = self._make_icon(name)
            icon_pos = ((BUTTON_SIZE - BUTTON_ICON_SIZE) // 2, (BUTTON_SIZE - BUTTON_ICON_SIZE) // 2)
            button.alpha_composite(icon, icon_pos)
            bar.alpha_composite(button, (x, 0))
        return _apply_opacity(bar, self.button_alpha * 0.96)

    def _render_window_image(self) -> Image.Image:
        image = self._render_base()
        if self.button_alpha > 0.01:
            bar = self._render_toolbar()
            left, top, _right, _bottom = self._button_bar_rect()
            image.alpha_composite(bar, (left, top))
        return image

    def _update_layered_window(self) -> None:
        if not self.hwnd:
            return
        image = self._render_window_image()
        data = _rgba_to_bgra(image)

        screen_dc = self.user32.GetDC(None)
        if not screen_dc:
            return
        mem_dc = self.gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            self.user32.ReleaseDC(None, screen_dc)
            return

        bits = ctypes.c_void_p()
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.width
        bmi.bmiHeader.biHeight = -self.height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bitmap = self.gdi32.CreateDIBSection(
            screen_dc,
            ctypes.byref(bmi),
            0,
            ctypes.byref(bits),
            None,
            0,
        )
        if not bitmap:
            self.gdi32.DeleteDC(mem_dc)
            self.user32.ReleaseDC(None, screen_dc)
            return

        ctypes.memmove(bits, data, len(data))
        old_bitmap = self.gdi32.SelectObject(mem_dc, bitmap)
        dst_point = POINT(self.x, self.y)
        src_point = POINT(0, 0)
        blend_size = SIZE(self.width, self.height)
        blend = BLENDFUNCTION(0, 0, 255, 1)
        self.user32.UpdateLayeredWindow(
            self.hwnd,
            screen_dc,
            ctypes.byref(dst_point),
            ctypes.byref(blend_size),
            mem_dc,
            ctypes.byref(src_point),
            0,
            ctypes.byref(blend),
            0x00000002,
        )

        if old_bitmap:
            self.gdi32.SelectObject(mem_dc, old_bitmap)
        self.gdi32.DeleteObject(bitmap)
        self.gdi32.DeleteDC(mem_dc)
        self.user32.ReleaseDC(None, screen_dc)

    def _close(self) -> None:
        if self.allow_destroy:
            return
        self.allow_destroy = True
        if self.hwnd:
            self.user32.DestroyWindow(self.hwnd)


def main() -> int:
    setup_dpi_awareness()
    if "--self-check" in sys.argv:
        return 0 if self_check() else 1

    theme_data = theme()
    hidden_windows = hide_existing_preview_windows()
    ui = None
    try:
        screenshot = ImageGrab.grab(all_screens=True)
        left, top, _width, _height = get_virtual_screen_rect()
        root = tk.Tk()
        ui = SelectionUI(root, screenshot, (left, top), theme_data)
        root.mainloop()
    finally:
        restore_preview_windows(hidden_windows)

    if ui is None or ui.selection is None or ui.selection_origin is None:
        return 0
    PreviewUI(ui.selection, origin=ui.selection_origin).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
