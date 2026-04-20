#!/usr/bin/env python3
"""FunASR HTTP Bridge - wraps WebSocket on port 10095 as HTTP POST /transcribe"""
import json, time, threading, tempfile, os, subprocess, argparse
from http.server import HTTPServer, BaseHTTPRequestHandler
import websocket

FUNASR_WS = os.getenv("FUNASR_WS", "ws://localhost:10095")
IDLE_TIMEOUT = 5.0

def transcribe_audio(audio_path):
    wav_path = audio_path + "_16k.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", "-f", "wav", wav_path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True
    )
    import wave
    with wave.open(wav_path, "rb") as wf:
        pcm = wf.readframes(wf.getnframes())
        sr, sw, ch = wf.getframerate(), wf.getsampwidth(), wf.getnchannels()

    final_text = []
    done = threading.Event()
    err = [None]
    last_msg_time = [0.0]
    audio_sent = [False]

    def on_message(ws, msg):
        if isinstance(msg, bytes): return
        try:
            d = json.loads(msg)
            if d.get("mode") == "2pass-offline" and d.get("text"):
                final_text.append(d["text"])
                last_msg_time[0] = time.time()
        except Exception: pass

    def on_error(ws, e): err[0] = e; done.set()
    def on_close(ws, *a): done.set()

    def on_open(ws):
        ws.send(json.dumps({
            "mode": "2pass", "chunk_size": [5,10,5], "chunk_interval": 10,
            "audio_fs": sr, "wav_name": "audio", "is_speaking": True,
            "hotwords": "", "itn": True,
        }))
        chunk = int(sr * sw * ch * 0.2)
        for i in range(0, len(pcm), chunk):
            ws.send(pcm[i:i+chunk], websocket.ABNF.OPCODE_BINARY)
            time.sleep(0.02)
        ws.send(json.dumps({"is_speaking": False}))
        audio_sent[0] = True
        last_msg_time[0] = time.time()

        def _wait_idle():
            while not done.is_set():
                time.sleep(0.5)
                if audio_sent[0] and (time.time() - last_msg_time[0]) >= IDLE_TIMEOUT:
                    try: ws.close()
                    except Exception: pass
                    break
        threading.Thread(target=_wait_idle, daemon=True).start()

    t = threading.Thread(target=lambda: websocket.WebSocketApp(
        FUNASR_WS, on_open=on_open, on_message=on_message,
        on_error=on_error, on_close=on_close
    ).run_forever(ping_interval=0), daemon=True)
    t.start()
    done.wait(timeout=600)
    try: os.remove(wav_path)
    except Exception: pass
    if err[0]: raise RuntimeError(str(err[0]))
    return " ".join(final_text)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): print(f"[bridge] {fmt%args}", flush=True)

    def do_GET(self):
        if self.path == "/health": self._json(200, {"status": "ok"})
        else: self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path not in ("/transcribe", "/inference"):
            self._json(404, {"error": "not found"}); return
        import cgi
        ct, pd = cgi.parse_header(self.headers.get("Content-Type",""))
        pd["boundary"] = pd["boundary"].encode()
        fields = cgi.parse_multipart(self.rfile, pd)
        data = fields.get("file",[b""])[0]
        with tempfile.NamedTemporaryFile(suffix=".audio", delete=False) as f:
            f.write(data); path = f.name
        try:
            text = transcribe_audio(path)
            self._json(200, {"text": text})
        except Exception as e:
            self._json(500, {"error": str(e)})
        finally:
            try: os.remove(path)
            except Exception: pass

    def _json(self, code, obj):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8094)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    server = HTTPServer((args.host, args.port), Handler)
    print(f"[bridge] Listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()

if __name__ == "__main__":
    main()
