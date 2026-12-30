
from hdr_subtitles import _recolor, recolor_ass


def test_colors_keep_their_hue():
    red, green = (_recolor(0x0000FF) >> shift & 0xFF for shift in (0, 8))
    assert red > green > 0 # BT.2020's red is more saturated, so it takes some green to match


def test_every_color_of_a_script():
    script = r"""[Script Info]
YCbCr Matrix: TV.709
[V4+ Styles]
Format: Name, Fontname, PrimaryColour, BackColour, Bold
Style: Default,Arial,&H00FFFFFF,&H80FFFFFF,0
Style: Old,Arial,16777215,&Hffffff&,0
[Events]
Format: Layer, Start, End, Style, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,{\c&HFFFFFF&\3c&H000000&\clip(0,0,1,1)}Hi, {\c}c&HFFFFFF
"""
    assert recolor_ass(script) == r"""[Script Info]
YCbCr Matrix: None
[V4+ Styles]
Format: Name, Fontname, PrimaryColour, BackColour, Bold
Style: Default,Arial,&H00949494,&H80949494,0
Style: Old,Arial,&H00949494,&H00949494,0
[Events]
Format: Layer, Start, End, Style, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,{\c&H949494&\3c&H000000&\clip(0,0,1,1)}Hi, {\c}c&HFFFFFF
"""
