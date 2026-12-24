"""Shared PDF rasterization in displayed page coordinates."""
from math import sqrt

import pymupdf


PDF_RENDER_MAX_PIXELS = 4_000_000


def _bounded_pdf_scale(rect, scale):
    width, height = rect.width, rect.height
    target = min(scale, sqrt(PDF_RENDER_MAX_PIXELS / (width * height)))

    def pixels(candidate):
        # MuPDF rounds both transformed endpoints outwards, including the crop offset.
        bounds = (rect * pymupdf.Matrix(candidate, candidate)).irect
        return max(1, bounds.width) * max(1, bounds.height)

    if pixels(target) <= PDF_RENDER_MAX_PIXELS:
        return target
    low, high = 0.0, target
    for _ in range(48):
        middle = (low + high) / 2
        if pixels(middle) <= PDF_RENDER_MAX_PIXELS:
            low = middle
        else:
            high = middle
    return low


def bisect_crop(bounds):
    x, y, right, bottom = bounds
    if right - x >= bottom - y:
        mid = (x + right) / 2
        return [x, y, mid, bottom], [mid, y, right, bottom]
    mid = (y + bottom) / 2
    return [x, y, right, mid], [x, mid, right, bottom]


def pdf_crops(bounds):
    """Split only when a 1 px/pt view would be downsampled."""
    if _bounded_pdf_scale(pymupdf.Rect(bounds), 1) >= 1:
        yield bounds
    else:
        for half in bisect_crop(bounds):
            yield from pdf_crops(half)


def render_pdf_page(page, rect, scale):
    effective = _bounded_pdf_scale(rect, scale)
    matrix = pymupdf.Matrix(effective, effective)
    if (rect * matrix).irect.is_empty:
        raise ValueError("PDF view is smaller than a pixel")
    return page.get_pixmap(matrix=matrix, clip=rect, colorspace=pymupdf.csRGB), effective
