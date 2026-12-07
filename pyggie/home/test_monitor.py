"""Tests for the resource monitor's parsing and authenticated endpoint."""
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from . import monitor


class MonitorModelPlacementTests(SimpleTestCase):
    @mock.patch("home.monitor.requests.get")
    def test_ollama_memory_split_is_reported(self, get):
        response = get.return_value
        response.json.return_value = {"models": [{
            "name": "qwen:7b", "size": 7_000, "size_vram": 5_000,
        }]}
        response.raise_for_status.return_value = None

        models, available = monitor._model_metrics()

        self.assertTrue(available)
        self.assertEqual(models[0]["size_vram"], 5_000)
        self.assertEqual(models[0]["size_cpu"], 2_000)
        self.assertEqual(models[0]["gpu_percent"], 71.4)

    @mock.patch("home.monitor.requests.get", side_effect=monitor.requests.ConnectionError)
    def test_ollama_failure_is_non_fatal(self, _get):
        models, available = monitor._model_metrics()
        self.assertEqual(models, [])
        self.assertFalse(available)


class MonitorEndpointTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("monitor-user", password="pw")

    @mock.patch("home.monitor.get_metrics", return_value={"cpu": {"percent": 12}})
    def test_authenticated_endpoint_returns_metrics(self, get_metrics):
        self.client.force_login(self.user)
        response = self.client.get("/monitor/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["cpu"]["percent"], 12)
        get_metrics.assert_called_once_with()

    def test_endpoint_requires_login(self):
        response = self.client.get("/monitor/")
        self.assertEqual(response.status_code, 302)
