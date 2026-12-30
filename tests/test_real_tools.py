"""Whole projects run through the real ffmpeg and MKVToolNix, on generated clips."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pymediainfo import MediaInfo

import constants
import preflight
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
           "-c:v", "libx264", "-c:a", "libmp3lame", "-c:s:0", "srt", "-c:s:1", "ass", folder / "sdr.mkv")
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={SECONDS},format=yuv420p10le", *tone,
           "-c:v", "libx265", "-x265-params",
           "log-level=none:hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:max-cll=1000,400:"
           "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)",
           "-c:a", "flac", folder / "hdr.mkv")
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
  - {{ep_num: 1, vid_src: "{(clips / 'sdr.mkv').as_posix()}", name: "Who: What?", hardsub_track: 1}}
  - {{ep_num: 2, vid_src: "{(clips / 'hdr.mkv').as_posix()}", aud_src: "{(clips / 'separate.mka').as_posix()}", source: 2, name: Second, hdr: false}}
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
    assert [t.language for t in info.text_tracks] == ["en"]
    assert centre_brightness(first) > 200 > centre_brightness(clips / "sdr.mkv")

    # HDR made SDR, audio from the separate file, no subtitles
    info = MediaInfo.parse(second)
    assert info.video_tracks[0].transfer_characteristics == "BT.709"
    assert info.video_tracks[0].hdr_format is None
    assert info.audio_tracks[0].format == "AC-3"
    assert info.text_tracks == []

    # The player can't take FLAC, and its profile decides on the HDR
    info = MediaInfo.parse(third)
    assert info.audio_tracks[0].format == "AAC"
    assert info.video_tracks[0].transfer_characteristics == ("PQ" if profile == "UBP_X700" else "BT.709")

    # Loading it again has nothing left to do
    assert build_project_from_yaml("show.yaml", ui_manager=PlainUI()).project_state is proj.state.DONE


@pytest.mark.parametrize("name, order", [("vsa.mkv", "vsa"), ("asv.mp4", "asv"), ("av.ts", "av")])
def test_muxing_finds_tracks_in_any_order(clips, name, order):
    inputs = {"v": ("0:v", "libx264"), "a": ("0:a", "ac3"), "s": ("1:s", "mov_text" if name.endswith("mp4") else "srt")}
    ffmpeg("-i", clips / "sdr.mkv", "-i", clips / "full.srt", *(arg for kind in order for arg in ("-map", inputs[kind][0])),
           *(arg for kind in order for arg in (f"-c:{kind}", inputs[kind][1])), name)
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: BDP_S3700}}
files: [{{name: Movie, vid_src: {name}}}]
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


def test_hdr_project_keeps_its_metadata(clips):
    if not works("-c:v", "hevc_nvenc"):
        pytest.skip("can't encode with hevc_nvenc here")
    Path("show.yaml").write_text(f"""
project: {{work_dir: work, output_dir: out, fonts_dir: fonts, profile: UBP_X700}}
files: [{{name: Movie, vid_src: "{(clips / 'hdr.mkv').as_posix()}"}}]
""", encoding="utf-8")
    proj = build_project_from_yaml("show.yaml", ui_manager=PlainUI())
    proj.scan_files()
    proj.encode_vid(proj.files[0], 30.0)
    video = MediaInfo.parse(proj.files[0].vid_enc).video_tracks[0]
    assert (video.hdr_format, video.transfer_characteristics) == ("SMPTE ST 2086", "PQ")


def test_preflight_rejects_an_unknown_encoder():
    assert preflight._check_encoder("libx264") == []
    assert preflight._check_encoder("not_an_encoder") != []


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
