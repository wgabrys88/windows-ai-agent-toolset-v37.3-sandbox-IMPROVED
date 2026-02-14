"""
FILENAME: main.py
FILE PIPELINE:
- INPUTS:
  - state.story (prior raw VLM output, verbatim)
  - execute.py result: executed/noted/screenshot_b64
  - config.py sampling values
- OUTPUTS:
  - stdout: ONLY the next raw VLM output text (verbatim)
  - dump artifacts (optional): dump/turn_XXXX.json + dump/turn_XXXX.png

SINGLE SOURCE OF TRUTH (SST) GUARANTEE:
- The prior VLM output text is forwarded to the next VLM call unchanged as the first user message.
- Any executor feedback is sent as a SECOND user message (separate from SST story).
- The panel proxy (panel.py) can optionally enforce SST again on the wire.

RUNTIME:
- Windows 11, Python 3.13+
- Stdlib only
"""

import base64
import importlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

import config as franz_config

API: Final[str] = "http://localhost:1234/v1/chat/completions"
MODEL: Final[str] = "qwen3-vl-2b-instruct-1m"

WIDTH: Final[int] = 512
HEIGHT: Final[int] = 288
VISUAL_MARKS: Final[bool] = True
LOOP_DELAY: Final[float] = 1.0
EXECUTE_ACTIONS: Final[bool] = True

SANDBOX: Final[bool] = True
SANDBOX_RESET: Final[bool] = False
PHYSICAL_EXECUTION: Final[bool] = False
DEBUG_DUMP: Final[bool] = True

EXECUTE_SCRIPT: Final[Path] = Path(__file__).parent / "execute.py"
SANDBOX_CANVAS: Final[Path] = Path(__file__).parent / "sandbox_canvas.bmp"
STATE_FILE: Final[Path] = Path(__file__).parent / "state.json"

SYSTEM_PROMPT: Final[str] = """\
You control a Windows 11 desktop using these functions:
left_click(x,y), right_click(x,y), double_left_click(x,y), drag(x1,y1,x2,y2), type(text), screenshot(), click(x,y).
Coordinates are integers in 0..1000 relative to the current screenshot (0,0 top-left; 1000,1000 bottom-right).
Marks on the screenshot show actions that were actually executed.

SANDBOX MODE NOTE:
If the image looks like a black canvas (not a real desktop), you are in sandbox mode.
In sandbox mode:
- drag draws persistent white lines
- left_click (or click) places a small white circle
- right_click places a small white rectangle
- type(text) draws white text at the most recent click location

Reply in exactly two sections:

NARRATIVE:
Briefly describe what you will do next and ask any needed questions. No coordinates here.

ACTIONS:
One function call per line. No extra text. Use screenshot() whenever you need a fresh view.
If you have nothing else to do, output screenshot().
""".strip()


@dataclass(slots=True)
class ToolConfig:
    left_click: bool = True
    right_click: bool = True
    double_left_click: bool = True
    drag: bool = True
    type: bool = True
    screenshot: bool = True
    click: bool = True

    def to_dict(self) -> dict[str, bool]:
        return {
            "left_click": self.left_click,
            "right_click": self.right_click,
            "double_left_click": self.double_left_click,
            "drag": self.drag,
            "type": self.type,
            "screenshot": self.screenshot,
            "click": self.click,
        }


TOOLS: Final[ToolConfig] = ToolConfig()


@dataclass(slots=True)
class PipelineState:
    story: str = ""
    turn: int = 0


def _load_state() -> PipelineState:
    try:
        o = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        if isinstance(o, dict):
            st = PipelineState()
            st.story = str(o.get('story', ''))
            st.turn = int(o.get('turn', 0))
            return st
    except Exception:
        pass
    return PipelineState()


def _save_state(st: PipelineState, prev_story: str, raw: str, executor_result: dict[str, object]) -> None:
    try:
        out = {
            'turn': st.turn,
            'story': st.story,
            'prev_story': prev_story,
            'vlm_raw': raw,
            'executed': executor_result.get('executed', []),
            'noted': executor_result.get('noted', []),
            'wants_screenshot': executor_result.get('wants_screenshot', False),
            'execute_actions': EXECUTE_ACTIONS,
            'tools': TOOLS.to_dict(),
            'timestamp': datetime.now().isoformat(),
        }
        STATE_FILE.write_text(json.dumps(out, indent=2), encoding='utf-8')
    except Exception:
        pass


def _sampling_dict() -> dict[str, float | int]:
    return {
        "temperature": float(franz_config.TEMPERATURE),
        "top_p": float(franz_config.TOP_P),
        "max_tokens": int(franz_config.MAX_TOKENS),
    }


def _infer(screenshot_b64: str, prev_story: str, feedback: str) -> str:
    payload: dict[str, object] = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [{"type": "text", "text": prev_story}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": feedback},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"}},
                ],
            },
        ],
        **_sampling_dict(),
    }

    req = urllib.request.Request(API, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"})

    delay = 0.5
    last_err: Exception | None = None
    for _ in range(5):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body: dict[str, object] = json.load(resp)
            return body["choices"][0]["message"]["content"]  # type: ignore[index,return-value]
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
            last_err = e
            time.sleep(delay)
            delay = 8.0 if delay * 2.0 > 8.0 else delay * 2.0

    raise RuntimeError(f"VLM request failed after retries: {last_err}")


def _run_executor(raw: str) -> dict[str, object]:
    executor_input = json.dumps(
        {
            "raw": raw,
            "tools": TOOLS.to_dict(),
            "execute": EXECUTE_ACTIONS,
            "physical_execution": PHYSICAL_EXECUTION,
            "sandbox": SANDBOX,
            "sandbox_reset": SANDBOX_RESET,
            "width": WIDTH,
            "height": HEIGHT,
            "marks": VISUAL_MARKS,
        }
    )
    result = subprocess.run(
        [sys.executable, str(EXECUTE_SCRIPT)],
        input=executor_input,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout or "{}")


def _dump(dump_dir: Path, turn: int, prev_story: str, raw: str, executor_result: dict[str, object]) -> None:
    screenshot_b64 = str(executor_result.get("screenshot_b64", ""))
    if screenshot_b64:
        (dump_dir / f"turn_{turn:04d}.png").write_bytes(base64.b64decode(screenshot_b64))

    run_state = {
        "turn": turn,
        "story": prev_story,
        "vlm_raw": raw,
        "executed": executor_result.get("executed", []),
        "noted": executor_result.get("noted", []),
        "wants_screenshot": executor_result.get("wants_screenshot", False),
        "execute_actions": EXECUTE_ACTIONS,
        "tools": TOOLS.to_dict(),
        "timestamp": datetime.now().isoformat(),
    }
    (dump_dir / f"turn_{turn:04d}.json").write_text(json.dumps(run_state, indent=2), encoding="utf-8")


def main() -> None:
    dump_dir: Path | None = None
    if DEBUG_DUMP:
        dump_dir = Path("dump") / datetime.now().strftime("run_%Y%m%d_%H%M%S")
        dump_dir.mkdir(parents=True, exist_ok=True)

    # Ensure sandbox canvas exists early
    if SANDBOX and not SANDBOX_CANVAS.is_file():
        _run_executor("")

    time.sleep(1.0)

    state = _load_state()

    while True:
        state.turn += 1
        importlib.reload(franz_config)

        prev_story = state.story
        executor_result = _run_executor(prev_story)
        screenshot_b64 = str(executor_result.get("screenshot_b64", ""))

        executed = executor_result.get("executed", [])
        noted = executor_result.get("noted", [])
        feedback = "EXECUTOR_FEEDBACK:\\nexecuted=" + json.dumps(executed) + "\\nignored=" + json.dumps(noted)

        raw = _infer(screenshot_b64, prev_story, feedback)

        sys.stdout.write(raw)
        sys.stdout.flush()

        if dump_dir is not None:
            _dump(dump_dir, state.turn, prev_story, raw, executor_result)

        state.story = raw
        _save_state(state, prev_story, raw, executor_result)
        time.sleep(LOOP_DELAY)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
