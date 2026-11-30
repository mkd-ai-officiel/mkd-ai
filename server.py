import os, json, urllib.request, urllib.error, base64
from http.server import BaseHTTPRequestHandler, HTTPServer
KEY = os.environ.get('GEMINI_API_KEY', '')
CHAT_MODELS = ['gemini-2.5-flash', 'gemini-3.8-flash']
VIDEO_MODEL = 'gemini-omni-1.2-flash'
class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_OPTIONS(self):
        self._send(200, {})
    def do_GET(self):
        self._send(200, {'ok': True, 'service': 'MK-D AI API', 'video_model': VIDEO_MODEL})
    def do_POST(self):
        if self.path == '/api/chat':
            self._chat()
            return
        if self.path == '/api/video':
            self._video()
            return
        self._send(404, {'error': 'not found'})
    def _read_json(self):
        try:
            ln = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(ln).decode('utf-8') if ln else '{}'
            return json.loads(raw or '{}')
        except Exception:
            return {}
    def _chat(self):
        body = self._read_json()
        msg = body.get('message', '') or 'Bonjour'
        if not KEY:
            self._send(200, {'error': 'Pas de GEMINI_API_KEY sur Render'})
            return
        last = ''
        for MODEL in CHAT_MODELS:
            url = 'https://generativelanguage.googleapis.com/v1beta/models/' + MODEL + ':generateContent?key=' + KEY
            payload = json.dumps({'contents': [{'parts': [{'text': 'Tu es MK-D AI, assistant simple, utile, en francais. Reponds court et clair. Question: ' + msg}]}]}).encode('utf-8')
            req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    j = json.loads(r.read().decode('utf-8'))
                    txt = j['candidates'][0]['content']['parts'][0]['text']
                    self._send(200, {'reply': txt + ' [' + MODEL + ']'})
                    return
            except Exception as e:
                last = str(e)
                continue
        self._send(200, {'error': last or 'Chat indisponible'})
    def _video(self):
        body = self._read_json()
        prompt = body.get('prompt', '') or body.get('message', '') or 'Video comique'
        image_b64 = body.get('image', '') or body.get('photo', '') or ''
        aspect = body.get('aspect_ratio', '9:16')
        resol = body.get('resolution', '720p')
        if not KEY:
            self._send(200, {'error': 'Pas de GEMINI_API_KEY sur Render'})
            return
        url = 'https://generativelanguage.googleapis.com/v1beta/interactions?key=' + KEY
        if image_b64:
            if ',' in image_b64 and len(image_b64) < 2000000:
                image_b64 = image_b64.split(',', 1)[1]
            inp = [
                {'type': 'image', 'data': image_b64, 'mime_type': 'image/jpeg'},
                {'type': 'text', 'text': prompt}
            ]
        else:
            inp = prompt
        payload = json.dumps({
            'model': VIDEO_MODEL,
            'input': inp,
            'response_format': {'type': 'video', 'aspect_ratio': aspect, 'resolution': resol}
        }).encode('utf-8')
        req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                j = json.loads(r.read().decode('utf-8'))
                out = j.get('output_video', {}) or {}
                data = out.get('data', '')
                uri = out.get('uri', '')
                vid_id = j.get('id', '')
                if data:
                    self._send(200, {'video_base64': data, 'model': VIDEO_MODEL, 'interaction_id': vid_id, 'format': 'mp4'})
                    return
                if uri:
                    self._send(200, {'video_uri': uri, 'model': VIDEO_MODEL, 'interaction_id': vid_id, 'note': 'Video trop grande pour base64, telecharge via uri avec ta cle'})
                    return
                self._send(200, {'error': 'Pas de video dans la reponse: ' + json.dumps(j)[:500]})
        except urllib.error.HTTPError as e:
            try:
                det = e.read().decode('utf-8')[:800]
            except Exception:
                det = ''
            self._send(200, {'error': 'HTTP ' + str(e.code) + ' ' + VIDEO_MODEL + ' : ' + det})
        except Exception as e:
            self._send(200, {'error': str(e)})
    def log_message(self, *a):
        pass
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    HTTPServer(('0.0.0.0', port), H).serve_forever()
