import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from bot import APIError, Client, DEFAULT
from vkid import route_token, save_private_json, VKIDError


def config():
    value = copy.deepcopy(DEFAULT)
    value["vk_token"] = "public-service"
    value["routes"][1].update(vk_token="old-access", vk_token_expires_at=1050,
        vkid={"client_id": "123", "redirect_uri": "http://localhost",
              "device_id": "device", "refresh_token": "old-refresh"})
    return value


def refresh(url, params, **kwargs):
    return {"access_token": "new-access", "refresh_token": "new-refresh",
            "expires_in": 3600, "state": params["state"]}


@patch("vkid.time.time", return_value=1000)
class Tests(unittest.TestCase):
    def test_rotation_persisted_and_shared_between_stale_clients(self, clock):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            a = config()
            b = copy.deepcopy(a)
            save_private_json(path, a)
            request = Mock(side_effect=refresh)
            self.assertEqual(route_token(a["routes"][1], path, request), "new-access")
            self.assertEqual(route_token(b["routes"][1], path, request), "new-access")
            self.assertEqual(request.call_count, 1)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["routes"][1]["vkid"]["refresh_token"], "new-refresh")
            self.assertEqual(saved["routes"][1]["vk_token_expires_at"], 4600)
            self.assertEqual(saved["vk_token"], "public-service")
            restarted = json.loads(path.read_text(encoding="utf-8"))
            route_token(restarted["routes"][1], path, request)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(list(path.parent.glob("*.pending")), [])

    def test_invalid_refresh_does_not_replace_configuration(self, clock):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            value = config()
            save_private_json(path, value)
            original = path.read_bytes()
            for response in ({"error": "invalid_grant"},
                             {"access_token": "x", "refresh_token": "y", "state": "wrong", "expires_in": 3600}):
                with self.assertRaises(VKIDError):
                    route_token(value["routes"][1], path, Mock(return_value=response))
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(value["routes"][1]["vk_token"], "old-access")

    def test_network_failure_preserves_refresh_token(self, clock):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            value = config()
            save_private_json(path, value)
            with self.assertRaises(APIError):
                route_token(value["routes"][1], path, Mock(side_effect=APIError("network")))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["routes"][1]["vkid"]["refresh_token"], "old-refresh")

    @patch("bot.request")
    def test_wall_request_uses_rotated_token_and_vk_transport(self, request, clock):
        def api(url, data, **kwargs):
            if "oauth2/auth" in url:
                return refresh(url, data)
            self.assertEqual(data["access_token"], "new-access")
            self.assertNotIn("_route", data)
            return {"response": {"items": []}}
        request.side_effect = api
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            value = config()
            value["vk_source_ip"] = "127.0.0.2"
            save_private_json(path, value)
            client = Client(value, path)
            client.vk("wall.get", domain="club193334120", _route=value["routes"][1])
            self.assertEqual(request.call_count, 2)
            self.assertTrue(all(call.kwargs["opener"] is client.vk_opener for call in request.call_args_list))


if __name__ == "__main__":
    unittest.main()
