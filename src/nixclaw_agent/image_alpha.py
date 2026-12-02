"""Alpha-channel helpers shared by the image tools and the LLM image path.

The chat model can't see alpha: the backend drops the channel without
compositing, so transparent pixels show whatever RGB happens to be stored
underneath them. Images are therefore flattened onto white before they are
sent, and the caller tells the model in text that the file is transparent.
"""

from typing import Any, Optional


def _alpha_channel(im: Any) -> Optional[Any]:
    """The image's alpha band as an "L" image, or None if it has none.

    Covers RGBA/LA/PA and palette or RGB/L images with a tRNS transparency
    entry (converted to RGBA/LA first)."""
    if im.mode in ("RGBA", "LA", "PA"):
        return im.getchannel("A")
    if "transparency" in im.info and im.mode in ("P", "RGB", "L", "1", "I", "I;16"):
        return im.convert("RGBA").getchannel("A")
    return None


def alpha_transparent_fraction(im: Any) -> float:
    """Fraction of pixels with alpha < 255; 0.0 for images without alpha."""
    alpha = _alpha_channel(im)
    if alpha is None:
        return 0.0
    hist = alpha.histogram()
    total = sum(hist)
    return sum(hist[:255]) / total if total else 0.0


def flatten_on_white(im: Any) -> tuple[Any, float]:
    """Return (RGB image, transparent fraction).

    Images with transparent pixels are composited onto white via the alpha
    mask (never `convert("RGB")`, which would expose the hidden RGB values
    under transparent pixels). Fully opaque or alpha-less images are
    returned as-is with fraction 0.0 (callers convert mode if they need to).
    """
    from PIL import Image

    alpha = _alpha_channel(im)
    if alpha is None:
        return im, 0.0
    hist = alpha.histogram()
    total = sum(hist)
    fraction = sum(hist[:255]) / total if total else 0.0
    if fraction == 0.0:
        return im, 0.0
    rgba = im.convert("RGBA")
    bg = Image.new("RGB", rgba.size, (255, 255, 255))
    bg.paste(rgba, mask=alpha)
    return bg, fraction
