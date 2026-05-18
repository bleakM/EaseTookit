import ctypes
import math
import os
import sys
import threading
import time
from ctypes import wintypes


DESIGN_ICON_SIZE = 81
BASE_ICON_SIZE = 40
BASE_SHADOW_MARGIN = 5
BASE_TOP_MARGIN = 24
FADE_SECONDS = 0.10
RENDER_SCALE = 4
CACHE_VERSION = 4
CACHE_DIR_NAME = "keyboard_lock_bgra_cache"

LIGHT_THEME = {
    "bg": (0xF3, 0xF3, 0xF3),
    "hover_bg": (0xE8, 0xE8, 0xE8),
    "icon": (0x1A, 0x1C, 0x1F),
}
DARK_THEME = {
    "bg": (0x24, 0x24, 0x24),
    "hover_bg": (0x30, 0x30, 0x30),
    "icon": (0xFF, 0xFF, 0xFF),
}

_HOOK_CALLBACKS: dict[str, object] = {}
_WINDOW_CALLBACKS: dict[str, object] = {}
_WINDOWS: dict[int, "_ClickUnlockWindow"] = {}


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


def start_hidden_mode() -> None:
    if os.name != "nt":
        print("This script currently supports Windows only.")
        return

    _set_process_dpi_awareness()
    stop_event = threading.Event()

    hook_thread = threading.Thread(
        target=_hook_loop,
        args=(stop_event,),
        daemon=True,
    )
    hook_thread.start()

    popup = _ClickUnlockWindow(stop_event)
    popup.run()
    stop_event.set()
    hook_thread.join(timeout=1.0)


def _hook_loop(stop_event: threading.Event) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    WH_KEYBOARD_LL = 13
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    WM_KEYUP = 0x0101
    WM_SYSKEYUP = 0x0105
    WM_QUIT = 0x0012
    HC_ACTION = 0
    PM_REMOVE = 0x0001

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    HHOOK = ctypes.c_void_p
    HINSTANCE = ctypes.c_void_p
    HookProc = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

    user32.SetWindowsHookExW.argtypes = [
        ctypes.c_int,
        ctypes.c_void_p,
        HINSTANCE,
        wintypes.DWORD,
    ]
    user32.SetWindowsHookExW.restype = HHOOK
    user32.UnhookWindowsHookEx.argtypes = [HHOOK]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, WPARAM, LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LPARAM
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    startup_held_keys = {
        vk for vk in range(1, 256) if user32.GetAsyncKeyState(vk) & 0x8000
    }

    def on_keyboard(n_code, w_param, l_param):
        if n_code != HC_ACTION:
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        data = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        vk_code = int(data.vkCode)
        is_up = w_param in (WM_KEYUP, WM_SYSKEYUP)
        is_down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)

        if vk_code in startup_held_keys:
            if is_up:
                startup_held_keys.discard(vk_code)
                return user32.CallNextHookEx(None, n_code, w_param, l_param)
            return 1

        if startup_held_keys:
            return 1

        if is_down or is_up:
            return 1

        return 1

    keyboard_proc = HookProc(on_keyboard)
    _HOOK_CALLBACKS["keyboard"] = keyboard_proc

    h_keyboard = user32.SetWindowsHookExW(WH_KEYBOARD_LL, keyboard_proc, None, 0)

    if not h_keyboard:
        error_code = ctypes.get_last_error()
        _show_error(
            "Failed to install keyboard hook. "
            f"GetLastError={error_code}. Run as admin if needed."
        )
        stop_event.set()
        return

    msg = wintypes.MSG()
    try:
        while not stop_event.is_set():
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_QUIT:
                    stop_event.set()
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.01)
    finally:
        if h_keyboard:
            user32.UnhookWindowsHookEx(h_keyboard)


def _set_process_dpi_awareness() -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        per_monitor_v2 = ctypes.c_void_p(-4)
        if user32.SetProcessDpiAwarenessContext(per_monitor_v2):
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


def _is_dark_mode() -> bool:
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            apps_use_light_theme, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return int(apps_use_light_theme) == 0
    except (OSError, ValueError):
        return False


def _current_theme_name() -> str:
    if _is_dark_mode():
        return "dark"
    return "light"


def _current_theme() -> dict[str, tuple[int, int, int]]:
    if _current_theme_name() == "dark":
        return DARK_THEME
    return LIGHT_THEME


def _show_error(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, "Keyboard Lock", 0x10)
    except Exception:
        print(message)


def _show_info(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, "Keyboard Lock", 0x40)
    except Exception:
        print(message)


def _inside_round_rect(x: float, y: float, size: int, radius: float) -> bool:
    if x < 0 or y < 0 or x >= size or y >= size:
        return False

    left = radius
    right = size - radius
    top = radius
    bottom = size - radius

    cx = min(max(x, left), right)
    cy = min(max(y, top), bottom)
    return (x - cx) * (x - cx) + (y - cy) * (y - cy) <= radius * radius


def _rounded_rect_signed_distance(
    x: float,
    y: float,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
) -> float:
    half_w = (right - left) / 2.0
    half_h = (bottom - top) / 2.0
    center_x = (left + right) / 2.0
    center_y = (top + bottom) / 2.0
    qx = abs(x - center_x) - (half_w - radius)
    qy = abs(y - center_y) - (half_h - radius)
    outside_x = max(qx, 0.0)
    outside_y = max(qy, 0.0)
    outside = math.hypot(outside_x, outside_y)
    inside = min(max(qx, qy), 0.0)
    return outside + inside - radius


def _combined_shadow_alpha(
    x: float,
    y: float,
    canvas_size: int,
    button_offset: float,
    button_size: int,
    radius: float,
    theme_name: str,
) -> float:
    if theme_name == "dark":
        shadows = (
            (0.8, 1.4, 0.22, 3.0),
            (3.0, 5.5, 0.14, 8.0),
        )
    else:
        shadows = (
            (0.8, 1.2, 0.06, 2.8),
            (2.5, 4.5, 0.05, 7.0),
        )

    edge_distance = min(x, y, canvas_size - x, canvas_size - y)
    if edge_distance < 1.0:
        return 0.0
    edge_fade = min(1.0, max(0.0, (edge_distance - 1.0) / 3.0))

    alpha = 0.0
    for offset_y, blur, opacity, extent in shadows:
        distance = _rounded_rect_signed_distance(
            x,
            y,
            button_offset,
            button_offset + offset_y,
            button_offset + button_size,
            button_offset + offset_y + button_size,
            radius,
        )
        distance = max(0.0, distance)
        if distance > extent:
            continue
        extent_fade = (1.0 - distance / extent) ** 1.5
        shadow_alpha = opacity * math.exp(-(distance * distance) / (2.0 * blur * blur))
        shadow_alpha *= extent_fade
        alpha = 1.0 - (1.0 - alpha) * (1.0 - shadow_alpha)
    alpha = min(alpha * edge_fade, 1.0)
    if alpha < 0.004:
        return 0.0
    return alpha


def _mix_color(
    base: tuple[int, int, int],
    overlay: tuple[int, int, int],
    alpha: float,
) -> tuple[int, int, int]:
    alpha = max(0.0, min(1.0, alpha))
    return (
        round(base[0] * (1.0 - alpha) + overlay[0] * alpha),
        round(base[1] * (1.0 - alpha) + overlay[1] * alpha),
        round(base[2] * (1.0 - alpha) + overlay[2] * alpha),
    )


def _signed_word(value: int) -> int:
    value &= 0xFFFF
    if value & 0x8000:
        return value - 0x10000
    return value


def _lparam_screen_xy(l_param: int) -> tuple[int, int]:
    value = int(l_param) & 0xFFFFFFFF
    return _signed_word(value), _signed_word(value >> 16)


def _button_surface_color(
    x: float,
    y: float,
    button_size: int,
    theme_name: str,
    bg: tuple[int, int, int],
    radius: float,
) -> tuple[int, int, int]:
    color = bg
    if theme_name == "dark":
        border_color = (255, 255, 255)
        border_alpha = 0.08
        top_alpha = 0.10
        bottom_alpha = 0.00
    else:
        border_color = (0, 0, 0)
        border_alpha = 0.06
        top_alpha = 0.55
        bottom_alpha = 0.05

    if _round_rect_stroke(x, y, 0.0, 0.0, button_size, button_size, radius, 1.0):
        color = _mix_color(color, border_color, border_alpha)

    if y <= 1.0 and _inside_round_rect(x, y, button_size, radius):
        color = _mix_color(color, (255, 255, 255), top_alpha)
    elif y >= button_size - 1.0 and bottom_alpha > 0:
        color = _mix_color(color, (0, 0, 0), bottom_alpha)

    return color


def _cache_dir() -> str:
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, CACHE_DIR_NAME)


def _cached_bitmap_path(
    button_size: int,
    canvas_size: int,
    theme_name: str,
    hovered: bool,
) -> str:
    state = "unlock" if hovered else "lock"
    name = f"v{CACHE_VERSION}_{theme_name}_{button_size}_{canvas_size}_{state}.bgra"
    return os.path.join(_cache_dir(), name)


def _load_or_render_icon_bitmap(
    button_size: int,
    canvas_size: int,
    theme_name: str,
    theme: dict[str, tuple[int, int, int]],
    hovered: bool,
) -> bytes:
    path = _cached_bitmap_path(button_size, canvas_size, theme_name, hovered)
    expected_size = canvas_size * canvas_size * 4

    try:
        with open(path, "rb") as handle:
            data = handle.read()
        if len(data) == expected_size:
            return data
    except OSError:
        pass

    data = _render_icon_bitmap(button_size, canvas_size, theme_name, theme, hovered)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = f"{path}.tmp"
        with open(temp_path, "wb") as handle:
            handle.write(data)
        os.replace(temp_path, path)
    except OSError:
        pass
    return data


def _distance_to_segment(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    dx = x2 - x1
    dy = y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= 0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    nx = x1 + t * dx
    ny = y1 + t * dy
    return math.hypot(px - nx, py - ny)


def _angle_between(angle: float, start: float, end: float) -> bool:
    angle %= 360.0
    start %= 360.0
    end %= 360.0
    if start <= end:
        return start <= angle <= end
    return angle >= start or angle <= end


def _arc_stroke(
    x: float,
    y: float,
    cx: float,
    cy: float,
    radius: float,
    start_angle: float,
    end_angle: float,
    stroke_width: float,
) -> bool:
    dist = math.hypot(x - cx, y - cy)
    if abs(dist - radius) > stroke_width / 2.0:
        return False
    angle = math.degrees(math.atan2(y - cy, x - cx))
    return _angle_between(angle, start_angle, end_angle)


def _round_rect_stroke(
    x: float,
    y: float,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
    stroke_width: float,
) -> bool:
    outer = _inside_local_round_rect(x, y, left, top, right, bottom, radius)
    inner = _inside_local_round_rect(
        x,
        y,
        left + stroke_width,
        top + stroke_width,
        right - stroke_width,
        bottom - stroke_width,
        max(0.0, radius - stroke_width),
    )
    return outer and not inner


def _inside_local_round_rect(
    x: float,
    y: float,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
) -> bool:
    if x < left or y < top or x > right or y > bottom:
        return False
    cx = min(max(x, left + radius), right - radius)
    cy = min(max(y, top + radius), bottom - radius)
    return (x - cx) * (x - cx) + (y - cy) * (y - cy) <= radius * radius


def _lock_shape(x: float, y: float, size: int, unlocked: bool) -> bool:
    u = size / DESIGN_ICON_SIZE
    sw = 2.35 * u

    body = _round_rect_stroke(
        x,
        y,
        27.7 * u,
        37.5 * u,
        53.3 * u,
        58.0 * u,
        5.3 * u,
        sw,
    )

    keyhole = (
        math.hypot(x - 40.5 * u, y - 46.7 * u) <= 1.45 * u
        or _distance_to_segment(x, y, 40.5 * u, 48.2 * u, 40.5 * u, 52.0 * u)
        <= 1.05 * u
    )

    if unlocked:
        shackle = (
            _distance_to_segment(x, y, 50.0 * u, 38.5 * u, 50.0 * u, 34.5 * u)
            <= sw / 2.0
            or _arc_stroke(
                x,
                y,
                40.5 * u,
                34.3 * u,
                9.6 * u,
                188.0,
                356.0,
                sw,
            )
        )
        return body or keyhole or shackle

    shackle = (
        _distance_to_segment(x, y, 31.2 * u, 38.8 * u, 31.2 * u, 34.2 * u)
        <= sw / 2.0
        or _distance_to_segment(x, y, 49.8 * u, 38.8 * u, 49.8 * u, 34.2 * u)
        <= sw / 2.0
        or _arc_stroke(
            x,
            y,
            40.5 * u,
            34.2 * u,
            9.3 * u,
            180.0,
            360.0,
            sw,
        )
    )
    return body or keyhole or shackle


def _render_icon_bitmap(
    button_size: int,
    canvas_size: int,
    theme_name: str,
    theme: dict[str, tuple[int, int, int]],
    hovered: bool,
) -> bytes:
    radius = 20.0 * button_size / DESIGN_ICON_SIZE
    button_offset = (canvas_size - button_size) / 2.0
    bg = theme["hover_bg"] if hovered else theme["bg"]
    icon = theme["icon"]
    high_size = canvas_size * RENDER_SCALE
    high_pixels = bytearray(high_size * high_size * 4)

    for hy in range(high_size):
        y = (hy + 0.5) / RENDER_SCALE
        for hx in range(high_size):
            x = (hx + 0.5) / RENDER_SCALE
            offset = (hy * high_size + hx) * 4
            local_x = x - button_offset
            local_y = y - button_offset

            if _inside_round_rect(local_x, local_y, button_size, radius):
                r, g, b = _button_surface_color(
                    local_x,
                    local_y,
                    button_size,
                    theme_name,
                    bg,
                    radius,
                )
            else:
                shadow_alpha = _combined_shadow_alpha(
                    x,
                    y,
                    canvas_size,
                    button_offset,
                    button_size,
                    radius,
                    theme_name,
                )
                if shadow_alpha <= 0.002:
                    continue
                r = g = b = 0
                high_pixels[offset] = r
                high_pixels[offset + 1] = g
                high_pixels[offset + 2] = b
                high_pixels[offset + 3] = round(255 * shadow_alpha)
                continue

            if _lock_shape(local_x, local_y, button_size, hovered):
                r, g, b = icon
            high_pixels[offset] = r
            high_pixels[offset + 1] = g
            high_pixels[offset + 2] = b
            high_pixels[offset + 3] = 255

    samples = RENDER_SCALE * RENDER_SCALE
    output = bytearray(canvas_size * canvas_size * 4)
    for y in range(canvas_size):
        for x in range(canvas_size):
            sum_a = 0
            sum_r = 0
            sum_g = 0
            sum_b = 0
            for sy in range(RENDER_SCALE):
                hy = y * RENDER_SCALE + sy
                base = (hy * high_size + x * RENDER_SCALE) * 4
                for sx in range(RENDER_SCALE):
                    offset = base + sx * 4
                    a = high_pixels[offset + 3]
                    sum_a += a
                    sum_r += high_pixels[offset] * a
                    sum_g += high_pixels[offset + 1] * a
                    sum_b += high_pixels[offset + 2] * a
            out = (y * canvas_size + x) * 4
            output[out] = round(sum_b / samples / 255)
            output[out + 1] = round(sum_g / samples / 255)
            output[out + 2] = round(sum_r / samples / 255)
            output[out + 3] = round(sum_a / samples)
    return bytes(output)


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


class _ClickUnlockWindow:
    def __init__(self, stop_event: threading.Event) -> None:
        self.stop_event = stop_event
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_api()

        self.button_size = self._scale_for_dpi(BASE_ICON_SIZE)
        self.shadow_margin = self._scale_for_dpi(BASE_SHADOW_MARGIN)
        self.size = self.button_size + self.shadow_margin * 2
        self.top_margin = self._scale_for_dpi(BASE_TOP_MARGIN)
        self.theme_name = _current_theme_name()
        self.theme = DARK_THEME if self.theme_name == "dark" else LIGHT_THEME
        self.normal_bitmap = _load_or_render_icon_bitmap(
            self.button_size,
            self.size,
            self.theme_name,
            self.theme,
            False,
        )
        self.hover_bitmap = _load_or_render_icon_bitmap(
            self.button_size,
            self.size,
            self.theme_name,
            self.theme,
            True,
        )
        self.x, self.y = self._default_window_xy()

        self.hwnd = None
        self.hovered = False
        self.tracking_mouse = False
        self.dragging = False
        self.drag_moved = False
        self.drag_threshold = self._scale_for_dpi(4)
        self.drag_start_cursor = POINT(0, 0)
        self.drag_start_position = POINT(self.x, self.y)
        self.alpha = 0
        self.fade_from = 0
        self.fade_to = 255
        self.fade_start = 0.0
        self.fade_duration = FADE_SECONDS
        self.destroy_after_fade = False
        self.allow_destroy = False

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
        self.user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            WPARAM,
            LPARAM,
        ]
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
        self.user32.SetTimer.argtypes = [
            wintypes.HWND,
            ULONG_PTR,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        self.user32.SetTimer.restype = ULONG_PTR
        self.user32.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
        self.user32.KillTimer.restype = wintypes.BOOL
        self.user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.user32.GetSystemMetrics.restype = ctypes.c_int
        self.user32.GetDpiForSystem.restype = wintypes.UINT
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

    def _scale_for_dpi(self, value: int) -> int:
        try:
            dpi = self.user32.GetDpiForSystem()
        except (AttributeError, OSError):
            dpi = 96
        return max(1, round(value * int(dpi) / 96))

    def run(self) -> None:
        self._create_window()
        if not self.hwnd:
            self.stop_event.set()
            return

        self._update_layered_window()
        self.user32.ShowWindow(self.hwnd, 4)
        self._position_window()
        self._start_fade(255, FADE_SECONDS, destroy_after=False)
        self.user32.SetTimer(self.hwnd, 1, 10, None)

        msg = wintypes.MSG()
        while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

    def _create_window(self) -> None:
        class_name = f"KeyboardLockClickUnlock_{os.getpid()}"
        h_instance = self.kernel32.GetModuleHandleW(None)

        def wnd_proc(hwnd, msg, w_param, l_param):
            window = _WINDOWS.get(int(hwnd))
            if window is None:
                return self.user32.DefWindowProcW(hwnd, msg, w_param, l_param)
            return window._handle_message(hwnd, msg, w_param, l_param)

        wnd_proc_callback = WNDPROC(wnd_proc)
        _WINDOW_CALLBACKS["overlay"] = wnd_proc_callback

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
        wnd_class.lpszClassName = class_name
        wnd_class.hIconSm = None

        atom = self.user32.RegisterClassExW(ctypes.byref(wnd_class))
        if not atom:
            _show_error(
                "Failed to register overlay window class. "
                f"GetLastError={ctypes.get_last_error()}."
            )
            return

        ex_style = 0x00080000 | 0x00000008 | 0x00000080 | 0x08000000
        style = 0x80000000
        hwnd = self.user32.CreateWindowExW(
            ex_style,
            class_name,
            "Keyboard Lock",
            style,
            self.x,
            self.y,
            self.size,
            self.size,
            None,
            None,
            h_instance,
            None,
        )
        if not hwnd:
            _show_error(
                "Failed to create overlay window. "
                f"GetLastError={ctypes.get_last_error()}."
            )
            return

        self.hwnd = hwnd
        _WINDOWS[int(hwnd)] = self

    def _default_window_xy(self) -> tuple[int, int]:
        screen_w = self.user32.GetSystemMetrics(0)
        y = max(0, self.top_margin - self.shadow_margin)
        return max(0, (screen_w - self.size) // 2), y

    def _virtual_bounds(self) -> tuple[int, int, int, int]:
        left = self.user32.GetSystemMetrics(76)
        top = self.user32.GetSystemMetrics(77)
        width = self.user32.GetSystemMetrics(78)
        height = self.user32.GetSystemMetrics(79)
        if width <= 0 or height <= 0:
            left = 0
            top = 0
            width = self.user32.GetSystemMetrics(0)
            height = self.user32.GetSystemMetrics(1)
        return left, top, width, height

    def _clamp_window_xy(self, x: int, y: int) -> tuple[int, int]:
        left, top, width, height = self._virtual_bounds()
        max_x = left + max(0, width - self.size)
        max_y = top + max(0, height - self.size)
        return min(max(x, left), max_x), min(max(y, top), max_y)

    def _position_window(self) -> None:
        if not self.hwnd:
            return
        self.x, self.y = self._clamp_window_xy(self.x, self.y)
        hwnd_topmost = wintypes.HWND(-1)
        swp_noactivate = 0x0010
        swp_showwindow = 0x0040
        self.user32.SetWindowPos(
            self.hwnd,
            hwnd_topmost,
            self.x,
            self.y,
            self.size,
            self.size,
            swp_noactivate | swp_showwindow,
        )

    def _move_window_to(self, x: int, y: int) -> None:
        self.x, self.y = self._clamp_window_xy(x, y)
        self._position_window()

    def _handle_message(self, hwnd, msg, w_param, l_param):
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_LBUTTONUP = 0x0202
        WM_MOUSELEAVE = 0x02A3
        WM_NCHITTEST = 0x0084
        WM_MOUSEACTIVATE = 0x0021
        WM_TIMER = 0x0113
        WM_CLOSE = 0x0010
        WM_DESTROY = 0x0002
        WM_DISPLAYCHANGE = 0x007E
        WM_DPICHANGED = 0x02E0
        WM_CAPTURECHANGED = 0x0215
        MA_NOACTIVATE = 3
        HTCLIENT = 1
        HTTRANSPARENT = -1

        if msg == WM_NCHITTEST:
            screen_x, screen_y = _lparam_screen_xy(l_param)
            if self._screen_point_inside_button(screen_x, screen_y):
                return HTCLIENT
            return HTTRANSPARENT
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_MOUSEMOVE:
            self._on_mouse_move()
            return 0
        if msg == WM_MOUSELEAVE:
            if self.dragging:
                return 0
            self.tracking_mouse = False
            if self.hovered:
                self.hovered = False
                self._update_layered_window()
            return 0
        if msg == WM_LBUTTONDOWN:
            self._on_left_button_down()
            return 0
        if msg == WM_LBUTTONUP:
            self._on_left_button_up()
            return 0
        if msg == WM_CAPTURECHANGED:
            self.dragging = False
            return 0
        if msg == WM_TIMER:
            self._on_timer()
            return 0
        if msg in (WM_DISPLAYCHANGE, WM_DPICHANGED):
            self._position_window()
            return 0
        if msg == WM_CLOSE:
            if self.allow_destroy:
                self.user32.DestroyWindow(hwnd)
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

    def _screen_point_inside_button(self, screen_x: int, screen_y: int) -> bool:
        local_x = screen_x - self.x - self.shadow_margin
        local_y = screen_y - self.y - self.shadow_margin
        radius = 20.0 * self.button_size / DESIGN_ICON_SIZE
        return _inside_round_rect(local_x, local_y, self.button_size, radius)

    def _cursor_inside_button(self, cursor: POINT) -> bool:
        return self._screen_point_inside_button(cursor.x, cursor.y)

    def _on_left_button_down(self) -> None:
        if not self.hwnd or self.destroy_after_fade:
            return
        cursor = self._cursor_pos()
        if not self._cursor_inside_button(cursor):
            return
        self.user32.SetCapture(self.hwnd)
        self.dragging = True
        self.drag_moved = False
        self.drag_start_cursor = POINT(cursor.x, cursor.y)
        self.drag_start_position = POINT(self.x, self.y)
        if not self.hovered:
            self.hovered = True
            self._update_layered_window()

    def _on_left_button_up(self) -> None:
        if not self.dragging:
            return

        cursor = self._cursor_pos()
        dx = cursor.x - self.drag_start_cursor.x
        dy = cursor.y - self.drag_start_cursor.y
        moved = self.drag_moved or dx * dx + dy * dy > self.drag_threshold**2

        self.dragging = False
        self.user32.ReleaseCapture()

        if moved:
            return
        if not self._cursor_inside_button(cursor):
            return
        self._unlock_and_fade_out()

    def _on_mouse_move(self) -> None:
        if self.dragging:
            cursor = self._cursor_pos()
            dx = cursor.x - self.drag_start_cursor.x
            dy = cursor.y - self.drag_start_cursor.y
            if dx * dx + dy * dy > self.drag_threshold**2:
                self.drag_moved = True
            if self.drag_moved:
                self._move_window_to(
                    self.drag_start_position.x + dx,
                    self.drag_start_position.y + dy,
                )
            return

        cursor = self._cursor_pos()
        inside_button = self._cursor_inside_button(cursor)

        if not self.tracking_mouse and self.hwnd:
            event_track = TRACKMOUSEEVENT()
            event_track.cbSize = ctypes.sizeof(TRACKMOUSEEVENT)
            event_track.dwFlags = 0x00000002
            event_track.hwndTrack = self.hwnd
            event_track.dwHoverTime = 0
            self.user32.TrackMouseEvent(ctypes.byref(event_track))
            self.tracking_mouse = True

        if inside_button != self.hovered:
            self.hovered = inside_button
            self._update_layered_window()

    def _unlock_and_fade_out(self) -> None:
        if self.destroy_after_fade:
            return
        self.stop_event.set()
        self._start_fade(0, FADE_SECONDS, destroy_after=True)

    def _on_timer(self) -> None:
        if self.stop_event.is_set() and not self.destroy_after_fade:
            self._start_fade(0, FADE_SECONDS, destroy_after=True)

        if self.fade_start <= 0:
            return

        elapsed = time.perf_counter() - self.fade_start
        if self.fade_duration <= 0:
            progress = 1.0
        else:
            progress = min(1.0, elapsed / self.fade_duration)
        self.alpha = round(
            self.fade_from + (self.fade_to - self.fade_from) * progress
        )
        self._update_layered_window()

        if progress >= 1.0:
            self.fade_start = 0.0
            self.alpha = self.fade_to
            if self.destroy_after_fade:
                self.allow_destroy = True
                if self.hwnd:
                    self.user32.DestroyWindow(self.hwnd)

    def _start_fade(
        self,
        target_alpha: int,
        duration: float,
        destroy_after: bool,
    ) -> None:
        self.fade_from = self.alpha
        self.fade_to = max(0, min(255, target_alpha))
        self.fade_duration = duration
        self.fade_start = time.perf_counter()
        self.destroy_after_fade = destroy_after

    def _current_bitmap(self) -> bytes:
        if self.hovered:
            return self.hover_bitmap
        return self.normal_bitmap

    def _update_layered_window(self) -> None:
        if not self.hwnd:
            return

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
        bmi.bmiHeader.biWidth = self.size
        bmi.bmiHeader.biHeight = -self.size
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

        ctypes.memmove(bits, self._current_bitmap(), self.size * self.size * 4)
        old_bitmap = self.gdi32.SelectObject(mem_dc, bitmap)

        dst_point = POINT(self.x, self.y)
        src_point = POINT(0, 0)
        blend_size = SIZE(self.size, self.size)
        blend = BLENDFUNCTION(0, 0, self.alpha, 1)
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


def main() -> int:
    if "--show" in sys.argv or "--config" in sys.argv:
        _show_info("Keyboard Lock now unlocks by clicking the top-center icon.")
        return 0

    start_hidden_mode()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
