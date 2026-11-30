import os, json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")

class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS, GET")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_OPTIONS(self):
        self._send(200, {"ok": True})
    def do_GET(self):
        self._send(200, {"ok": True, "service": "MK-D AI API"})
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode() if length else "{}"
            j = json.loads(body)
            msg = j.get("message", "")
            if not msg:
                self._send(400, {"error": "message vide"})
                return
            if not GEMINI_KEY:
                self._send(500, {"error": "Pas de GEMINI_API_KEY sur Render"})
                return
            url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key=" + GEMINI_KEY
            payload = {"contents": [{"parts": [{"text": "Tu es MK-D AI, assistant IA en francais, simple, utile, tu aides a creer des videos, clips, influenceurs, publicites. Question: " + msg}]}]}
            req = Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=30) as r:
                res = json.loads(r.read().decode())
            text = res["candidates"][0]["content"]["parts"][0]["text"]
            self._send(200, {"reply": text})
        except Exception as e:
            self._send(500, {"error": str(e)})
    def log_message(self, *a):
        pass

PORT = int(os.environ.get("PORT", "10000"))
HTTPServer(("0.0.0.0", PORT), H).serve_forever()
