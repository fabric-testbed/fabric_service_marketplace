"""
The picture on a service's card. Its owner picks one in the form; the browser makes
it smaller and sends it as a data: URL. Here it is decoded, checked and encoded
again as WebP, so what the portal serves is always a plain picture it made itself
(nothing else that was in the file is kept).
"""
import base64
import binascii
import hashlib
import io
import re

from PIL import Image, UnidentifiedImageError

# The browser sends at most 1280 x 720 (the nginx in front allows 1 MB per request)
MAX_DATA_URL_LENGTH = 900_000
MAX_SOURCE_PIXELS = 4096 * 4096
MAX_SIZE = (1280, 720)
FORMATS = {'PNG', 'JPEG', 'WEBP', 'GIF'}
DATA_URL_RE = re.compile(r'^data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$')


class ImageError(ValueError):
    pass


def from_data_url(value):
    """(webp bytes, short hash) of the picture in a data: URL, or ImageError."""
    if not isinstance(value, str) or len(value) > MAX_DATA_URL_LENGTH:
        raise ImageError("The picture is too large: choose one under about 600 KB.")
    match = DATA_URL_RE.match(value)
    if not match:
        raise ImageError("The picture must be a PNG, JPEG, WebP or GIF image.")
    try:
        raw = base64.b64decode(match.group(2), validate=False)
    except (binascii.Error, ValueError):
        raise ImageError("The picture could not be read.")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in FORMATS:
                raise ImageError("The picture must be a PNG, JPEG, WebP or GIF image.")
            if img.width * img.height > MAX_SOURCE_PIXELS:
                raise ImageError("The picture is too large: choose one of at most 4096 x 4096 pixels.")
            img.load()
            img = img.convert('RGBA' if 'A' in img.getbands() or img.mode == 'P' else 'RGB')
            img.thumbnail(MAX_SIZE)
            out = io.BytesIO()
            img.save(out, 'WEBP', quality=85, method=4)
    except ImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise ImageError("The picture could not be read.")
    data = out.getvalue()
    return data, hashlib.sha256(data).hexdigest()[:12]
