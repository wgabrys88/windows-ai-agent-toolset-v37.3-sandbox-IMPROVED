"""
FILENAME: panel.py
FILE PIPELINE:
- INPUTS:
  - HTTP from main.py: POST /v1/chat/completions (OpenAI compatible)
  - Browser UI: GET / (panel), SSE /events, POST /forward_request, POST /forward_response
  - Optional bench calls:
      POST /bench_executor -> runs execute.py and capture.py
      POST /bench_vlm      -> forwards a request to the upstream VLM
- OUTPUTS:
  - HTTP to upstream VLM: POST http://UP_HOST:UP_PORT/v1/chat/completions
  - HTTP back to main.py: upstream response JSON (unchanged except for enforced SST and image insertion)
  - Browser UI events for Wireshark-like visibility

SINGLE SOURCE OF TRUTH (SST) VERIFICATION:
- SST means: the prior VLM output text (story) must be passed unchanged as the FIRST user message to the next VLM call.
- This panel enforces SST by default:
  - It captures the original story text from the intercepted request.
  - Before forwarding upstream, it overwrites the first user text with that captured story.
  - It verifies equality; if missing/mismatched, it blocks forwarding.

RUN:
- Start LM Studio (or other OpenAI compatible server) on UP_PORT (default 1235)
- Run: python panel.py
- main.py should point at this proxy: http://localhost:1234/v1/chat/completions
- Open: http://localhost:1234/
"""

from __future__ import annotations

import hashlib
import json
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# ------------------------------
# Config
# ------------------------------
HOST, PORT = "0.0.0.0", 1234
UP_HOST, UP_PORT, UP_TIMEOUT = "127.0.0.1", 1235, 300
UPSTREAM = f"http://{UP_HOST}:{UP_PORT}/v1/chat/completions"

MAIN_PY = Path(__file__).with_name("main.py")
EXECUTE_PY = Path(__file__).with_name("execute.py")

IMAGE_PLACEHOLDER = "<IMAGE_ON_CANVAS>"

# ------------------------------
# Shared State
# ------------------------------
_lock = threading.Lock()
_turn = 0

# One in-flight edit at a time (main.py is synchronous)
_edited_request: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
_edited_response: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)

_sse_clients: list[queue.Queue[str]] = []
_sse_lock = threading.Lock()


@dataclass
class Intercept:
    turn: int
    stripped_request_json: str
    story1: str
    story_hash: str
    story2: str


_last_intercept: Intercept | None = None


def _sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _sse_broadcast(event: str, data: dict[str, Any]) -> None:
    msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
    with _sse_lock:
        for q in list(_sse_clients):
            try:
                q.put_nowait(msg)
            except Exception:
                pass


def _json_response(handler: BaseHTTPRequestHandler, status: int, obj: Any) -> None:
    body = json.dumps(obj).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    ln = int(handler.headers.get("Content-Length", "0") or "0")
    raw = handler.rfile.read(ln) if ln > 0 else b"{}"
    try:
        obj = json.loads(raw.decode("utf-8"))
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return {}


def _extract_text_from_message(msg: dict[str, Any]) -> str:
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out: list[str] = []
        for part in c:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                out.append(part["text"])
        return "\n".join(out)
    return ""


def _set_first_user_text(messages: list[dict[str, Any]], new_text: str) -> bool:
    for m in messages:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = new_text
            return True
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "text":
                    part["text"] = new_text
                    return True
            c.insert(0, {"type": "text", "text": new_text})
            return True
    return False


def _get_user_texts(messages: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for m in messages:
        if m.get("role") == "user":
            out.append(_extract_text_from_message(m))
    return out


def _strip_images(body: dict[str, Any]) -> dict[str, Any]:
    b = json.loads(json.dumps(body))
    msgs = b.get("messages")
    if not isinstance(msgs, list):
        return b
    for m in msgs:
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for part in c:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                iu = part.get("image_url")
                if isinstance(iu, dict):
                    iu["url"] = IMAGE_PLACEHOLDER
    return b


def _insert_canvas_image(body: dict[str, Any], canvas_b64: str) -> None:
    data_url = f"data:image/png;base64,{canvas_b64}"
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return
    for m in msgs:
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for part in c:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                iu = part.get("image_url")
                if isinstance(iu, dict) and iu.get("url") == IMAGE_PLACEHOLDER:
                    iu["url"] = data_url
                    return
    for m in msgs:
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for part in c:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                iu = part.get("image_url")
                if isinstance(iu, dict):
                    iu["url"] = data_url
                    return
    for m in reversed(msgs):
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, list):
            c.append({"type": "image_url", "image_url": {"url": data_url}})
            return
        m["content"] = [{"type": "text", "text": str(c) if c is not None else ""}, {"type": "image_url", "image_url": {"url": data_url}}]
        return


def _request_summary(body: dict[str, Any]) -> str:
    model = str(body.get("model", ""))
    temp = body.get("temperature")
    top_p = body.get("top_p")
    max_tokens = body.get("max_tokens")
    msgs = body.get("messages")
    lines: list[str] = []
    lines.append(f"model: {model}")
    lines.append(f"temperature: {temp}")
    lines.append(f"top_p: {top_p}")
    lines.append(f"max_tokens: {max_tokens}")
    lines.append("")
    lines.append("messages:")
    if isinstance(msgs, list):
        for i, m in enumerate(msgs):
            role = str(m.get("role", ""))
            txt = _extract_text_from_message(m).replace("\r", "")
            if len(txt) > 800:
                txt = txt[:800] + "..."
            lines.append(f"- [{i}] role={role}")
            if txt:
                for ln in txt.splitlines():
                    lines.append("    " + ln)
            c = m.get("content")
            if isinstance(c, list):
                has_img = any(isinstance(p, dict) and p.get("type") == "image_url" for p in c)
                if has_img:
                    lines.append("    [image_url present]")
    return "\n".join(lines)


def _forward_upstream(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8")
    req = Request(UPSTREAM, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=UP_TIMEOUT) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            return resp.status, out
    except HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw}
    except URLError as e:
        return 502, {"error": str(e)}


def _extract_assistant_text(body: dict[str, Any]) -> str:
    try:
        ch = body.get("choices")
        if isinstance(ch, list) and ch:
            msg = ch[0].get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
    except Exception:
        pass
    return ""


def _set_assistant_text(body: dict[str, Any], text: str) -> None:
    try:
        ch = body.get("choices")
        if isinstance(ch, list) and ch:
            msg = ch[0].get("message")
            if isinstance(msg, dict):
                msg["content"] = text
    except Exception:
        pass


def _run_executor_bench(raw_story: str, sandbox: bool, sandbox_reset: bool) -> dict[str, Any]:
    payload = {
        "raw": raw_story,
        "tools": {"left_click": True, "right_click": True, "double_left_click": True, "drag": True, "type": True, "screenshot": True, "click": True},
        "execute": True,
        "physical_execution": False,
        "sandbox": bool(sandbox),
        "sandbox_reset": bool(sandbox_reset),
        "width": 512,
        "height": 288,
        "marks": True,
    }
    r = subprocess.run([sys.executable, str(EXECUTE_PY)], input=json.dumps(payload), capture_output=True, text=True)
    try:
        return json.loads(r.stdout or "{}")
    except Exception:
        return {"error": "executor returned invalid JSON", "stdout": r.stdout, "stderr": r.stderr}


# ------------------------------
# HTTP Handler
# ------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "FRANZPanel/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/":
            body = _html_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q: queue.Queue[str] = queue.Queue()
            with _sse_lock:
                _sse_clients.append(q)

            try:
                self.wfile.write(b"event: hello\ndata: {}\n\n")
                self.wfile.flush()
                while True:
                    msg = q.get()
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                with _sse_lock:
                    if q in _sse_clients:
                        _sse_clients.remove(q)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path == "/forward_request":
            obj = _read_json(self)
            try:
                _edited_request.put_nowait(obj)
            except Exception:
                try:
                    _edited_request.get_nowait()
                except Exception:
                    pass
                try:
                    _edited_request.put_nowait(obj)
                except Exception:
                    pass
            _json_response(self, 200, {"ok": True})
            return

        if self.path == "/forward_response":
            obj = _read_json(self)
            try:
                _edited_response.put_nowait(obj)
            except Exception:
                try:
                    _edited_response.get_nowait()
                except Exception:
                    pass
                try:
                    _edited_response.put_nowait(obj)
                except Exception:
                    pass
            _json_response(self, 200, {"ok": True})
            return

        if self.path == "/bench_executor":
            obj = _read_json(self)
            raw_story = str(obj.get("raw", ""))
            sandbox = bool(obj.get("sandbox", True))
            sandbox_reset = bool(obj.get("sandbox_reset", False))
            res = _run_executor_bench(raw_story, sandbox, sandbox_reset)
            _json_response(self, 200, res)
            return

        if self.path == "/bench_vlm":
            obj = _read_json(self)
            req_str = str(obj.get("request_stripped", ""))
            canvas_b64 = str(obj.get("canvas_b64", ""))
            sst_lock = bool(obj.get("sst_lock", True))

            with _lock:
                li = _last_intercept

            if li is None:
                _json_response(self, 400, {"error": "no intercepted request available"})
                return

            if not req_str:
                req_str = li.stripped_request_json

            try:
                body = json.loads(req_str)
            except Exception:
                _json_response(self, 400, {"error": "invalid request_stripped JSON"})
                return

            msgs = body.get("messages")
            if not isinstance(msgs, list):
                _json_response(self, 400, {"error": "request missing messages"})
                return

            if sst_lock:
                ok = _set_first_user_text(msgs, li.story1)
                if not ok:
                    _json_response(self, 400, {"error": "cannot set first user message"})
                    return

            user_texts = _get_user_texts(msgs)
            if not user_texts or user_texts[0] != li.story1:
                _json_response(self, 400, {"error": "SST verification failed"})
                return

            if canvas_b64:
                _insert_canvas_image(body, canvas_b64)

            st, out = _forward_upstream(body)
            _json_response(self, st, out)
            return

        if self.path == "/launch_main":
            _start_main_process()
            _json_response(self, 200, {"ok": True})
            return

        if self.path == "/v1/chat/completions":
            self._handle_proxy()
            return

        self.send_response(404)
        self.end_headers()

    def _handle_proxy(self) -> None:
        global _turn, _last_intercept

        body = _read_json(self)
        msgs = body.get("messages")
        if not isinstance(msgs, list):
            _json_response(self, 400, {"error": "missing messages"})
            return

        with _lock:
            _turn += 1
            turn = _turn

        user_texts = _get_user_texts(msgs)
        story1 = user_texts[0] if len(user_texts) >= 1 else ""
        story2 = user_texts[1] if len(user_texts) >= 2 else ""
        story_hash = _sha256_text(story1)

        stripped = _strip_images(body)
        stripped_json = json.dumps(stripped, indent=2)

        itc = Intercept(turn=turn, stripped_request_json=stripped_json, story1=story1, story_hash=story_hash, story2=story2)
        with _lock:
            _last_intercept = itc

        _sse_broadcast(
            "incoming_request",
            {
                "turn": turn,
                "story1": story1,
                "story_hash": story_hash,
                "story2": story2,
                "request_stripped": stripped_json,
                "request_summary": _request_summary(stripped),
            },
        )

        try:
            edit = _edited_request.get(timeout=UP_TIMEOUT)
        except Exception:
            _json_response(self, 408, {"error": "timeout waiting for panel"})
            return

        action = str(edit.get("action", "forward"))
        if action == "skip":
            out = {
                "id": "panel-skip",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model", ""),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "NARRATIVE:\nSkipped by panel.\n\nACTIONS:\nscreenshot()"},
                        "finish_reason": "stop",
                    }
                ],
            }
            _json_response(self, 200, out)
            return

        req_str = str(edit.get("request_stripped", ""))
        canvas_b64 = str(edit.get("canvas_b64", ""))
        sst_lock = bool(edit.get("sst_lock", True))

        try:
            upstream_body = json.loads(req_str) if req_str else stripped
        except Exception:
            upstream_body = stripped

        msgs2 = upstream_body.get("messages")
        if not isinstance(msgs2, list):
            _json_response(self, 400, {"error": "edited request missing messages"})
            return

        if sst_lock:
            ok = _set_first_user_text(msgs2, story1)
            if not ok:
                _json_response(self, 400, {"error": "cannot set first user message"})
                return

        user_texts2 = _get_user_texts(msgs2)
        if not user_texts2 or user_texts2[0] != story1:
            _sse_broadcast("verify_failed", {"turn": turn, "expected_hash": story_hash})
            _json_response(self, 400, {"error": "SST verification failed"})
            return

        if canvas_b64:
            _insert_canvas_image(upstream_body, canvas_b64)

        st, up_out = _forward_upstream(upstream_body)

        _sse_broadcast(
            "incoming_response",
            {
                "turn": turn,
                "status": st,
                "assistant": _extract_assistant_text(up_out),
                "raw_response": json.dumps(up_out, indent=2),
            },
        )

        try:
            resp_edit = _edited_response.get_nowait()
            if isinstance(resp_edit, dict) and "assistant" in resp_edit:
                _set_assistant_text(up_out, str(resp_edit.get("assistant", "")))
        except Exception:
            pass

        _json_response(self, st, up_out)


# ------------------------------
# UI HTML
# ------------------------------

def _html_page() -> str:
    tpl = """<!doctype html>
<html>
<head>
<meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>FRANZ Panel</title>
<style>
body{background:#050607;color:#d6dde8;font-family:Consolas,'Courier New',monospace;margin:0;height:100vh;overflow:hidden;}
#wrap{display:flex;gap:8px;padding:10px;height:100%;box-sizing:border-box;}
#left{width:50%;min-width:320px;background:#0b0d12;border:1px solid #1b2330;border-radius:8px;padding:12px;overflow:auto;}
#right{flex:1;background:#0b0d12;border:1px solid #1b2330;border-radius:8px;padding:12px;overflow:auto;}
.h{font-size:14px;color:#7aa2ff;text-align:center;letter-spacing:1px;margin-bottom:10px;}
.lab{font-size:10px;color:#7a8398;text-transform:uppercase;letter-spacing:.8px;margin:10px 0 4px 0;}
.row{display:flex;gap:8px;flex-wrap:wrap;}
.btn{padding:7px 12px;background:#141c2a;color:#d6dde8;border:1px solid #1b2330;border-radius:6px;cursor:pointer;font-weight:700;font-size:11px;}
.btn:hover{border-color:#476bff;}
.ta{width:100%;background:#070a10;color:#d6dde8;border:1px solid #1b2330;border-radius:6px;padding:10px;font-family:inherit;font-size:11px;line-height:1.5;white-space:pre;resize:vertical;min-height:80px;}
.ta:focus{outline:none;border-color:#476bff;}
.mono{white-space:pre-wrap;word-break:break-word;background:#070a10;border:1px solid #1b2330;border-radius:6px;padding:10px;}
.small{font-size:11px;color:#a6b0c6;}
#status{display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid #1b2330;border-radius:6px;background:#0a0d12;color:#7a8398;font-weight:700;font-size:11px;}
.dot{width:7px;height:7px;border-radius:50%;background:#101828;}
#canvas{border:1px solid #1b2330;border-radius:8px;display:block;max-width:100%;height:auto;}
input[type='checkbox']{transform:scale(1.1);}
summary{cursor:pointer;color:#a6b0c6;}
</style>
</head>
<body>
<div id='wrap'>
  <div id='left'>
    <div class='h'>FRANZ PANEL</div>
    <div id='status'><div class='dot'></div><div id='stxt'>idle</div></div>

    <div class='lab'>turn / sst</div>
    <div class='mono small'>Turn: <span id='turn'>-</span>\nSST sha256: <span id='hash'>-</span></div>

    <div class='lab'>story1 (sst, locked)</div>
    <div id='story1' class='mono'></div>

    <div class='row' style='margin-top:8px;'>
      <label class='small'><input id='sst_lock' type='checkbox' checked> SST lock (enforce + verify)</label>
    </div>

    <div class='lab'>story2 / feedback (editable)</div>
    <textarea id='story2' class='ta'></textarea>

    <div class='lab'>request view (readable)</div>
    <textarea id='req_view' class='ta' readonly></textarea>

    <details style='margin-top:8px;'>
      <summary>advanced raw request json (editable)</summary>
      <textarea id='req_raw' class='ta'></textarea>
    </details>

    <div class='lab'>canvas</div>
    <img id='canvas' alt='canvas'>

    <div class='row' style='margin-top:10px;'>
      <button class='btn' onclick='doForward()'>forward</button>
      <button class='btn' onclick='doSkip()'>skip</button>
      <button class='btn' onclick='doBenchVLM()'>bench vlm (no main)</button>
    </div>

    <div class='lab'>bench python executor (no vlm)</div>
    <div class='row'>
      <button class='btn' onclick='benchExecGood()'>good demo</button>
      <button class='btn' onclick='benchExecBad()'>bad demo</button>
      <button class='btn' onclick='benchExecReset()'>reset canvas</button>
    </div>
    <div class='mono small' id='bench_exec_out' style='margin-top:8px;'></div>

    <div class='lab'>launcher</div>
    <div class='row'>
      <button class='btn' onclick='launchMain()'>launch main.py</button>
      <button class='btn' onclick='openUpstream()'>open upstream</button>
    </div>
  </div>

  <div id='right'>
    <div class='h'>RESPONSE</div>
    <div class='lab'>assistant content (editable override)</div>
    <textarea id='assistant' class='ta'></textarea>

    <div class='row'>
      <button class='btn' onclick='sendRespOverride()'>send override</button>
    </div>

    <details style='margin-top:8px;'>
      <summary>advanced raw response json</summary>
      <textarea id='resp_raw' class='ta' readonly></textarea>
    </details>
  </div>
</div>

<script>
let lastReqStr = "";
let lastCanvasB64 = "";

function setStatus(txt){
  document.getElementById('stxt').textContent = txt;
}

function b64FromDataUrl(url){
  if(!url) return "";
  let i = url.indexOf('base64,');
  if(i<0) return "";
  return url.slice(i+7);
}

function safeJSONParse(s){
  try { return JSON.parse(s); } catch(e){ return null; }
}

function setCanvasFromStripped(reqStr){
  let obj = safeJSONParse(reqStr);
  if(!obj) return;
  let msgs = obj.messages;
  if(!Array.isArray(msgs)) return;
  for (const m of msgs){
    const c = m.content;
    if(!Array.isArray(c)) continue;
    for(const p of c){
      if(p && p.type==='image_url' && p.image_url && typeof p.image_url.url==='string'){
        const u = p.image_url.url;
        if(u.startsWith('data:image')){
          document.getElementById('canvas').src = u;
          lastCanvasB64 = b64FromDataUrl(u);
          return;
        }
      }
    }
  }
}

function injectStory2(reqStr, story2){
  const obj = safeJSONParse(reqStr);
  if(!obj) return reqStr;
  const msgs = obj.messages;
  if(!Array.isArray(msgs)) return reqStr;
  let userCount = 0;
  for (const m of msgs){
    if(m.role !== 'user') continue;
    userCount += 1;
    if(userCount !== 2) continue;
    const c = m.content;
    if(typeof c === 'string'){
      m.content = story2;
      return JSON.stringify(obj, null, 2);
    }
    if(Array.isArray(c)){
      let set = false;
      for (const p of c){
        if(p && p.type==='text'){
          p.text = story2;
          set = true;
          break;
        }
      }
      if(!set){
        c.unshift({type:'text', text:story2});
      }
      return JSON.stringify(obj, null, 2);
    }
  }
  return reqStr;
}

async function postJSON(url, obj){
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(obj)});
  const t = await r.text();
  let j = null;
  try{ j = JSON.parse(t); } catch(e){}
  return {status:r.status, text:t, json:j};
}

async function doForward(){
  setStatus('forwarding...');
  const sst = document.getElementById('sst_lock').checked;
  let reqStr = document.getElementById('req_raw').value || lastReqStr;
  reqStr = injectStory2(reqStr, document.getElementById('story2').value);
  await postJSON('/forward_request', {action:'forward', request_stripped:reqStr, canvas_b64:lastCanvasB64, sst_lock:sst});
}

async function doSkip(){
  setStatus('skipping...');
  await postJSON('/forward_request', {action:'skip'});
}

async function sendRespOverride(){
  const a = document.getElementById('assistant').value;
  await postJSON('/forward_response', {assistant:a});
}

async function doBenchVLM(){
  const sst = document.getElementById('sst_lock').checked;
  let reqStr = document.getElementById('req_raw').value || lastReqStr;
  reqStr = injectStory2(reqStr, document.getElementById('story2').value);
  setStatus('benching vlm...');
  const r = await postJSON('/bench_vlm', {request_stripped:reqStr, canvas_b64:lastCanvasB64, sst_lock:sst});
  if(r.json){
    const asst = (r.json.choices && r.json.choices[0] && r.json.choices[0].message && r.json.choices[0].message.content) ? r.json.choices[0].message.content : '';
    document.getElementById('assistant').value = asst;
    document.getElementById('resp_raw').value = JSON.stringify(r.json, null, 2);
  } else {
    document.getElementById('resp_raw').value = r.text;
  }
  setStatus('bench done');
}

async function benchExec(raw, reset){
  setStatus('benching executor...');
  const r = await postJSON('/bench_executor', {raw:raw, sandbox:true, sandbox_reset:!!reset});
  if(r.json){
    const ex = JSON.stringify(r.json.executed || []);
    const nt = JSON.stringify(r.json.noted || []);
    document.getElementById('bench_exec_out').textContent = 'executed=' + ex + '\nnoted=' + nt;
    if(r.json.screenshot_b64){
      const url = 'data:image/png;base64,' + r.json.screenshot_b64;
      document.getElementById('canvas').src = url;
      lastCanvasB64 = r.json.screenshot_b64;
    }
  } else {
    document.getElementById('bench_exec_out').textContent = r.text;
  }
  setStatus('executor bench done');
}

function benchExecGood(){
  const raw = 'NARRATIVE:\nDemo good.\n\nACTIONS:\nleft_click(200, 300)\ntype("HELLO")\nright_click(400, 300)\ndrag(100, 700, 900, 700)\n';
  benchExec(raw, false);
}

function benchExecBad(){
  const raw = 'No headers here\nclick(x=500,y=200)\ntype(text="BAD but still parsed")\n';
  benchExec(raw, false);
}

function benchExecReset(){
  benchExec('NARRATIVE:\nreset\n\nACTIONS:\nscreenshot()\n', true);
}

async function launchMain(){
  try{ await fetch('/launch_main', {method:'POST'}); } catch(e){}
}

function openUpstream(){
  window.open('http://__UP_HOST__:__UP_PORT__', '_blank');
}

const es = new EventSource('/events');
es.addEventListener('incoming_request', (ev)=>{
  const d = JSON.parse(ev.data);
  document.getElementById('turn').textContent = String(d.turn);
  document.getElementById('hash').textContent = d.story_hash;
  document.getElementById('story1').textContent = d.story1 || '';
  document.getElementById('story2').value = d.story2 || '';
  document.getElementById('req_view').value = d.request_summary || '';
  document.getElementById('req_raw').value = d.request_stripped || '';
  lastReqStr = d.request_stripped || '';
  setCanvasFromStripped(lastReqStr);
  setStatus('request received');
});

es.addEventListener('incoming_response', (ev)=>{
  const d = JSON.parse(ev.data);
  document.getElementById('assistant').value = d.assistant || '';
  document.getElementById('resp_raw').value = d.raw_response || '';
  setStatus('response received');
});

es.addEventListener('verify_failed', (ev)=>{
  setStatus('SST verification failed');
});
</script>
</body>
</html>"""
    return tpl.replace("__UP_HOST__", str(UP_HOST)).replace("__UP_PORT__", str(UP_PORT))


# ------------------------------
# Launcher
# ------------------------------

def _start_main_process() -> None:
    try:
        subprocess.Popen([sys.executable, str(MAIN_PY)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def serve() -> None:
    httpd = HTTPServer((HOST, PORT), Handler)
    try:
        webbrowser.open(f"http://localhost:{PORT}/")
    except Exception:
        pass
    httpd.serve_forever()


if __name__ == "__main__":
    serve()
