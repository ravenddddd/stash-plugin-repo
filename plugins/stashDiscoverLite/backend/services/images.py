"""Downloading cover and performer images into the plugin's own asset folder.

The backend fetches them so the request leaves from the Stash host (and
therefore uses that host's network and proxy), and so the browser never asks
the box CDN directly. The ledger that decides what to keep is `store/images`.
"""

import os

from ..core import version

IMAGE_MAX_BYTES = 16 * 1024 * 1024
IMAGE_TIMEOUT_S = 15
IMAGE_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    # Some CDNs answer the bare subtype (`png`) rather than `image/png`.
    "jpeg": "jpg",
    "jpg": "jpg",
    "png": "png",
    "webp": "webp",
    "gif": "gif",
    "avif": "avif",
    # Site icons: some boxes serve them as favicons, not as png/webp. The
    # category requests take the file as it comes; a browser renders `.ico`
    # in an `<img>` fine.
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
    "image/svg+xml": "svg",
    "image/avif": "avif",
}


def asset_root(plugin_dir):
    """assets/ inside the plugin directory, with the cache folder present."""
    root = os.path.join(plugin_dir, "assets")
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)
    return root


def _image_headers(extra=None):
    """The plugin's own user agent, plus the rule's headers for its hosts.

    The cache asks `scrapers.image_headers` for the URL's rule: data18's image
    CDN refuses a hotlink without a data18 Referer. Everything else takes the
    plugin's own user agent and nothing more.
    """
    headers = {"User-Agent": version.user_agent(), "Accept": "image/*"}
    headers.update(extra or {})
    return headers


def image_fetch(url, headers=None, max_bytes=IMAGE_MAX_BYTES):
    """Download one image; kept separate so tests can replace it.

    The shot pool passes its own cap; a full-size still and a cover are
    allowed 16 MiB each, so the two pools agree on what one file may cost.
    """
    # The catalog imports this module for its path helpers; urllib (and the
    # http/email stack behind it) is not paid for unless an image is fetched.
    import urllib.request

    request = urllib.request.Request(url, headers=_image_headers(headers))
    with urllib.request.urlopen(request, timeout=IMAGE_TIMEOUT_S) as response:
        content_type = (response.headers.get("Content-Type") or "")
        content_type = content_type.split(";")[0].strip().lower()
        ext = IMAGE_EXT.get(content_type)
        if not ext:
            raise ValueError("unsupported image type: {}".format(content_type))
        data = response.read(max_bytes + 1)
    if not data:
        raise ValueError("empty image")
    if len(data) > max_bytes:
        raise ValueError("image too large")
    return data, content_type, ext
