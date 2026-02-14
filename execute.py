"""
FILENAME: execute.py
FILE PIPELINE:
- INPUTS:
  - stdin JSON:
      raw: str (prior VLM output text)
      tools: dict[str,bool] tool allowlist
      execute: bool master gate
      physical_execution: bool (Win32 input)
      sandbox: bool (forces physical_execution False)
      sandbox_reset: bool
      width,height,marks: screenshot settings for capture.py
- OUTPUTS:
  - stdout JSON:
      executed: list[str]   (canonical actions that were accepted)
      noted: list[str]      (ignored/unparsed/gated actions)
      wants_screenshot: bool
      screenshot_b64: str   (from capture.py)

SST NOTE:
- This file never mutates the VLM text used by main.py as SST.
- It only parses it to decide which actions to execute.
"""

import ast
import ctypes
import ctypes.wintypes
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Final

_MOVE_STEPS: Final[int] = 20
_STEP_DELAY: Final[float] = 0.01
_CLICK_DELAY: Final[float] = 0.12

CAPTURE_SCRIPT: Final[Path] = Path(__file__).parent / "capture.py"

_shcore: Final[ctypes.WinDLL] = ctypes.WinDLL("shcore", use_last_error=True)
_shcore.SetProcessDpiAwareness(2)
_user32: Final[ctypes.WinDLL] = ctypes.WinDLL("user32", use_last_error=True)

_screen_w: Final[int] = _user32.GetSystemMetrics(0)
_screen_h: Final[int] = _user32.GetSystemMetrics(1)

KNOWN_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {"left_click", "right_click", "double_left_click", "drag", "type", "screenshot", "focus", "click"}
)
ALIASES: Final[dict[str, str]] = {"click": "left_click"}

PHYSICAL_EXECUTION_DEFAULT: Final[bool] = False
SANDBOX_DEFAULT: Final[bool] = False

# SendInput implementation
INPUT_MOUSE: Final[int] = 0
INPUT_KEYBOARD: Final[int] = 1
MOUSEEVENTF_LEFTDOWN: Final[int] = 0x0002
MOUSEEVENTF_LEFTUP: Final[int] = 0x0004
MOUSEEVENTF_RIGHTDOWN: Final[int] = 0x0008
MOUSEEVENTF_RIGHTUP: Final[int] = 0x0010
MOUSEEVENTF_MOVE: Final[int] = 0x0001
MOUSEEVENTF_ABSOLUTE: Final[int] = 0x8000
KEYEVENTF_KEYUP: Final[int] = 0x0002
KEYEVENTF_UNICODE: Final[int] = 0x0004

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


_user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
_user32.SendInput.restype = ctypes.c_uint


def _send_inputs(items: list[INPUT]) -> None:
    n = len(items)
    if n <= 0:
        return
    arr = (INPUT * n)(*items)
    sent = _user32.SendInput(n, arr, ctypes.sizeof(INPUT))
    if sent != n:
        raise OSError(ctypes.get_last_error())


def _send_mouse(flags: int, abs_x: int | None = None, abs_y: int | None = None) -> None:
    i = INPUT()
    i.type = INPUT_MOUSE
    dx = 0
    dy = 0
    f = flags
    if abs_x is not None and abs_y is not None:
        dx = abs_x
        dy = abs_y
        f |= MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE
    i.u.mi = MOUSEINPUT(dx, dy, 0, f, 0, 0)
    _send_inputs([i])


def _send_unicode_text(text: str) -> None:
    items: list[INPUT] = []
    for ch in text:
        if ch == "\r":
            continue
        code = 0x000D if ch == "\n" else ord(ch)
        down = INPUT()
        down.type = INPUT_KEYBOARD
        down.u.ki = KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0)
        up = INPUT()
        up.type = INPUT_KEYBOARD
        up.u.ki = KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
        items.append(down)
        items.append(up)
    _send_inputs(items)


def _to_px(v: int, dim: int) -> int:
    v = 0 if v < 0 else 1000 if v > 1000 else v
    return int((v / 1000) * dim)


def _to_abs_65535(x_px: int, y_px: int) -> tuple[int, int]:
    ax = int((x_px / max(1, _screen_w - 1)) * 65535)
    ay = int((y_px / max(1, _screen_h - 1)) * 65535)
    ax = 0 if ax < 0 else 65535 if ax > 65535 else ax
    ay = 0 if ay < 0 else 65535 if ay > 65535 else ay
    return ax, ay


def _cursor_pos() -> tuple[int, int]:
    pt = ctypes.wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _smooth_move(tx_px: int, ty_px: int) -> None:
    sx, sy = _cursor_pos()
    dx, dy = tx_px - sx, ty_px - sy
    for i in range(_MOVE_STEPS + 1):
        t = i / _MOVE_STEPS
        t = t * t * (3.0 - 2.0 * t)
        x = int(sx + dx * t)
        y = int(sy + dy * t)
        ax, ay = _to_abs_65535(x, y)
        _send_mouse(0, ax, ay)
        time.sleep(_STEP_DELAY)


def _mouse_click(down_flag: int, up_flag: int) -> None:
    _send_mouse(down_flag)
    time.sleep(0.02)
    _send_mouse(up_flag)


def _type_text(text: str) -> None:
    _send_unicode_text(text)


def _do_left_click(x: int, y: int) -> None:
    _smooth_move(_to_px(x, _screen_w), _to_px(y, _screen_h))
    time.sleep(_CLICK_DELAY)
    _mouse_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)


def _do_right_click(x: int, y: int) -> None:
    _smooth_move(_to_px(x, _screen_w), _to_px(y, _screen_h))
    time.sleep(_CLICK_DELAY)
    _mouse_click(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)


def _do_double_left_click(x: int, y: int) -> None:
    _do_left_click(x, y)
    time.sleep(0.06)
    _do_left_click(x, y)


def _do_drag(x1: int, y1: int, x2: int, y2: int) -> None:
    _smooth_move(_to_px(x1, _screen_w), _to_px(y1, _screen_h))
    time.sleep(0.08)
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.06)
    _smooth_move(_to_px(x2, _screen_w), _to_px(y2, _screen_h))
    time.sleep(0.06)
    _send_mouse(MOUSEEVENTF_LEFTUP)


def _parse_actions(raw: str) -> list[str]:
    out: list[str] = []
    section = ""
    saw_actions_header = False

    for line in raw.splitlines():
        s = line.strip()
        u = s.upper().rstrip(":")
        if u == "NARRATIVE":
            section = "narrative"
            continue
        if u == "ACTIONS":
            section = "actions"
            saw_actions_header = True
            continue
        if section == "actions" and s:
            out.append(s)

    if saw_actions_header:
        return out

    # Fallback: accept call-like lines even without ACTIONS header
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if "(" in s and s.endswith(")"):
            out.append(s)
    return out


def _parse_call(line: str) -> tuple[str, list[object], dict[str, object]] | None:
    try:
        node = ast.parse(line.strip(), mode="eval").body
    except SyntaxError:
        return None
    if not isinstance(node, ast.Call):
        return None
    if not isinstance(node.func, ast.Name):
        return None

    name = node.func.id
    if name not in KNOWN_FUNCTIONS:
        return None
    name = ALIASES.get(name, name)

    args: list[object] = []
    for a in node.args:
        if not isinstance(a, ast.Constant):
            return None
        args.append(a.value)

    kwargs: dict[str, object] = {}
    for kw in node.keywords:
        if kw.arg is None:
            return None
        if not isinstance(kw.value, ast.Constant):
            return None
        kwargs[kw.arg] = kw.value.value

    return name, args, kwargs


def _arg_int(args: list[object], kwargs: dict[str, object], idx: int, key: str) -> int | None:
    if idx < len(args):
        try:
            return int(args[idx])
        except Exception:
            return None
    if key in kwargs:
        try:
            return int(kwargs[key])
        except Exception:
            return None
    return None


def _arg_str(args: list[object], kwargs: dict[str, object], idx: int, key: str) -> str | None:
    if idx < len(args):
        try:
            return str(args[idx])
        except Exception:
            return None
    if key in kwargs:
        try:
            return str(kwargs[key])
        except Exception:
            return None
    return None


def _canon(name: str, args: list[object], kwargs: dict[str, object]) -> str:
    if name == "type":
        t = _arg_str(args, kwargs, 0, "text")
        if t is None:
            t = ""
        return f"type({json.dumps(t)})"

    if name in ("left_click", "right_click", "double_left_click"):
        x = _arg_int(args, kwargs, 0, "x")
        y = _arg_int(args, kwargs, 1, "y")
        if x is None or y is None:
            x, y = 0, 0
        return f"{name}({int(x)}, {int(y)})"

    if name == "drag":
        x1 = _arg_int(args, kwargs, 0, "x1")
        y1 = _arg_int(args, kwargs, 1, "y1")
        x2 = _arg_int(args, kwargs, 2, "x2")
        y2 = _arg_int(args, kwargs, 3, "y2")
        if None in (x1, y1, x2, y2):
            x1, y1, x2, y2 = 0, 0, 0, 0
        return f"drag({int(x1)}, {int(y1)}, {int(x2)}, {int(y2)})"

    if name in ("screenshot", "focus"):
        return f"{name}()"

    return name + "()"


def _run_capture(actions: list[str], width: int, height: int, marks: bool, sandbox: bool, sandbox_reset: bool) -> str:
    payload = json.dumps(
        {"actions": actions, "width": width, "height": height, "marks": marks, "sandbox": sandbox, "sandbox_reset": sandbox_reset}
    )
    r = subprocess.run([sys.executable, str(CAPTURE_SCRIPT)], input=payload, capture_output=True, text=True)
    return r.stdout


def main() -> None:
    request = json.loads(sys.stdin.read() or "{}")
    raw = str(request.get("raw", ""))
    tools: dict[str, bool] = request.get("tools", {}) if isinstance(request.get("tools", {}), dict) else {}
    master_execute = bool(request.get("execute", True))
    width = int(request.get("width", 0))
    height = int(request.get("height", 0))
    marks = bool(request.get("marks", True))

    sandbox = bool(request.get("sandbox", SANDBOX_DEFAULT))
    sandbox_reset = bool(request.get("sandbox_reset", False))

    physical_execute = bool(request.get("physical_execution", PHYSICAL_EXECUTION_DEFAULT))
    if sandbox:
        physical_execute = False

    executed: list[str] = []
    noted: list[str] = []
    wants_screenshot = False

    for line in _parse_actions(raw):
        parsed = _parse_call(line)
        if parsed is None:
            noted.append(line)
            continue
        name, args, kwargs = parsed
        canon = _canon(name, args, kwargs)

        if name == "screenshot":
            wants_screenshot = True
            noted.append(canon)
            continue
        if name == "focus":
            noted.append(canon)
            continue
        if (not master_execute) or (not tools.get(name, True)):
            noted.append(canon)
            continue

        try:
            match name:
                case "left_click":
                    x = _arg_int(args, kwargs, 0, "x")
                    y = _arg_int(args, kwargs, 1, "y")
                    if x is None or y is None:
                        noted.append(line)
                    else:
                        if physical_execute:
                            _do_left_click(x, y)
                        executed.append(canon)
                case "right_click":
                    x = _arg_int(args, kwargs, 0, "x")
                    y = _arg_int(args, kwargs, 1, "y")
                    if x is None or y is None:
                        noted.append(line)
                    else:
                        if physical_execute:
                            _do_right_click(x, y)
                        executed.append(canon)
                case "double_left_click":
                    x = _arg_int(args, kwargs, 0, "x")
                    y = _arg_int(args, kwargs, 1, "y")
                    if x is None or y is None:
                        noted.append(line)
                    else:
                        if physical_execute:
                            _do_double_left_click(x, y)
                        executed.append(canon)
                case "drag":
                    x1 = _arg_int(args, kwargs, 0, "x1")
                    y1 = _arg_int(args, kwargs, 1, "y1")
                    x2 = _arg_int(args, kwargs, 2, "x2")
                    y2 = _arg_int(args, kwargs, 3, "y2")
                    if None in (x1, y1, x2, y2):
                        noted.append(line)
                    else:
                        if physical_execute:
                            _do_drag(int(x1), int(y1), int(x2), int(y2))
                        executed.append(canon)
                case "type":
                    t = _arg_str(args, kwargs, 0, "text")
                    if t is None:
                        noted.append(line)
                    else:
                        if physical_execute:
                            _type_text(t)
                        executed.append(canon)
                case _:
                    noted.append(line)
        except Exception:
            noted.append(line)

    screenshot_b64 = _run_capture(executed, width, height, marks, sandbox, sandbox_reset)
    sys.stdout.write(
        json.dumps(
            {
                "executed": executed,
                "noted": noted,
                "wants_screenshot": wants_screenshot,
                "screenshot_b64": screenshot_b64,
            }
        )
    )
    sys.stdout.flush()


if __name__ == "__main__":
    main()
