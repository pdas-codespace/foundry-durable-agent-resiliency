import os
import sys
import types
import unittest
from unittest.mock import patch

from credit_review.settings import Settings


class SettingsTests(unittest.TestCase):
    def test_hosted_configuration_needs_no_scheduler(self):
        dotenv = types.ModuleType("dotenv")
        dotenv.load_dotenv = lambda: None
        environment = {
            "REGION_A": "eastus2", "FENCING_EPOCH_A": "1", "ADMIT_RUNS_A": "1",
            "FOUNDRY_PROJECT_ENDPOINT_A": "https://example.test/api/projects/p",
            "TOOLBOX_ENDPOINT_A": "https://example.test/api/projects/p/toolboxes/tools/mcp",
            "STORAGE_ENDPOINT_A": "https://storage.example.test",
            "COSMOS_ENDPOINT": "https://cosmos.example.test",
            "COSMOS_DATABASE": "creditreview", "COSMOS_CONTAINER": "runs", "CHAT_MODEL": "model",
        }
        with patch.dict(sys.modules, {"dotenv": dotenv}), patch.dict(os.environ, environment, clear=True):
            settings = Settings.load("a", hosted=True)
            self.assertEqual(settings.dts, "")
            self.assertEqual(settings.taskhub, "")
            with self.assertRaisesRegex(ValueError, "DURABLE_AGENTS_DEPLOYMENT_MODE"):
                Settings.load("a")


if __name__ == "__main__":
    unittest.main()
