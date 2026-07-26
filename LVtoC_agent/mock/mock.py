from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        print(">>> GET <<<", self.path)

        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        product = params.get("product", [""])[0]
        computer = params.get("computer", [""])[0]

        print("product:", product)
        print("computer:", computer)

        # ⭐接口1：状态查询
        if path.startswith("/aivision/license/getProductLicenseState2"):
            response = b'{"validityData":9999,"licenseState":1}'

        # ⭐接口2：注册（关键！）
        elif path.startswith("/aivision/license/rigister"):
            response = b'{"result":0}'

        else:
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

server = HTTPServer(("127.0.0.1", 8080), Handler)
server.serve_forever()