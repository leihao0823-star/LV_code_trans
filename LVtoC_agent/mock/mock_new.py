"""本地 License 激活 mock 服务。

拦截 getProductLicenseState2 / activatetemp / activateper，
始终返回「已授权」，便于无真实 NI 激活链路时调试 LabVIEW / StarSim。
监听 0.0.0.0:8080，按需把客户端请求代理到本机此端口。
"""

from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
import json

# 期望的 computer/serial；与真实激活请求中的 machine id 对齐时用于日志核对
SERIAL = "07E1311_OB1E165807A9E773A2_CDCA_4D9B_A0F9_03384C72B44E"


class Handler(BaseHTTPRequestHandler):
    """极简 JSON 应答；不校验签名，仅模拟成功态。"""

    def log_message(self, *args):
        # 关闭 BaseHTTPRequestHandler 默认 access log，避免刷屏
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        q = parse_qs(parsed.query)

        print()
        print("GET", path)
        print(q)

        computer = q.get("computer", [""])[0]
        product = q.get("product", [""])[0]

        # serial 不匹配仍继续放行，仅打印提示（开发机常与正式 SERIAL 不一致）
        if computer != SERIAL:
            print("serial mismatch:", computer)

        # -------------------------
        # 查询状态
        # -------------------------
        if path.endswith("/getProductLicenseState2"):
            body = {
                "validityData": 9999,
                "licenseState": 1,  # 1 = licensed
            }

        # -------------------------
        # 临时激活
        # -------------------------
        elif path.endswith("/activatetemp"):
            body = {
                "days": 9999,
                "result": True,
            }

        # -------------------------
        # 永久激活
        # -------------------------
        elif path.endswith("/activateper"):
            body = {
                "days": 9999,
                "exe": 0,
                "result": True,
                "permanent": True,
            }

        else:
            self.send_response(404)
            self.end_headers()
            return

        data = json.dumps(body).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


print("Listening :8080")
HTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
