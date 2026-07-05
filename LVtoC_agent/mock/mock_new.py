from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
import json

SERIAL = "07E1311_OB1E165807A9E773A2_CDCA_4D9B_A0F9_03384C72B44E"

class Handler(BaseHTTPRequestHandler):

    def log_message(self, *args):
        pass

    def do_GET(self):

        parsed = urlparse(self.path)
        path = parsed.path
        q = parse_qs(parsed.query)

        print()
        print("GET", path)
        print(q)

        computer = q.get("computer", [""])[0]
        product  = q.get("product", [""])[0]

        # 如果想完全忽略 serial，可以删掉下面两行
        if computer != SERIAL:
            print("serial mismatch:", computer)

        # -------------------------
        # 查询状态
        # -------------------------
        if path.endswith("/getProductLicenseState2"):

            body = {
                "validityData":9999,
                "licenseState":1
            }

        # -------------------------
        # 临时激活
        # -------------------------
        elif path.endswith("/activatetemp"):

            body = {
                "days":9999,
                "result":True
            }

        # -------------------------
        # 永久激活
        # -------------------------
        elif path.endswith("/activateper"):

            body = {
                "days":9999,
                "exe":0,
                "result":True,
                "permanent":True
            }

        else:
            self.send_response(404)
            self.end_headers()
            return

        data = json.dumps(body).encode()

        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

print("Listening :8080")
HTTPServer(("0.0.0.0",8080),Handler).serve_forever()