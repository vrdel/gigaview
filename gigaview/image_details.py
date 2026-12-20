"""Read image details without decoding or scaling the image's pixels."""

from __future__ import annotations

from datetime import datetime
import math
import mimetypes
import os
from pathlib import Path
import stat

from PIL import Image as PILImage


def _size_text(size: int) -> str:
    amount = float(size)
    unit = 'bytes'
    for unit in ('bytes', 'KiB', 'MiB', 'GiB', 'TiB'):
        if amount < 1024 or unit == 'TiB':
            break
        amount /= 1024
    return f'{amount:.2f} {unit} ({size:,} bytes)' if unit != 'bytes' else f'{size:,} bytes'


def _timestamp(value: float) -> str:
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(sep=' ', timespec='seconds')
    except (ValueError, OverflowError, OSError):
        return 'unavailable'


def describe_image(
    source: str,
    *,
    cached_size: tuple[int, int] | None = None,
    cached_format: str | None = None,
) -> tuple[str, ...]:
    path = Path(os.path.abspath(Path(source).expanduser()))
    lines = [f'Filename: {path.name}', f'Full path: {path}']
    try:
        link_stat = path.lstat()
    except OSError as error:
        lines.append(f'File status: unavailable ({error.strerror or error})')
    else:
        is_link = stat.S_ISLNK(link_stat.st_mode)
        lines.append(f'Symbolic link: {"yes" if is_link else "no"}')
        if is_link:
            try:
                lines.append(f'Link target: {os.readlink(path)}')
            except OSError as error:
                lines.append(f'Link target: unavailable ({error.strerror or error})')
            lines.append(f'Link size: {_size_text(link_stat.st_size)}')
    try:
        resolved = path.resolve(strict=True)
        if resolved != path:
            lines.append(f'Resolved path: {resolved}')
    except FileNotFoundError:
        try:
            resolved = path.resolve(strict=False)
            if resolved != path:
                lines.extend((f'Resolved path: {resolved}', 'Resolved target: missing'))
        except (OSError, RuntimeError) as error:
            lines.append(f'Resolved path: unavailable ({error})')
    except (OSError, RuntimeError) as error:
        lines.append(f'Resolved path: unavailable ({error})')
    try:
        file_stat = path.stat()
    except OSError as error:
        lines.append(f'File data: unavailable ({error.strerror or error})')
    else:
        lines.extend((
            f'File size: {_size_text(file_stat.st_size)}',
            f'Modified: {_timestamp(file_stat.st_mtime)}',
            f'Metadata changed: {_timestamp(file_stat.st_ctime)}',
            f'Permissions: {stat.filemode(file_stat.st_mode)}',
        ))
        if hasattr(file_stat, 'st_birthtime'):
            lines.append(f'Created: {_timestamp(file_stat.st_birthtime)}')
    try:
        # Image.open reads format headers lazily. Do not call load(), resize(),
        # getdata(), or scan frames: selected images may have hundreds of MP.
        with PILImage.open(path) as image:
            width, height = image.size
            file_format = image.format or 'unknown'
            mime = image.get_format_mimetype() or mimetypes.guess_type(str(path))[0]
            lines.append(f'File type: {file_format}' + (f' ({mime})' if mime else ''))
            lines.extend(_resolution_lines(width, height))
            lines.append(f'Color mode: {image.mode}')
            lines.append(f'Channels: {", ".join(image.getbands())}')
            dpi = image.info.get('dpi')
            if isinstance(dpi, (tuple, list)) and len(dpi) >= 2:
                if all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in dpi[:2]):
                    lines.append(f'DPI: {dpi[0]:.2f} x {dpi[1]:.2f}')
    except (OSError, ValueError, SyntaxError) as error:
        lines.append(f'Image metadata: unavailable ({error})')
        if cached_format:
            lines.append(f'File type: {cached_format.upper()} (cached metadata)')
        if cached_size is not None:
            lines.extend(_resolution_lines(*cached_size, cached=True))
    if path.suffix:
        lines.append(f'Extension: {path.suffix}')
    return tuple(lines)


def _resolution_lines(width: int, height: int, *, cached: bool = False) -> tuple[str, ...]:
    suffix = ' (cached metadata)' if cached else ''
    divisor = math.gcd(width, height) or 1
    lines = [f'Resolution: {width:,} x {height:,} pixels{suffix}',
             f'Pixels: {width * height:,} ({width * height / 1_000_000:.2f} MP){suffix}']
    if width > 0 and height > 0:
        lines.append(f'Aspect ratio: {width // divisor}:{height // divisor} ({width / height:.4f}){suffix}')
    return tuple(lines)
