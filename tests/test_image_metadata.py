from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image as PILImage

from gigaview.app import GigaviewApp
from gigaview.image_details import describe_image
from gigaview.models import ViewerOptions


class ImageMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'photo  č.jpg'
        PILImage.new('RGB', (128, 64), 'red').save(self.path, dpi=(72, 72))
        self.alias = self.root / 'link.jpg'
        self.alias.symlink_to(self.path.name)

    def test_details_read_headers_only_and_report_file_and_symlink(self):
        with patch('PIL.ImageFile.ImageFile.load', side_effect=AssertionError('unexpected pixel decode')):
            lines = describe_image(str(self.alias))
        text = '\n'.join(lines)
        for expected in (f'Full path: {self.alias}', 'Symbolic link: yes',
                         f'Link target: {self.path.name}', f'Resolved path: {self.path}',
                         f'File size: {self.path.stat().st_size:,} bytes', 'Resolution: 128 x 64 pixels',
                         'Pixels: 8,192', 'Aspect ratio: 2:1', 'File type: JPEG (image/jpeg)',
                         'Color mode: RGB', 'Channels: R, G, B', 'DPI: 72.00 x 72.00',
                         'Modified:', 'Permissions:', 'Extension: .jpg'):
            self.assertIn(expected, text)


    def test_link_chain_parent_link_and_missing_file_are_reported(self):
        chain = self.root / 'chain.jpg'
        chain.symlink_to(self.alias.name)
        self.assertIn(f'Resolved path: {self.path}', '\n'.join(describe_image(str(chain))))
        parent = self.root / 'parent'
        parent.symlink_to(self.root, target_is_directory=True)
        text = '\n'.join(describe_image(str(parent / self.path.name)))
        self.assertIn('Symbolic link: no', text)
        self.assertIn(f'Resolved path: {self.path}', text)
        self.path.unlink()
        text = '\n'.join(describe_image(str(self.alias), cached_size=(128, 64), cached_format='jpg'))
        self.assertIn('Symbolic link: yes', text)
        self.assertIn('File data: unavailable', text)
        self.assertIn('Resolution: 128 x 64 pixels (cached metadata)', text)
        self.assertIn('File type: JPG (cached metadata)', text)


    def test_invalid_images_and_symlink_loops_do_not_break_panel(self):
        self.path.write_bytes(b'not an image')
        self.assertIn('Image metadata: unavailable', '\n'.join(describe_image(str(self.path))))
        loop = self.root / 'loop.jpg'
        loop.symlink_to(loop.name)
        text = '\n'.join(describe_image(str(loop)))
        self.assertIn('Resolved path: unavailable', text)
        self.assertIn('File data: unavailable', text)
        self.assertNotIn('Resolution:', text)


    def test_startup_preserves_symlink_for_details_without_changing_cache_url(self):
        for preview in (False, True):
            with self.subTest(preview=preview):
                options = ViewerOptions(database=self.root / 'startup-cache', temp_cache=preview, prepare_interval=0)
                with patch('gigaview.sdl_viewer.SDLViewer') as backend:
                    GigaviewApp(options).view([str(self.alias)])
                viewer = backend.call_args.args[0]
                self.assertTrue(viewer.workspace.images)
                for image in viewer.workspace.images:
                    self.assertEqual(image.url, str(self.path.resolve()))
                    self.assertEqual(image.source_path, str(self.alias))
                    image.selected = True
                self.assertIn(f'Full path: {self.alias}', describe_image(image.source_path or image.url))
                self.assertIn('Symbolic link: yes', describe_image(image.source_path or image.url))
