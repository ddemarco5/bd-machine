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


def encode(tools, profile=constants.UBP_X700, crf=20, hardsub_all=False, file=(), **settings):
    file = SimpleNamespace(**dict(title="01 - Pilot", number=1, vid_src=Path("video.mkv"), vid_track=0, duration_src=1000.0, source_hdr=False, resolution=(1920, 1080),
                                interlaced=False, framerate=None, sub_enc=None, hardsub_enc=None) | dict(file))
    settings = dict(cropstring=None, scalestring=None, videotune=None, keephdr=False, two_pass=False) | settings
    out = commands.encode_video(file, Path("work"), profile, crf, hardsub_all, Path("fonts"), MagicMock(), **settings)
    command = tools.commands[-1]
    assert command[-1] == str(out.absolute())
    return command


# --- running tools ---------------------------------------------------------

def test_failure_names_the_task_tool_and_code(tools):
    tools.exit_codes["ffmpeg"] = 8
    with pytest.raises(PipelineError, match="Encoding video for 01 - Pilot failed: ffmpeg exited with code 8"):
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
    assert [c.args[0] for c in shown.log.call_args_list] == ["The file is 100% fine", "Done."]


@pytest.mark.parametrize("process", [
    lambda file, ui: commands.encode_audio(file, Path("work"), constants.UBP_X700, ui),
    lambda file, ui: commands.extract_elementary_dts_audio(file, Path("work"), ui)])
def test_audio_moves_the_bar(monkeypatch, process):
    def run_tool(command, on_line, on_progress=None):
        if on_progress:
            on_progress(Progress(position_ms=500))
        else:
            on_line("Progress: 0%") # tagging the encoded file, which shouldn't start the bar over
        return 0
    monkeypatch.setattr(commands, "run_tool", run_tool)
    shown = MagicMock()
    process(SimpleNamespace(title="01 - Pilot", number=1, aud_src=Path("audio.mka"), aud_track=0, duration_src=1000.0), shown)
    assert shown.update_file_progress.call_args_list == [call(0.0), call(50.0)]


def test_exit_code_1_from_ffmpeg_is_a_failure(tools):
    tools.exit_codes["ffmpeg"] = 1
    with pytest.raises(PipelineError):
        encode(tools)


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


@pytest.mark.parametrize("profile", [constants.UBP_X700, constants.BDP_S3700, X265])
def test_ffmpeg_errors_are_shown(tools, profile):
    assert option(encode(tools, profile), "-v") == "error"


def test_nvenc_cq_is_rounded_to_what_the_driver_honours(tools):
    command = encode(tools, crf=20.3)
    assert option(command, "-cq") == "20.25"
    assert "-b:v" not in command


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


def test_hdr_metadata_is_removed_once_tonemapping_has_used_it(tools):
    names = [f.split(":")[0] for f in option(encode(tools, file={"source_hdr": True}), "-vf").split(",")]
    removals = [i for i, name in enumerate(names) if name == "sidedata=mode=delete"]
    assert len(removals) == len(commands.HDR_SIDE_DATA)
    assert min(removals) > names.index("libplacebo=tonemapping=auto")


def test_keeping_hdr_does_not_tonemap(tools):
    command = encode(tools, file={"source_hdr": True}, keephdr=True)
    assert "-vf" not in command
    assert "-init_hw_device" not in command
    assert option(command, "-strict") == "unofficial"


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
    assert "-vf" not in command and option(command, "-map") == "[out]"
    assert command.count("-i") == 2 and command[command.index("-filter_complex") - 1].endswith("hsub1.mks")
    assert option(command, "-filter_complex").startswith("[0:v:0]crop=1920:800,split")


def test_scalestring_replaces_the_automatic_scaling(tools):
    command = encode(tools, constants.BDP_S3700, file={"resolution": (3840, 2160)}, scalestring="1280:-2")
    assert option(command, "-vf") == "scale=1280:-2"


def test_no_filters_by_default(tools):
    assert "-vf" not in encode(tools)


@pytest.mark.parametrize("hardsub_all, expected", [(True, "full.srt"), (False, "forced.ass")])
def test_burns_in_the_right_subtitles(tools, hardsub_all, expected):
    subs = {"sub_enc": Path("full.srt"), "hardsub_enc": Path("forced.ass")}
    assert f"{expected}:fontsdir=" in option(encode(tools, hardsub_all=hardsub_all, file=subs), "-vf")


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


def test_leaving_out_an_encode_setting_is_an_error():
    """Profiling once left out videotune, and a default hid it."""
    with pytest.raises(TypeError, match="videotune"):
        commands.encode_video(None, None, None, 20, False, None, None,
                              cropstring=None, scalestring=None, keephdr=False, two_pass=False)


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


def test_audio_is_measured_by_its_packets(monkeypatch):
    def run_tool(command, on_line, on_progress=None):
        assert option(command, "-select_streams") == "a:1"
        for line in lines:
            on_line(line)
        return 0
    monkeypatch.setattr(commands, "run_tool", run_tool)
    file = SimpleNamespace(aud_track=1, aud_enc=Path("video.ts"), title="Pilot")
    ui = MagicMock()
    lines = ["263,", "265", "some warning", "2,"] # transport streams get a comma
    assert commands.measure_audio(file, ui) == 530
    ui.log.assert_called_once_with("some warning")
    lines = []
    with pytest.raises(PipelineError, match="is empty"):
        commands.measure_audio(file, ui)


# --- mux_mkv ---------------------------------------------------------------

def mux(tools, hardsub_global=False, **file):
    file = SimpleNamespace(**dict(output_filename="01 - Pilot.mkv", vid_enc=Path("vid1.mkv"), aud_enc=Path("video.mkv"),
                                sub_enc=Path("video.mkv"), hardsub_enc=None, aud_lang="ja", sub_lang="pt-BR",
                                aud_offset=None, aud_start=None,
                                get_vid_tracknum_absolute=lambda: 0, get_aud_tracknum_absolute=lambda: 1,
                                get_sub_tracknum_absolute=lambda: 5) | file)
    return commands.mux_mkv(file, Path("out"), MagicMock(), hardsub_global), tools.commands[-1]


def test_mux_sets_the_languages_on_the_chosen_tracks(tools):
    _, command = mux(tools)
    assert option(command, "--subtitle-tracks") == "5"
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "--language"] == ["0:und", "1:ja", "5:pt-BR"]
    assert option(command, "--track-order") == "0:0,1:1,2:5"


@pytest.mark.parametrize("hardsub_global, file, expected", [
    (False, {}, True),
    (False, {"hardsub_enc": Path("forced.ass")}, True), # forced lines burned in, the rest stay soft
    (True, {}, False),
    (False, {"sub_enc": None}, False),
])
def test_mux_includes_soft_subtitles(tools, hardsub_global, file, expected):
    _, command = mux(tools, hardsub_global, **file)
    assert ("--subtitle-tracks" in command) == expected


@pytest.mark.parametrize("offset, start, video, sync", [
    (500, 500, 0, None), # already there
    (500, 0, 0, "1:500"),
    (-500, 0, 0, "1:-500"),
    (-500, 0, 500, None), # the video starts later instead
    (-5, 0, 0, None), # too small to matter
    (None, None, 0, None),
])
def test_mux_restores_the_audio_offset(tools, monkeypatch, offset, start, video, sync):
    monkeypatch.setattr(commands, "_read_start", lambda *_: video)
    _, command = mux(tools, aud_offset=offset, aud_start=start)
    assert (option(command, "--sync") if "--sync" in command else None) == sync


def test_mux_writes_to_the_output_dir(tools):
    out, command = mux(tools, output_filename="Some Movie.mkv")
    assert out == Path("out/Some Movie.mkv")
    assert option(command, "--output") == str(out)
