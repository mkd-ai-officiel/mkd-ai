import os, json, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
KEY = os.environ.get('GEMINI_API_KEY', '')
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
        self._send(200, {'ok': True, 'service': 'MK-D AI API'})
    def do_POST(self):
        if self.path != '/api/chat':
            self._send(404, {'error': 'not found'})
            return
        try:
            ln = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(ln).decode('utf-8') or '{}')
            msg = body.get('message', '') or 'Bonjour'
        except Exception:
            msg = 'Bonjour'
        if not KEY:
            self._send(200, {'error': 'Pas de GEMINI_API_KEY sur Render'})
            return
        models = []
        for VER in ['v1beta', 'v1']:
            try:
                url_list = 'https://generativelanguage.googleapis.com/' + VER + '/models?key=' + KEY
                with urllib.request.urlopen(url_list, timeout=20) as r:
                    j = json.loads(r.read().decode('utf-8'))
                    for m in j.get('models', []):
                        name = m.get('name', '')
                        methods = m.get('supportedGenerationMethods', [])
                        if 'generateContent' in methods and name.startswith('models/'):
                            models.append((VER, name.replace('models/', '')))
                    if models:
                        break
            except Exception as e:
                continue
        if not models:
            self._send(200, {'error': 'Aucun modele trouve pour cette cle. Verifie que la cle est bien pour generateContent.'})
            return
        last_err = ''
        for VER, MODEL in models[:5]:
            url = 'https://generativelanguage.googleapis.com/' + VER + '/models/' + MODEL + ':generateContent?key=' + KEY
            payload = json.dumps({'contents': [{'parts': [{'text': 'Tu es MK-D AI, assistant simple, utile, en francais. Reponds court et clair. Question: ' + msg}]}]}).encode('utf-8')
            req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    j = json.loads(r.read().decode('utf-8'))
                    txt = ''
                    try:
                        txt = j['candidates'][0]['content']['parts'][0]['text']
                    except Exception:
                        txt = 'Je nai pas compris la reponse.'
                    self._send(200, {'reply': txt + ' [' + MODEL + ']'})
                    return
            except urllib.error.HTTPError as e:
                try:
                    det = e.read().decode('utf-8')[:250]
                except Exception:
                    det = ''
                last_err = 'HTTP ' + str(e.code) + ' ' + MODEL + ' : ' + det
                continue
            except Exception as e:
                last_err = str(e)
                continue
        self._send(200, {'error': last_err})
    def log_message(self, *a):
        pass
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    HTTPServer(('0.0.0.0', port), H).serve_forever()
