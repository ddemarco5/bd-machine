"""Whole projects run through the real ffmpeg and MKVToolNix, on generated clips."""

import array
import os
import re
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pymediainfo import MediaInfo

import constants
import preflight
from errors import PipelineError
from project_loader import build_project_from_yaml
from ui import PlainUI

REPO = Path(__file__).parent.parent
SECONDS = 4

pytestmark = [
    pytest.mark.real_tools,
    pytest.mark.skipif(any(not preflight.shutil.which(tool) for tool in preflight.TOOLS),
                       reason="needs ffmpeg and MKVToolNix"),
]

FORCED_ASS = """\
[Script Info]
ScriptType: v4.00+
PlayResX: 640
PlayResY: 360
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,90,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,5,10,10,10,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:04.00,Default,,0,0,0,,FORCED
"""


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *map(str, args)], check=True, capture_output=True).stdout


def works(*args):
    try:
        ffmpeg("-f", "lavfi", "-i", "color=size=640x360", "-frames:v", "1", *args, "-f", "null", "-")
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    # A folder name with everything that needs escaping in an ffmpeg filter
    folder = tmp_path_factory.mktemp("clips") / "it's [a], b"
    folder.mkdir()
    (folder / "full.srt").write_text("1\n00:00:00,000 --> 00:00:03,000\nHello\n", encoding="utf-8")
    (folder / "forced.ass").write_text(FORCED_ASS, encoding="utf-8")
    tone = ["-f", "lavfi", "-i", f"sine=duration={SECONDS}"]
    ffmpeg("-f", "lavfi", "-i", f"color=black:size=640x360:rate=24:duration={SECONDS},noise=alls=30:allf=t", *tone,
           "-i", folder / "full.srt", "-i", folder / "forced.ass", "-map", 0, "-map", 1, "-map", 2, "-map", 3,
           "-metadata:s:a:0", "language=jpn", "-metadata:s:s:0", "language=fre",
           "-c:v", "libx264", "-c:a", "libmp3lame", "-c:s:0", "srt", "-c:s:1", "ass", folder / "sdr.mkv")
    for name, picture in (("hdr.mkv", "testsrc2"), ("black_hdr.mkv", "color=black")):
        ffmpeg("-f", "lavfi", "-i", f"{picture}{':' if '=' in picture else '='}size=640x360:rate=24:duration={SECONDS},format=yuv420p10le",
               *tone, "-c:v", "libx265", "-x265-params",
               "log-level=none:hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:max-cll=1000,400:"
               "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)",
               "-metadata:s:a:0", "language=ger", "-c:a", "flac", folder / name)
    ffmpeg(*tone, "-c:a", "ac3", folder / "separate.mka")
    return folder


def centre_brightness(video):
    """The brightest pixel around the middle of a frame, 0-255."""
    return max(ffmpeg("-ss", 2, "-i", video, "-frames:v", 1, "-vf", "crop=400:80,format=gray", "-f", "rawvideo", "-"))


# One finds its starting point by profiling, the other is given it
@pytest.mark.parametrize("profile, crf_hint", [("UBP_X700", None), ("BDP_S3700", 30.0)])
def test_whole_project(clips, profile, crf_hint):
    codec = getattr(constants, profile).video_codec
    if not works("-c:v", codec):
        pytest.skip(f"can't encode with {codec} here")
    if not works("-init_hw_device", "vulkan=vk0"):
        pytest.skip("needs vulkan")

    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: {profile}}}
files:
  - {{ep_num: 1, vid_src: "{(clips / 'sdr.mkv').as_posix()}", name: "Who: What?", hardsub_track: 1, sub_lang: pt-BR}}
  - {{ep_num: 2, vid_src: "{(clips / 'hdr.mkv').as_posix()}", aud_src: "{(clips / 'separate.mka').as_posix()}", source: 2, name: Second, hdr: false, aud_lang: en}}
  - {{vid_src: "{(clips / 'hdr.mkv').as_posix()}", name: Some Movie}}
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.TARGET_SIZE = 2_500_000
    preflight.run_preflight(proj)
    proj.process_project(crf_hint=crf_hint)

    assert proj.project_state is proj.state.DONE
    assert sum(f.stat().st_size for f in Path("out").iterdir()) <= proj.TARGET_SIZE
    first, second, third = (Path("out") / name for name in ("01 - Who_ What_.mkv", "02 - Second.mkv", "Some Movie.mkv"))

    # MP3 kept, forced subtitles burned in, full subtitles kept as a track
    info = MediaInfo.parse(first)
    assert info.audio_tracks[0].format == "MPEG Audio"
    assert [t.language for t in info.audio_tracks + info.text_tracks] == ["ja", "pt-BR"]
    assert centre_brightness(first) > 200 > centre_brightness(clips / "sdr.mkv")

    # HDR made SDR, audio from the separate file, no subtitles
    info = MediaInfo.parse(second)
    assert info.video_tracks[0].transfer_characteristics == "BT.709"
    assert info.video_tracks[0].hdr_format is None
    assert (info.audio_tracks[0].format, info.audio_tracks[0].language) == ("AC-3", "en")
    assert info.text_tracks == []

    # The player can't take FLAC, and its profile decides on the HDR
    info = MediaInfo.parse(third)
    assert (info.audio_tracks[0].format, info.audio_tracks[0].language) == ("AAC", "de")
    video = info.video_tracks[0]
    assert (video.hdr_format, video.transfer_characteristics) == (("SMPTE ST 2086", "PQ") if profile == "UBP_X700" else (None, "BT.709"))

    assert list(Path("work").iterdir()) == []

    # Loading it again has nothing left to do
    assert build_project_from_yaml("show.yaml", ui_manager=PlainUI()).project_state is proj.state.DONE


@pytest.mark.parametrize("name, order", [("vsa.mkv", "vsa"), ("asv.mp4", "asv"), ("av.ts", "av")])
def test_muxing_finds_tracks_in_any_order(clips, name, order):
    inputs = {"v": ("0:v", "libx264"), "a": ("0:a", "ac3"), "s": ("1:s", "mov_text" if name.endswith("mp4") else "srt")}
    ffmpeg("-i", clips / "sdr.mkv", "-i", clips / "full.srt", *(arg for kind in order for arg in ("-map", inputs[kind][0])),
           *(arg for kind in order for arg in (f"-c:{kind}", inputs[kind][1])), name)
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}}
files: [{{name: Movie, vid_src: {name}, aud_lang: en}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    proj.process_audio()
    proj.extract_subs_and_fonts()
    [file] = proj.files
    file.vid_enc = clips / "sdr.mkv" # only its video is used
    proj.finalize_file(file)
    info = MediaInfo.parse(file.final)
    assert (len(info.video_tracks), len(info.audio_tracks), len(info.text_tracks)) == (1, 1, int("s" in order))


def write_sup(path, times, size=(1920, 1080), box=(800, 800, 320, 200)):
    """A PGS file with a white box that's shown at each (start, end)."""
    x, y, width, height = box
    row = b"\x00" + bytes([0xC0 | width >> 8, width & 255, 1]) + b"\x00\x00"
    picture = struct.pack(">HH", width, height) + row * height
    window = struct.pack(">BBHHHH", 1, 0, *box)
    data = b""
    def segment(time, kind, content):
        nonlocal data
        data += b"PG" + struct.pack(">IIBH", int(time * 90_000), 0, kind, len(content)) + content
    for i, (start, end) in enumerate(times):
        segment(start, 0x16, struct.pack(">HHBHBBBBHBBHH", *size, 0x10, 2 * i, 0x80, 0, 0, 1, 0, 0, 0, x, y))
        segment(start, 0x17, window)
        segment(start, 0x14, bytes([0, 0, 1, 235, 128, 128, 255]))
        segment(start, 0x15, struct.pack(">HBB", 0, 0, 0xC0) + len(picture).to_bytes(3, "big") + picture)
        segment(start, 0x80, b"")
        segment(end, 0x16, struct.pack(">HHBHBBBB", *size, 0x10, 2 * i + 1, 0, 0, 0, 0))
        segment(end, 0x17, window)
        segment(end, 0x80, b"")
    path.write_bytes(data)


@pytest.fixture(scope="module")
def image_subs(clips):
    """The same subtitles in every kind of file, shown at 1-2 s and long after the video ends."""
    folder = clips / "images"
    folder.mkdir()
    write_sup(folder / "subs.sup", [(1, 2), (60, 70)])
    ffmpeg("-i", clips / "sdr.mkv", "-seek_timestamp", 1, "-i", folder / "subs.sup", "-map", "0:v", "-map", "0:a", "-map", "1:s",
           "-c", "copy", "-c:a", "ac3", folder / "pgs.mkv")
    ffmpeg("-i", folder / "pgs.mkv", "-map", 0, "-c", "copy", folder / "pgs.m2ts")
    # Encoding to VobSub leaves out when they end, so only use the first
    ffmpeg("-i", folder / "pgs.mkv", "-map", 0, "-c", "copy", "-c:s", "dvdsub", folder / "dvd.mkv")
    subprocess.run(["mkvextract", "-q", folder / "dvd.mkv", "tracks", f"2:{folder / 'dvd.idx'}"], check=True)
    return folder


@pytest.mark.parametrize("subs", ["pgs.mkv", "pgs.m2ts", "subs.sup", "dvd.sub"])
def test_image_subtitles_are_burned_in(clips, image_subs, subs):
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700, hardsub: true}}
files: [{{name: Movie, vid_src: "{(clips / 'sdr.mkv').as_posix()}", sub_src: "{(image_subs / subs).as_posix()}"}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    proj.extract_subs_and_fonts()
    proj.encode_vid(proj.files[0], 25.0)
    def brightness(time): # of the middle of the box, which was at 800-1120, 800-1000 of 1920x1080
        frame = ffmpeg("-ss", time, "-i", proj.files[0].vid_enc, "-frames:v", 1, "-vf", "crop=40:20:300:290,format=gray", "-f", "rawvideo", "-")
        return sum(frame) / len(frame)
    assert brightness(0.8) < 50 and brightness(1.2) > 200 and brightness(1.8) > 200
    if not subs.startswith("dvd"):
        assert brightness(2.2) < 50
    assert float(MediaInfo.parse(proj.files[0].vid_enc).video_tracks[0].duration) == pytest.approx(SECONDS * 1000, abs=50)


@pytest.mark.parametrize("options", ["", "hdr: false, "])
def test_image_subtitles_work_with_hdr_sources(clips, image_subs, options):
    if not works("-c:v", "hevc_nvenc") or not works("-init_hw_device", "vulkan=vk0"):
        pytest.skip("needs hevc_nvenc and vulkan")
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, {options}profile: UBP_X700}}
files: [{{name: Movie, vid_src: "{(clips / 'black_hdr.mkv').as_posix()}", hardsub_src: "{(image_subs / 'subs.sup').as_posix()}"}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    proj.extract_subs_and_fonts()
    proj.encode_vid(proj.files[0], 25.0)
    video = MediaInfo.parse(proj.files[0].vid_enc).video_tracks[0]
    assert (video.transfer_characteristics, video.bit_depth) == ("BT.709" if options else "PQ", 10)
    assert centre_brightness(proj.files[0].vid_enc) < 50 # it's shown at the bottom
    assert proj.files[0].hardsub_enc.name == "hsub1.mks"
    proj._clean_workspace() # covers names that a whole project test doesn't
    assert list(Path("work").iterdir()) == []


def beep_time(video):
    """When the beep starts, in seconds after the first frame of the video."""
    sound = array.array("f", ffmpeg("-copyts", "-i", video, "-map", "0:a", "-af", "aresample=48000:async=1:first_pts=0",
                                    "-ac", 1, "-f", "f32le", "-"))
    start = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=start_time", "-of", "csv=p=0",
                            str(video)], capture_output=True, text=True, check=True).stdout
    # Transport streams list it twice
    return next(i for i, sample in enumerate(sound) if abs(sample) > 0.05) / 48_000 - float(start.split()[0])


@pytest.mark.parametrize("offset", [0.5, -0.5])
@pytest.mark.parametrize("container, codec, handling", [
    ("mkv", "ac3", "keep"), ("mp4", "ac3", "keep"), ("ts", "ac3", "keep"), # mkvmerge treats each differently
    ("mkv", "ac3", "encode"), ("ts", "ac3", "encode"), # and so does ffmpeg
    ("mkv", "dca", "extract"),
])
def test_audio_stays_in_sync(container, codec, handling, offset, capsys):
    source = f"source.{container}"
    # The beep starts 2 seconds into the audio
    ffmpeg("-itsoffset", max(0, -offset), "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=4",
           "-itsoffset", max(0, offset), "-f", "lavfi", "-i", "aevalsrc='gte(t,2)*sin(3000*t)/2':sample_rate=48000:duration=4",
           "-map", 0, "-map", 1, "-c:v", "libx264", "-c:a", codec, "-ac", 2, "-strict", -2, source)
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700, encode_aud: {str(handling == 'encode').lower()}}}
files: [{{name: Movie, vid_src: {source}, aud_lang: en}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    [file] = proj.files
    if handling == "extract": # ffmpeg can't make DTS-HD
        file.audio_info.audio_tracks[0].other_format = ["DTS-HD"]
        proj.profile = replace(proj.profile, supported_audio_codecs=("DTS",))
    proj.process_audio()
    proj.extract_subs_and_fonts()
    proj.encode_vid(file, 35.0)
    proj.finalize_file(file)
    assert file.aud_enc == Path({"keep": source, "encode": "work/aud1.mkv", "extract": "work/aud1.dts"}[handling])
    assert beep_time(source) == pytest.approx(2 + offset, abs=0.03)
    assert beep_time(file.final) == pytest.approx(2 + offset, abs=0.03)
    assert f"ms {'after' if offset > 0 else 'before'} the video" in capsys.readouterr().out
    assert not list(Path("work").glob("start*"))


@pytest.mark.parametrize("name, expected", [("audio.mka", 500), ("audio.flac.mka", 500), ("audio.ts", 0)])
def test_audio_files_use_their_own_timing(clips, name, expected):
    ffmpeg("-itsoffset", 0.5, "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "flac" if "flac" in name else "ac3", name)
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}}
files: [{{name: Movie, vid_src: "{(clips / 'sdr.mkv').as_posix()}", aud_src: {name}, aud_lang: en}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    assert proj.files[0].aud_offset == pytest.approx(expected, abs=1)


def test_audio_missing_from_the_output_is_noticed():
    """mkvmerge doesn't find the AC-3 that ffmpeg writes to .mpg, and only warns about it."""
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=2", "-f", "lavfi", "-i", "sine=duration=2",
           "-c:v", "mpeg2video", "-c:a", "ac3", "video.mpg")
    Path("show.yaml").write_text("""
project: {work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}
files: [{name: Movie, vid_src: video.mpg, aud_lang: en}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    with pytest.raises(PipelineError, match="would be silent"):
        proj.process_audio()


def test_audio_of_unknown_size_keeps_its_offset():
    ffmpeg("-f", "lavfi", "-i", f"color=black:size=640x360:rate=24:duration={SECONDS}", "-itsoffset", 0.5, "-f", "lavfi", "-i",
           "sine=duration=3", "-map", 0, "-map", 1, "-c:v", "libx264", "-c:a", "aac", "late.mkv")
    Path("show.yaml").write_text("""
project: {work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}
files: [{name: Movie, vid_src: late.mkv, aud_lang: en}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    [file] = proj.files
    assert file.audio_info.audio_tracks[0].stream_size is None # otherwise this tests nothing
    proj.process_audio()
    proj.extract_subs_and_fonts()
    file.vid_enc = file.vid_src
    proj.finalize_file(file)
    output = MediaInfo.parse(file.final).audio_tracks[0]
    assert proj.total_audio_size == int(output.stream_size)
    assert output.delay_relative_to_video == pytest.approx(480, abs=25) # AAC starts slightly early


def burn_into_hdr(clips, subs, source=None, **settings):
    """Encode `source`, a black HDR video, with `subs` burned in."""
    source = source or clips / "black_hdr.mkv"
    if not works("-c:v", "hevc_nvenc") or not works("-init_hw_device", "vulkan=vk0"):
        pytest.skip("needs hevc_nvenc and vulkan")
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: UBP_X700}}
files: [{{name: Movie, vid_src: "{source.as_posix()}", hardsub_src: "{subs.as_posix()}"}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    for name, value in settings.items():
        setattr(proj, name, value)
    proj.scan_files()
    proj.extract_subs_and_fonts()
    proj.encode_vid(proj.files[0], 10.0)
    return proj.files[0].vid_enc


def brightest(video, time, crop="iw:ih"):
    """The highest 10-bit value of a frame. In PQ 64 is black, 940 is 10,000 nits and 573 is 203 nits."""
    stats = ffmpeg("-ss", time, "-i", video, "-frames:v", 1, "-vf", f"crop={crop},signalstats,metadata=print:file=-", "-f", "null", "-")
    return int(re.search(rb"YMAX=(\d+)", stats)[1])


@pytest.mark.parametrize("subs, end", [("forced.ass", 4), ("full.srt", 3), ("images/subs.sup", 2)])
@pytest.mark.parametrize("scalestring", [None, "1280:-2"])
def test_burned_in_white_is_200_nits_in_hdr(clips, image_subs, subs, end, scalestring):
    video = burn_into_hdr(clips, clips / subs, scalestring=scalestring)
    assert brightest(video, 1.5) == pytest.approx(573, abs=25)
    if end < SECONDS:
        assert brightest(video, end - 0.1) > 500 and brightest(video, end + 0.1) < 80
    info, source = (MediaInfo.parse(path).video_tracks[0] for path in (video, clips / "black_hdr.mkv"))
    for name in ("frame_count", "frame_rate", "bit_depth", "matrix_coefficients", "transfer_characteristics",
                  "mastering_display_luminance", "maximum_content_light_level"):
        assert getattr(info, name) == getattr(source, name), name


# None of these have an HDR format in MediaInfo. The last one is how TV channels send HLG
@pytest.mark.parametrize("source_params, transfer, white", [
    ("transfer=smpte2084", "PQ", 573),
    ("transfer=arib-std-b67", "HLG", 721), # 75%, from ITU-R BT.2408
    ("transfer=bt2020-10:atc-sei=18:pic-struct=0", "HLG", 721),
])
@pytest.mark.parametrize("subs", ["forced.ass", "images/subs.sup"])
def test_hdr_without_a_format(clips, image_subs, source_params, transfer, white, subs):
    ffmpeg("-f", "lavfi", "-i", "color=black:size=640x360:rate=24:duration=2,format=yuv420p10le",
           "-f", "lavfi", "-i", "sine=duration=2", "-metadata:s:a:0", "language=eng", "-c:a", "ac3", "-c:v", "libx265", "-x265-params",
           f"log-level=none:colorprim=bt2020:colormatrix=bt2020nc:{source_params}", "source.mkv")
    source = Path("source.mkv").absolute()
    assert MediaInfo.parse(source).video_tracks[0].hdr_format is None
    for hdr, expected, level in ((True, transfer, white), (False, "BT.709", 940)):
        Path("show.pkl").unlink(missing_ok=True)
        profile = replace(constants.UBP_X700, hdr_formats=constants.HDR_FORMATS)
        video = burn_into_hdr(clips, clips / subs, source, hdr=hdr, profile=profile)
        assert MediaInfo.parse(video).video_tracks[0].transfer_characteristics == expected
        assert brightest(video, 1.5) == pytest.approx(level, abs=25)


# ffmpeg treats the colors differently for each of these, which shouldn't affect HDR
@pytest.mark.parametrize("matrix", ["", "YCbCr Matrix: TV.601", "YCbCr Matrix: TV.709"])
def test_burned_in_colors_and_transparency_in_hdr(clips, matrix):
    boxes = "".join(f"Dialogue: 0,0:00:00.00,0:00:04.00,Default,,0,0,0,,{{\\an7\\bord0\\pos({x},100)\\1c&H{color}&\\1a&H{alpha}&\\p1}}"
                    "m 0 0 l 100 0 100 100 0 100\n" for x, color, alpha in ((0, "FFFFFF", "80"), (200, "0000FF", "00")))
    Path("boxes.ass").write_text(FORCED_ASS[:FORCED_ASS.index("Dialogue")].replace("[V4+", f"{matrix}\n[V4+") + boxes, encoding="utf-8")
    video = burn_into_hdr(clips, Path("boxes.ass").absolute())
    assert brightest(video, 2, "60:60:20:120") == pytest.approx(64 + (573 - 64) / 2, abs=15)
    assert brightest(video, 2, "60:60:220:120") == pytest.approx(392, abs=15) # red at 203 nits, in BT.2020


def test_burned_in_text_does_not_darken_tonemapped_video(clips):
    if not works("-init_hw_device", "vulkan=vk0"):
        pytest.skip("needs vulkan")
    # Dimmer than the text, as tonemapping adapts to the brightest part of the picture
    ffmpeg("-f", "lavfi", "-i", "color=0x606060:size=640x360:rate=24:duration=3,format=yuv420p10le",
           "-f", "lavfi", "-i", "sine=duration=3", "-c:a", "ac3", "-c:v", "libx265", "-x265-params",
           "log-level=none:hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:max-cll=1000,400:"
           "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)", "dim.mkv")
    def brightness(options): # above the text, and at its brightest
        Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}}
files: [{{name: Movie, vid_src: dim.mkv, aud_lang: en{options}}}]
""", encoding="utf-8")
        Path("show.pkl").unlink(missing_ok=True)
        proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
        proj.scan_files()
        proj.extract_subs_and_fonts()
        proj.encode_vid(proj.files[0], 15.0)
        frame = ffmpeg("-ss", 1.5, "-i", proj.files[0].vid_enc, "-frames:v", 1, "-vf", "format=gray", "-f", "rawvideo", "-")
        return sum(frame[:640 * 60]) / (640 * 60), max(frame)
    without, _ = brightness("")
    above, text = brightness(f', hardsub_src: "{(clips / 'forced.ass').as_posix()}"')
    assert above == pytest.approx(without, abs=2)
    assert text > 240


def test_large_sources_are_scaled_to_fit(clips):
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}}
files: [{{name: Movie, vid_src: "{(clips / 'sdr.mkv').as_posix()}"}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.profile = replace(proj.profile, resolution=(320, 300))
    proj.scan_files()
    for crop, expected in ((None, (320, 180)), ("640:180", (320, 90)), ("160:100", (160, 100))):
        proj.cropstring = crop
        proj.encode_vid(proj.files[0], 30.0, force=True)
        video = MediaInfo.parse(proj.files[0].vid_enc).video_tracks[0]
        assert (video.width, video.height) == expected


def test_preflight_knows_mkvmerges_languages():
    def problems(*langs):
        return len(preflight._check_languages([SimpleNamespace(title=lang, aud_lang=lang, sub_lang=None) for lang in langs]))
    assert problems("eng", "en", "ja", "pt-BR", "fre", "fra", "deu", "und", "no", "EN") == 0
    assert problems("english", "xx") == 2


def test_preflight_rejects_an_unknown_encoder():
    ui = MagicMock()
    assert preflight._check_encoder("libx264", ui) == []
    ui.log_tool.assert_not_called()
    assert preflight._check_encoder("not_an_encoder", ui) != []
    assert any("not_an_encoder" in c.args[0] for c in ui.log_tool.call_args_list)


def test_main_reports_errors_without_a_traceback():
    Path("bad.yaml").write_text("project: {work_dir: w, output_dir: o, fonts_dir: f, profile: UBP_X700, hdrr: true}", encoding="utf-8")
    # Without these Python uses the system's own encoding, which can't write everything we do
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    result = subprocess.run([sys.executable, REPO / "main.py", "bad.yaml"], capture_output=True, stdin=subprocess.DEVNULL, env=env)
    output = (result.stdout + result.stderr).decode("utf-8", "replace")
    assert result.returncode == 1
    assert "ERROR: bad.yaml: 'project' has unknown keys: ['hdrr']" in output
    assert "Traceback" not in output
    assert "\x1b" not in output
    assert "ERROR: bad.yaml" in Path("bad.log").read_text(encoding="utf-8")
