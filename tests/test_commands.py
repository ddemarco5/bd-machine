from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

import commands
import constants
from errors import PipelineError
from runner import Progress

X265 = replace(constants.UBP_X700, video_codec="libx265")


def option(command, name):
    """The value that follows `name`, which has to be there exactly once."""
    assert command.count(name) == 1, f"{name} in {command}"
    return command[command.index(name) + 1]


def encode(tools, profile=constants.UBP_X700, crf=20, hardsub=False, file=(), **settings):
    file = SimpleNamespace(**dict(title="01 - Pilot", number=1, vid_src=Path("video.mkv"), vid_track=0, duration_src=1000.0, source_hdr=False, source_hlg=False, resolution=(1920, 1080),
                                interlaced=False, framerate=None, sub_enc=None, hardsub_enc=None) | dict(file))
    settings = dict(cropstring=None, scalestring=None, videotune=None, keephdr=False, two_pass=False) | settings
    out = commands.encode_video(file, Path("work"), profile, crf, hardsub, Path("fonts"), MagicMock(), **settings)
    command = tools.commands[-1]
    assert command[-1] == str(out.absolute())
    return command


# --- running tools ---------------------------------------------------------

def test_failure_names_the_task_tool_and_code(tools):
    tools.exit_codes["ffmpeg"] = 1 # which is only a warning for mkvmerge
    with pytest.raises(PipelineError, match="Encoding video for 01 - Pilot failed: ffmpeg exited with code 1"):
        encode(tools)


def test_missing_tool_is_reported(monkeypatch):
    def not_found(*_, **__):
        raise FileNotFoundError
    monkeypatch.setattr(commands, "run_tool", not_found)
    with pytest.raises(PipelineError, match="couldn't find mkvmerge"):
        commands._run_mkvtool(["mkvmerge"], MagicMock(), "Muxing")


def test_mkvtoolnix_warnings_are_not_failures(tools):
    tools.exit_codes["mkvmerge"] = 1
    commands._run_mkvtool(["mkvmerge"], MagicMock(), "Muxing")
    tools.exit_codes["mkvmerge"] = 2
    with pytest.raises(PipelineError):
        commands._run_mkvtool(["mkvmerge"], MagicMock(), "Muxing")


@pytest.mark.parametrize("show_progress, moves", [(True, [call(0.0), call(47.0)]), (False, [])])
def test_mkvtoolnix_progress_moves_the_bar_instead_of_the_log(monkeypatch, show_progress, moves):
    def run_tool(command, on_line, on_progress=None):
        for line in ("Progress: 0%", "Fortschritt: 47%", "The file is 100% fine", "Done."):
            on_line(line)
        return 0
    monkeypatch.setattr(commands, "run_tool", run_tool)
    shown = MagicMock()
    commands._run_mkvtool(["mkvmerge"], shown, "Muxing", show_progress=show_progress)
    assert shown.update_file_progress.call_args_list == moves
    assert [c.args[0] for c in shown.log_tool.call_args_list] == ["The file is 100% fine", "Done."]


def test_encoding_moves_the_bar_and_clears_its_stats(monkeypatch):
    shown = MagicMock()
    halfway = Progress(position_ms=500, fps=60.0)
    monkeypatch.setattr(commands, "run_tool", lambda command, on_line, on_progress: on_progress(halfway) or 0)
    commands._run_ffmpeg(["ffmpeg"], shown, "Encoding", duration_ms=1000)
    assert shown.mock_calls == [call.update_file_progress(0.0), call.update_encode_stats(halfway, 1000),
                                call.update_file_progress(50.0), call.update_encode_stats(None)]


def test_stats_are_cleared_when_encoding_fails(monkeypatch):
    shown = MagicMock()
    monkeypatch.setattr(commands, "run_tool", lambda *_: 1)
    with pytest.raises(PipelineError):
        commands._run_ffmpeg(["ffmpeg"], shown, "Extracting")
    # How long it takes is unknown, so it leaves the bar alone
    assert shown.mock_calls == [call.update_encode_stats(None)]


# --- encode_video ----------------------------------------------------------

def test_ffmpeg_is_asked_for_its_progress(tools):
    """Its output is read as progress, so without this the bar would silently stop moving."""
    command = encode(tools)
    assert option(command, "-progress") == "pipe:1"
    assert "-nostats" in command


def test_nvenc_cq_is_rounded_to_what_the_driver_honours(tools):
    command = encode(tools, crf=20.3)
    assert option(command, "-cq") == "20.25"
    assert "-b:v" not in command


def test_nvenc_cq_is_not_held_back_by_the_drivers_own_limit(tools):
    assert option(encode(tools), "-maxrate") == constants.UBP_X700.video_max_bitrate


@pytest.mark.parametrize("two_pass, b_ref_mode", [(False, "each"), (True, "middle")])
def test_nvenc_quality_options_depend_on_the_mode(tools, two_pass, b_ref_mode):
    command = encode(tools, crf=18_000_000 if two_pass else 20, two_pass=two_pass)
    assert option(command, "-b_ref_mode") == b_ref_mode
    assert ("-tf_level" in command) is not two_pass
    assert option(command, "-highbitdepth") == "1"


def test_two_pass_targets_a_bitrate(tools):
    command = encode(tools, crf=18_000_000.7, two_pass=True)
    assert option(command, "-b:v") == "18000000"
    assert option(command, "-multipass") == "fullres"
    assert "-cq" not in command


@pytest.mark.parametrize("profile", [constants.BDP_S3700, X265])
def test_software_encoders_use_crf(tools, profile):
    assert option(encode(tools, profile, crf=18.5), "-crf") == "18.5"


@pytest.mark.parametrize("profile", [constants.UBP_X700, X265])
def test_tonemapping_has_a_vulkan_device(tools, profile):
    command = encode(tools, profile, file={"source_hdr": True})
    assert "libplacebo=" in option(command, "-vf")
    assert command.index("-init_hw_device") < command.index("-i")


def test_text_is_drawn_after_tonemapping(tools):
    graph = option(encode(tools, file={"source_hdr": True, "hardsub_enc": Path("forced.ass")}), "-vf")
    assert graph.index("libplacebo=") < graph.index("subtitles=")


def test_keeping_hdr_does_not_tonemap(tools):
    command = encode(tools, file={"source_hdr": True}, keephdr=True)
    assert "-vf" not in command
    assert "-init_hw_device" not in command


@pytest.mark.parametrize("subs", [None, "forced.ass", "hsub1.mks"])
@pytest.mark.parametrize("profile", [constants.UBP_X700, X265])
def test_keeping_hdr_does_not_affect_sdr_sources(tools, profile, subs):
    """It says what to do with HDR sources, not that this is one."""
    file = {"source_hdr": False, "hardsub_enc": subs and Path(subs)}
    assert encode(tools, profile, file=file, keephdr=True) == encode(tools, profile, file=file, keephdr=False)


@pytest.mark.parametrize("source_hdr, keephdr", [(True, True), (False, True), (True, False)])
def test_x265_only_optimizes_for_hdr_when_the_output_is(tools, source_hdr, keephdr):
    params = option(encode(tools, X265, file={"source_hdr": source_hdr}, keephdr=keephdr), "-x265-params")
    assert ("hdr-opt=1" in params) == (source_hdr and keephdr)


@pytest.mark.parametrize("subs", ["forced.ass", "hsub1.mks"])
@pytest.mark.parametrize("source_hdr, keephdr", [(True, True), (False, True), (True, False)])
def test_only_subtitles_in_hdr_video_are_converted_to_hdr(tools, subs, source_hdr, keephdr):
    command = encode(tools, file={"source_hdr": source_hdr, "hardsub_enc": Path(subs)}, keephdr=keephdr, cropstring="1920:800")
    converted = [arg for arg in command if "color_trc=smpte2084" in arg]
    assert len(converted) == (source_hdr and keephdr)
    if converted:
        assert "crop=1920:800" in option(command, "-filter_complex")
        assert command.index("-init_hw_device") < command.index("-i")


@pytest.mark.parametrize("subs", ["forced.ass", "hsub1.mks"])
def test_subtitles_in_hlg_video_are_converted_to_hlg(tools, subs):
    command = encode(tools, X265, file={"source_hdr": True, "source_hlg": True, "hardsub_enc": Path(subs)}, keephdr=True)
    graph = option(command, "-filter_complex")
    assert "color_trc=arib-std-b67" in graph and "smpte2084" not in graph
    assert "hdr-opt" not in option(command, "-x265-params")


def test_filters_are_joined_in_order(tools):
    command = encode(tools, file={"interlaced": True, "hardsub_enc": Path("forced.ass")},
                     cropstring="1:2:3:4", scalestring="1920:-2")
    names = [f.split("=")[0] for f in option(command, "-vf").split(",")]
    assert names == ["yadif", "crop", "scale", "subtitles"]


@pytest.mark.parametrize("resolution, profile, scaled", [
    ((3840, 2160), constants.BDP_S3700, True),
    ((1440, 1440), constants.BDP_S3700, True), # only too tall
    ((1920, 1080), constants.BDP_S3700, False),
    ((3840, 2160), constants.UBP_X700, False),
])
def test_only_sources_too_large_for_the_player_are_scaled(tools, resolution, profile, scaled):
    command = encode(tools, profile, file={"resolution": resolution})
    assert any("scale=w='min(iw,1920)':h='min(ih,1080)'" in arg for arg in command) == scaled


def test_image_subtitles_are_drawn_after_the_other_filters(tools):
    command = encode(tools, constants.BDP_S3700, file={"hardsub_enc": Path("work/hsub1.mks")}, cropstring="1920:800")
    graph = option(command, "-filter_complex")
    assert graph.index("crop=1920:800") < graph.index("overlay=")


def test_scalestring_replaces_the_automatic_scaling(tools):
    command = encode(tools, constants.BDP_S3700, file={"resolution": (3840, 2160)}, scalestring="1280:-2")
    assert option(command, "-vf") == "scale=1280:-2"


def test_no_filters_by_default(tools):
    assert "-vf" not in encode(tools)


@pytest.mark.parametrize("hardsub, expected", [(True, "full.srt"), (False, "forced.ass")])
def test_burns_in_the_right_subtitles(tools, hardsub, expected):
    subs = {"sub_enc": Path("full.srt"), "hardsub_enc": Path("forced.ass")}
    assert f"{expected}:fontsdir=" in option(encode(tools, hardsub=hardsub, file=subs), "-vf")


def test_optional_settings(tools):
    command = encode(tools, constants.BDP_S3700, file={"framerate": "24000/1001"}, videotune="film", stop_time="01:00:00")
    assert option(command, "-r") == "24000/1001"
    assert option(command, "-tune") == "film"
    assert option(command, "-t") == "01:00:00"


@pytest.mark.parametrize("file_ms, stop_time, expected", [
    (7_200_000, None, 7_200_000),
    (7_200_000, "01:00:00", 3_600_000), # profiling only encodes the start
    (1_200_000, "01:00:00", 1_200_000),
])
def test_progress_is_measured_against_what_we_encode(monkeypatch, tools, file_ms, stop_time, expected):
    seen = []
    monkeypatch.setattr(commands, "_run_ffmpeg", lambda command, ui, task, duration_ms: seen.append(duration_ms) or tools.run([str(c) for c in command]))
    encode(tools, file={"duration_src": file_ms}, stop_time=stop_time)
    assert seen == [expected]


def test_filter_paths_survive_ffmpegs_unescaping():
    def unescape(s):
        out, chars = "", iter(s)
        for c in chars:
            out += next(chars) if c == "\\" else c
        return out
    path = Path("it's [a], b;c") / "sub.srt"
    escaped = commands._escape_filter_path(path)
    # Once by the filtergraph and once by the filter's own options
    assert unescape(unescape(escaped)) == path.absolute().as_posix()
    # Nothing may end the filter early after the first pass
    assert "[" not in escaped.replace("\\[", "") and "," not in escaped.replace("\\,", "")


# --- extract_sub_track -----------------------------------------------------

@pytest.mark.parametrize("to_srt, format, codec, name", [
    (True, "ass", "srt", "sub1.srt"),
    (False, "ass", "copy", "sub1.ass"),
    (False, "utf-8", "copy", "sub1.srt"),
    (False, "timed text", "srt", "sub1.srt"), # not usable as its own file, so always converted
])
def test_extract_subtitles(tools, to_srt, format, codec, name):
    out = commands.extract_sub_track(Path("video.mkv"), 2, Path("work"), "sub1", MagicMock(), to_srt, format)
    assert out == Path("work") / name
    assert option(tools.commands[0], "-c:s") == codec
    assert option(tools.commands[0], "-map") == "0:s:2"


# --- mux_mkv ---------------------------------------------------------------

def mux(tools, hardsub=False, **file):
    file = SimpleNamespace(**dict(output_filename="01 - Pilot.mkv", vid_enc=Path("vid1.mkv"), aud_enc=Path("video.mkv"),
                                sub_enc=Path("video.mkv"), hardsub_enc=None, aud_lang="ja", sub_lang="pt-BR",
                                aud_offset=None, aud_start=None,
                                get_vid_tracknum_absolute=lambda: 0, get_aud_tracknum_absolute=lambda: 1,
                                get_sub_tracknum_absolute=lambda: 5) | file)
    return commands.mux_mkv(file, Path("out"), MagicMock(), hardsub), tools.commands[-1]


def test_mux_sets_the_languages_on_the_chosen_tracks(tools):
    _, command = mux(tools)
    assert option(command, "--subtitle-tracks") == "5"
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "--language"] == ["0:und", "1:ja", "5:pt-BR"]
    assert option(command, "--track-order") == "0:0,1:1,2:5"


@pytest.mark.parametrize("hardsub, file, expected", [
    (False, {}, True),
    (False, {"hardsub_enc": Path("forced.ass")}, True), # forced lines burned in, the rest stay soft
    (True, {}, False),
    (False, {"sub_enc": None}, False),
])
def test_mux_includes_soft_subtitles(tools, hardsub, file, expected):
    _, command = mux(tools, hardsub, **file)
    assert ("--subtitle-tracks" in command) == expected


@pytest.mark.parametrize("offset, start, video, sync", [
    (500, 500, 0, None), # already there
    (500, 0, 0, "1:500"),
    (-500, 0, 0, "1:-500"),
    (-500, 0, 500, None), # the video starts later instead
])
def test_mux_restores_the_audio_offset(tools, monkeypatch, offset, start, video, sync):
    monkeypatch.setattr(commands, "_read_start", lambda *_: video)
    _, command = mux(tools, aud_offset=offset, aud_start=start)
    assert (option(command, "--sync") if "--sync" in command else None) == sync
