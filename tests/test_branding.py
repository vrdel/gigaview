import importlib.resources
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest
from unittest.mock import patch

import gigaview
from gigaview import GigaviewApp
from gigaview.cli import build_parser
from gigaview.cli_view import main as view_main
from gigaview.models import ViewerOptions
from gigaview.sdl_viewer import APP_ID


class BrandingTests(unittest.TestCase):
    def test_package_commands_and_window_identity_use_gigaview(self):
        root = Path(__file__).resolve().parent.parent
        metadata = tomllib.loads((root / "pyproject.toml").read_text())
        self.assertEqual(metadata["project"]["name"], "gigaview")
        self.assertEqual(set(metadata["project"]["scripts"]), {
            "gigaview", "gigaview-view", "gigaview-prepare", "gigaview-clean",
        })
        self.assertTrue(all(value.startswith("gigaview.") for value in metadata["project"]["scripts"].values()))
        self.assertEqual(gigaview.__all__, ["GigaviewApp"])
        self.assertEqual(GigaviewApp.__module__, "gigaview.app")
        self.assertEqual(APP_ID, b"gigaview")
        self.assertEqual(ViewerOptions(database=Path("/tmp/unused-branding")).title, "gigaview")

    def test_cli_defaults_use_new_cache_and_title(self):
        args = build_parser().parse_args(["view"])
        self.assertEqual(Path(args.database), Path.home() / ".gigaview")
        with (
            patch.object(sys, "argv", ["gigaview-view"]),
            patch.object(GigaviewApp, "view", autospec=True) as view,
        ):
            self.assertEqual(view_main(), 0)
        options = view.call_args.args[0].options
        self.assertEqual(options.database, Path.home() / ".gigaview")
        self.assertEqual(options.title, "gigaview")

    def test_bundled_preparer_help_is_rebranded(self):
        resource = importlib.resources.files("gigaview").joinpath("bin", "gigaview-prepare")
        with importlib.resources.as_file(resource) as binary:
            result = subprocess.run([str(binary), "--help"], capture_output=True, text=True, check=True)
        self.assertIn("Prepare Gigaview cache tiles", result.stdout)
        self.assertIn("Usage: gigaview-prepare", result.stdout)
        self.assertNotIn("galapix", result.stdout.lower())
