"""Recolor ASS subtitles for burning into HDR video.

ffmpeg writes the colors of subtitles into the video as they are. In HDR (PQ) video
the largest value means 10,000 nits, so white text would be painfully bright.
"""

import re

WHITE_NITS = 203 # what HDR video uses for white text and graphics (ITU-R BT.2408)

BT709_TO_BT2020 = (
    (0.6274, 0.3293, 0.0433),
    (0.0691, 0.9195, 0.0114),
    (0.0164, 0.0880, 0.8956),
)

# {\c&HBBGGRR&}, or \1c to \4c for a specific part of the text
OVERRIDE = re.compile(r"(\\[1-4]?c&H)([0-9A-Fa-f]{1,8})")


def _pq(nits: float) -> float:
    """The 0-1 signal that PQ video uses for a brightness (SMPTE ST 2084)."""
    y = (nits / 10_000) ** 0.1593017578125
    return ((0.8359375 + 18.8515625 * y) / (1 + 18.6875 * y)) ** 78.84375


def _recolor(color: int) -> int:
    """Convert an SDR color to the HDR one that looks the same. ASS stores these as
    0xAABBGGRR, and we leave the transparency alone."""
    linear = [((color >> shift & 0xFF) / 255) ** 2.2 for shift in (0, 8, 16)]
    result = color & 0xFF000000
    for shift, row in zip((0, 8, 16), BT709_TO_BT2020):
        light = sum(weight * value for weight, value in zip(row, linear))
        result |= round(_pq(light * WHITE_NITS) * 255) << shift
    return result


def _recolor_style(value: str) -> str:
    """Convert a color from a style, which is &HAABBGGRR or a decimal number in old files."""
    text = value.strip()
    is_hex = text.upper().startswith("&H")
    try:
        color = int(text[2:].rstrip("&"), 16) if is_hex else int(text)
    except ValueError:
        return value
    return f"&H{_recolor(color & 0xFFFFFFFF):08X}"


def recolor_ass(script: str) -> str:
    """Convert every color in an ASS or SSA script."""
    lines = []
    fields = []
    for line in script.splitlines():
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key == "ycbcr matrix":
            # Any other value has ffmpeg adjust the colors for SDR video
            line = "YCbCr Matrix: None"
        elif line.startswith("["):
            fields = []
        elif key == "format":
            fields = [field.strip().lower() for field in value.split(",")]
        elif key == "style":
            values = value.split(",")
            line = "Style:" + ",".join(_recolor_style(v) if field.endswith("colour") else v
                                       for field, v in zip(fields, values, strict=False))
        elif key == "dialogue":
            line = OVERRIDE.sub(lambda match: f"{match[1]}{_recolor(int(match[2], 16)):06X}", line)
        lines.append(line)
    return "\n".join(lines) + "\n"
