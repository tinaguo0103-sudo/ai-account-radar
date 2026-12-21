import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import publish_website_projection as projection
import source_command_bridge as bridge
import website_publisher_client as publisher


CLIENTS = (
    (bridge.request_json, bridge.BridgeError, {"bearer": "app", "sites_bypass_bearer": "sites"}),
    (projection.request_json, projection.ProjectionError, {"app_bearer": "app", "sites_bearer": "sites"}),
)


class WebsiteTransportTest(unittest.TestCase):
    def test_remote_http_rejected_at_config_and_before_any_network_io(self):
        url = "http://localhost.example.invalid"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SOURCE_BRIDGE_URL": url}):
            config = Path(tmp) / "publisher.json"
            config.write_text(json.dumps({"website_url": url, "authority_identity": "test", "app_bearer": "app"}))
            os.environ["WEBSITE_PUBLISHER_CONFIG"] = str(config)
            with self.assertRaisesRegex(bridge.BridgeError, "website_https_required"):
                bridge.run_once()
            with self.assertRaisesRegex(projection.ProjectionError, "website_https_required"):
                publisher.load_config()
        with patch("urllib.request.OpenerDirector.open") as send:
            for request, error, auth in CLIENTS:
                for target in (url, "http://127.0.0.2", "http://[::2]", "http://example.invalid@localhost"):
                    with self.subTest(client=request.__module__, target=target), self.assertRaises(error):
                        request("POST", target, payload={}, **auth)
            send.assert_not_called()

    def test_https_and_only_exact_http_loopback_hosts_allowed(self):
        with patch.dict(os.environ, {}):
            for target in ("https://qa.invalid", "http://127.0.0.1:4191", "http://localhost", "http://[::1]:4191"):
                os.environ["SOURCE_BRIDGE_URL"] = target
                self.assertEqual(bridge.endpoint("SOURCE_BRIDGE_URL", loopback=False), target)
            os.environ["SOURCE_CONTROL_URL"] = "https://qa.invalid"
            with self.assertRaisesRegex(bridge.BridgeError, "source_control_endpoint_not_loopback"):
                bridge.endpoint("SOURCE_CONTROL_URL", loopback=True)

    def test_both_bearers_reach_only_the_configured_endpoint(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization"), self.headers.get("OAI-Sites-Authorization")))
                self.send_response(302 if self.path == "/api" else 200)
                self.send_header("Location", "/redirected")
                self.end_headers()

            def log_message(self, *_args):
                return

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for request, error, auth in CLIENTS:
                    with self.assertRaisesRegex(error, "http_302"):
                        request("GET", f"http://127.0.0.1:{server.server_port}/api", **auth)
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(received, [("/api", "Bearer app", "Bearer sites")] * 2)
