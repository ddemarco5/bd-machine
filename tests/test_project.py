import pickle
from pathlib import Path

import pytest

import constants
import project as project_module
from conftest import audio, media_info, text
from errors import PipelineError
from models import Model, ModelType
from project import Project


def scanned(proj):
    proj.scan_files()
    return proj.files[0]


# --- scanning --------------------------------------------------------------

def test_streams_default_to_the_video_file(make_project, media):
    file = scanned(make_project())
    assert file.aud_src == file.sub_src == file.vid_src
    assert media.parsed == ["video.mkv"]
    assert file.hardsub_src is None


def test_separate_files_are_each_scanned(make_project, media):
    media["audio.mka"] = media_info()
    media["subs.srt"] = media_info()
    file = scanned(make_project({"aud_src": "audio.mka", "sub_src": "subs.srt"}))
    assert file.audio_info is media["audio.mka"]
    assert file.sub_info is media["subs.srt"]


@pytest.mark.parametrize("options, track", [
    ({"hardsub_track": 0}, 0), # 0 is a track, not "off"
    ({"hardsub_track": 2}, 2),
    ({"hardsub_src": "video.mkv"}, 0),
    ({"hardsub_src": "video.mkv", "hardsub_track": 1}, 1),
])
def test_either_hardsub_option_enables_it(make_project, media, options, track):
    media["video.mkv"] = media_info(text_tracks=[text()] * 3)
    file = scanned(make_project(options))
    assert file.hardsub_src == file.vid_src
    assert file.hardsub_info is file.media_info
    assert file.hardsub_track == track


@pytest.mark.parametrize("file, settings, problem", [
    ({"aud_track": 1}, {}, "aud_track is 1, but video.mkv has 1 audio"),
    ({"sub_track": 2}, {}, "sub_track is 2, but video.mkv has 2 subtitle"),
    ({"sub_track": 2}, {"hardsub_all": True}, "sub_track is 2, but video.mkv has 2 subtitle"),
    ({"hardsub_track": 2}, {}, "hardsub_track is 2, but video.mkv has 2 subtitle"),
    ({"hardsub_track": 2}, {"hardsub_all": True}, None), # not used
    ({"hardsub_src": "forced.srt", "hardsub_track": 2}, {}, None), # there's only one to use
    ({"sub_src": "forced.srt", "sub_track": 2}, {"hardsub_all": True}, None),
    ({"sub_src": "none.mkv", "sub_track": 2}, {}, None), # a file doesn't need subtitles
])
def test_track_numbers_are_checked(make_project, media, file, settings, problem):
    media["video.mkv"] = media_info(text_tracks=[text(), text()])
    media["forced.srt"] = media_info(text_tracks=[text()])
    proj = make_project(file, **settings)
    if problem is None:
        proj.scan_files()
    else:
        with pytest.raises(PipelineError, match=f"01 - Pilot: {problem}"):
            proj.scan_files()


@pytest.mark.parametrize("streamorder, expected", [("2", 2), ("0-2", 2), (None, 0)]) # .mkv, .ts and .srt
def test_track_ids_are_positions_in_the_file(make_project, media, streamorder, expected):
    tracks = [text(), text()]
    tracks[1].streamorder = streamorder
    media["video.mkv"] = media_info(text_tracks=tracks)
    assert scanned(make_project({"sub_track": 1})).get_sub_tracknum_absolute() == expected


@pytest.mark.parametrize("aud_lang, tag, expected", [(None, "ja", "ja"), ("en", "ja", "en"), ("en", None, "en")])
def test_audio_language(make_project, media, aud_lang, tag, expected):
    media["video.mkv"] = media_info(audio_tracks=[audio(language="de"), audio(language=tag)])
    assert scanned(make_project({"aud_track": 1, "aud_lang": aud_lang})).aud_lang == expected


PGS, VOBSUB, SRT = text("PGS", "S_HDMV/PGS"), text("VobSub", "S_VOBSUB"), text()

@pytest.mark.parametrize("tracks, file, hardsub, expected", [
    ([SRT], {}, False, 0),
    ([PGS, SRT], {}, False, 1), # the first that can be used
    ([PGS], {}, False, None),
    ([], {}, False, None),
    ([SRT], {"sub_track": "none"}, False, None),
    ([SRT], {"sub_track": "none"}, True, None),
    ([PGS, SRT], {}, True, 0),
    ([SRT, VOBSUB], {"sub_track": 1}, True, 1),
    ([PGS, SRT], {"sub_track": 0}, False, "track 0 of video.mkv is PGS"),
    ([SRT, VOBSUB], {"sub_track": 1}, False, "track 1 of video.mkv is VobSub"),
    ([PGS], {"sub_src": "other.mkv"}, False, "track 0 of other.mkv is PGS"),
])
def test_choosing_subtitles(make_project, media, tracks, file, hardsub, expected):
    media["video.mkv"] = media["other.mkv"] = media_info(text_tracks=tracks)
    proj = make_project(file, hardsub_all=hardsub)
    if isinstance(expected, str):
        with pytest.raises(PipelineError, match=f"(?s)'hardsub: true'.*01 - Pilot: {expected}"):
            proj.scan_files()
    else:
        assert scanned(proj).sub_track == expected


def test_left_out_subtitles_are_not_muxed(make_project, media):
    media["video.mkv"] = media_info(text_tracks=[PGS])
    assert extracted(make_project()).sub_enc is None


@pytest.mark.parametrize("name, imported", [("a.sup", True), ("a.idx", True), ("a.srt", False)])
def test_image_subtitle_files_are_imported(make_project, media, tools, name, imported):
    media["subsrc1.mks"] = media_info(text_tracks=[PGS])
    file = scanned(make_project({"sub_src": name}, hardsub_all=True))
    assert file.sub_src == Path("work/subsrc1.mks" if imported else name)
    assert len(tools.named("mkvmerge")) == imported


@pytest.mark.parametrize("known, encoded", [(True, False), (False, False), (False, True)])
def test_audio_of_unknown_size_is_measured(make_project, media, monkeypatch, known, encoded):
    track = audio()
    track.stream_size = 1000 if known else None
    media["video.mkv"] = media["aud1.mkv"] = media_info(audio_tracks=[track])
    monkeypatch.setattr(project_module, "measure_audio", lambda file, ui: 5000)
    proj = make_project(encode_aud=encoded)
    proj.scan_files()
    proj.process_audio()
    assert proj.total_audio_size == (1000 if known else 5000)
    assert proj.files[0].aud_src == Path("video.mkv")


@pytest.mark.parametrize("offset, message", [
    (500.4, "01 - Pilot: the audio starts 500 ms after the video"),
    (-20, "01 - Pilot: the audio starts 20 ms before the video"),
    (5, None),
    (None, None),
])
def test_audio_offsets_are_recorded(make_project, media, capsys, offset, message):
    media.audio_offset = offset
    file = scanned(make_project())
    assert file.aud_offset == offset
    printed = capsys.readouterr().out
    assert message in printed if message else "the audio starts" not in printed


def test_audio_that_mkvmerge_cannot_read(make_project, media):
    media.audio_start = None
    proj = make_project()
    proj.scan_files()
    with pytest.raises(PipelineError, match="would be silent. Set 'encode_aud: true'"):
        proj.process_audio()
    proj.encode_aud = True
    proj.process_audio()
    assert proj.files[0].aud_start == 0


def test_unknown_audio_languages_are_listed(make_project, media):
    media["a.mkv"] = media["b.mkv"] = media_info(audio_tracks=[audio(language=None)])
    proj = make_project({"vid_src": "a.mkv"}, {"vid_src": "b.mkv"}, {"vid_src": "c.mkv"})
    with pytest.raises(PipelineError, match="aud_lang") as error:
        proj.scan_files()
    assert "a.mkv" in str(error.value) and "b.mkv" in str(error.value) and "c.mkv" not in str(error.value)


@pytest.mark.parametrize("sub_lang, tag, expected", [(None, "fr", "fr"), ("en", "fr", "en"), ("en", None, "en"), (None, None, "und")])
def test_subtitle_language(make_project, media, sub_lang, tag, expected):
    media["video.mkv"] = media_info(text_tracks=[text(language="de"), text("ASS", "S_TEXT/ASS", tag)])
    assert extracted(make_project({"sub_track": 1, "sub_lang": sub_lang})).sub_lang == expected # kept after converting it


def test_video_flags(make_project, media):
    media["video.mkv"] = media_info(hdr_format="Dolby Vision", scan_type="Interlaced", framerate_num="24000", framerate_den="1001")
    file = scanned(make_project())
    assert file.source_hdr and file.interlaced and file.framerate == "24000/1001"


def dolby_vision(profile):
    return media_info(hdr_format="Dolby Vision", hdr_format_profile=profile)


def test_dolby_vision_without_hdr10_cannot_stay_hdr(make_project, media):
    media["a.mkv"] = dolby_vision("dvhe.05")
    media["b.mkv"] = dolby_vision("dvhe.08 / ")
    media["c.mkv"] = dolby_vision("dvh1.05")
    proj = make_project({"vid_src": "a.mkv"}, {"vid_src": "b.mkv"}, {"vid_src": "c.mkv"}, hdr=True)
    with pytest.raises(PipelineError, match="profile 5") as error:
        proj.scan_files()
    assert "a.mkv" in str(error.value) and "c.mkv" in str(error.value)
    assert "b.mkv" not in str(error.value)


def test_dolby_vision_is_fine_on_files_that_become_sdr(make_project, media):
    media["a.mkv"] = media["b.mkv"] = dolby_vision("dvhe.05")
    proj = make_project({"vid_src": "a.mkv", "hdr": False}, {"vid_src": "b.mkv"}) # UBP_X700 keeps HDR
    with pytest.raises(PipelineError) as error:
        proj.scan_files()
    assert "b.mkv" in str(error.value) and "a.mkv" not in str(error.value)


@pytest.mark.parametrize("file, project, profile, expected", [
    (None, None, "UBP_X700", True),
    (None, None, "BDP_S3700", False),
    (None, False, "UBP_X700", False),
    (None, True, "BDP_S3700", True),
    (True, False, "UBP_X700", True),
    (False, True, "UBP_X700", False),
    (False, None, "UBP_X700", False),
])
def test_hdr_uses_the_most_specific_setting(make_project, media, tools, file, project, profile, expected):
    media["video.mkv"] = media_info(hdr_format="SMPTE ST 2086")
    proj = make_project({"hdr": file}, hdr=project, profile=getattr(constants, profile))
    proj.encode_vid(scanned(proj), 20)
    [command] = tools.named("ffmpeg")
    assert any("libplacebo" in arg for arg in command) != expected


@pytest.mark.parametrize("profile, hdr", [("dvhe.05", False), ("dvhe.08 / ", True), (None, True)])
def test_other_hdr_sources_are_accepted(make_project, media, profile, hdr):
    media["video.mkv"] = dolby_vision(profile)
    assert scanned(make_project(hdr=hdr)).source_hdr


# --- audio -----------------------------------------------------------------

@pytest.mark.parametrize("track, encode_aud, expected", [
    (audio("AC-3"), False, None),
    (audio("AC-3"), True, "aac"),
    (audio("MPEG Audio", profile="Layer 3"), False, None), # how MediaInfo reports MP3
    (audio("MPEG Audio", profile="Layer 2"), False, "aac"),
    (audio("FLAC"), False, "aac"),
    (audio("DTS"), False, None),
    (audio("DTS", other="DTS XLL"), False, "copy"), # DTS-HD, so take the core
])
@pytest.mark.parametrize("aud_src", [None, "audio.mka"])
def test_audio_handling(make_project, media, tools, track, encode_aud, expected, aud_src):
    source = aud_src or "video.mkv"
    media[source] = media_info(audio_tracks=[audio(), track])
    proj = make_project({"aud_src": aud_src, "aud_track": 1}, encode_aud=encode_aud)
    proj.scan_files()
    proj.process_audio()

    file = proj.files[0]
    if expected is None:
        assert tools.commands == []
        assert (file.aud_enc, file.aud_track) == (Path(source), 1)
    else:
        command = tools.named("ffmpeg")[0]
        assert command[command.index("-c:a") + 1] == expected
        assert file.aud_enc.parent == Path("work") and file.aud_track == 0


# --- subtitles -------------------------------------------------------------

def extracted(proj):
    proj.scan_files()
    proj.extract_subs_and_fonts()
    return proj.files[0]


@pytest.mark.parametrize("hardsub_all", [False, True])
def test_file_without_subtitles(make_project, hardsub_all):
    assert extracted(make_project(hardsub_all=hardsub_all)).sub_enc is None


def test_srt_tracks_are_muxed_straight_from_the_source(make_project, media, tools):
    media["video.mkv"] = media_info(text_tracks=[text(), text()])
    file = extracted(make_project({"sub_track": 1}))
    assert (file.sub_enc, file.sub_track) == (Path("video.mkv"), 1)
    assert tools.commands == []


def test_other_formats_are_converted_to_srt(make_project, media):
    media["video.mkv"] = media_info(text_tracks=[text(), text("ASS", "S_TEXT/ASS")])
    file = extracted(make_project({"sub_track": 1}))
    assert (file.sub_enc, file.sub_track) == (Path("work/sub1.srt"), 0)


def test_per_file_hardsub_keeps_the_soft_track(make_project, media):
    media["video.mkv"] = media_info(text_tracks=[text(), text("ASS", "S_TEXT/ASS")])
    file = extracted(make_project({"hardsub_track": 1}))
    assert file.hardsub_enc == Path("work/hsub1.ass")
    assert file.sub_enc == Path("video.mkv")


@pytest.mark.parametrize("settings, options, expected", [
    ({}, {"hardsub_track": 0}, ["hardsub_enc"]),
    ({"hardsub_all": True}, {}, ["sub_enc"]),
    ({"hdr": False}, {"hardsub_track": 0}, []),
])
def test_burned_in_subtitles_are_dimmed_in_hdr(make_project, media, tools, settings, options, expected):
    media["video.mkv"] = media_info(text_tracks=[text("ASS", "S_TEXT/ASS")], hdr_format="SMPTE ST 2086")
    run = tools.run
    tools.run = lambda command: Path(command[-1]).write_text("[Events]") and run(command)
    file = extracted(make_project(options, **settings))
    assert [name for name in ("sub_enc", "hardsub_enc") if getattr(file, name) == Path("work/hdrsub1.ass")] == expected


def test_fonts_come_from_the_file_being_burned_in(make_project, media, tools):
    media["video.mkv"] = media_info(text_tracks=[text()], attachments="wrong.ttf")
    media["forced.mkv"] = media_info(text_tracks=[text("ASS", "S_TEXT/ASS")], attachments="a.ttf / b.ttf")
    extracted(make_project({"hardsub_src": "forced.mkv"}))
    [command] = tools.named("mkvextract")
    assert Path(command[1]).name == "forced.mkv"
    assert [arg.split(":")[0] + Path(arg).name for arg in command[3:]] == ["1a.ttf", "2b.ttf"]


# --- encoding and resuming -------------------------------------------------

def test_profiling_runs_the_same_encode_as_the_real_thing(make_project, media, tools):
    media["video.mkv"] = media_info(text_tracks=[text(), text("ASS", "S_TEXT/ASS")], hdr_format="Dolby Vision")
    proj = make_project({"hardsub_track": 1}, cropstring="1:2:3:4", scalestring="1920:-2", videotune="uhq")
    run = tools.run
    def run_and_write(command):
        Path(command[-1]).touch() # profiling deletes each file afterwards
        return run(command)
    tools.run = run_and_write
    file = extracted(proj)

    tools.commands.clear()
    proj.profile_crf_curve(20, 30)
    profiled = list(tools.commands)
    tools.commands.clear()
    for crf in proj.sources[0].crf_data:
        proj.encode_vid(file, crf, force=True)

    assert len(profiled) == 4
    assert [c.args for c in proj.ui.update_task.call_args_list if c.args[0] == "Profile"] == [
        ("Profile", point, 4) for point in (1, 2, 3, 4)]
    for profile_command, real_command in zip(profiled, tools.commands, strict=True):
        clip = profile_command.index("-t")
        del profile_command[clip:clip + 2]
        assert profile_command[:-1] == real_command[:-1]


def test_resuming_with_an_already_finished_file(make_project, tools):
    """Stopping between finishing a file and unqueueing it used to loop forever."""
    proj = make_project()
    file = proj.files[0]
    file.vid_enc = file.final = Path("done.mkv")
    turns = iter(range(10))
    proj.ui.update_status.side_effect = lambda *_: next(turns)
    queue = [file]
    proj.encode_files(queue, 20)
    assert queue == [] and tools.commands == []


def test_profiling_counts_the_points_of_every_source(make_project, media, tools):
    proj = make_project({"vid_src": "a.mkv"}, {"vid_src": "a2.mkv"}, {"vid_src": "b.mkv", "source": 2}) # 1 is unused
    proj.scan_files()
    proj.sources[0].add_data_point(30.0, 1000) # from a run that was stopped
    run = tools.run
    tools.run = lambda command: Path(command[-1]).touch() or run(command)
    proj.profile_crf_curve(20, 30)
    assert [c.args[1:] for c in proj.ui.update_task.call_args_list] == [(point, 8) for point in range(2, 9)]
    # Only the first file of each source is used, and the results are saved with the project
    assert [Path(c[c.index("-i") + 1]).name for c in tools.named("ffmpeg")] == ["a.mkv"] * 3 + ["b.mkv"] * 4
    assert [len(model.crf_data) for model in Project.load_or_build("test").sources] == [4, 0, 4]


def test_ui_is_told_how_much_of_the_pass_is_left(make_project, monkeypatch):
    proj = make_project({"vid_src": "a.mkv"}, {"vid_src": "b.mkv"}, {"vid_src": "c.mkv"})
    monkeypatch.setattr(Project, "finalize_file", lambda self, file: None)
    for file, duration in zip(proj.files, (10, 20, 40)):
        file.duration_src = duration
        file.resolution = (1920, 1080)
    proj.files[2].vid_enc = Path("work/vid3.mkv") # from a run that was stopped
    proj.encode_files(proj.files.copy(), 20)
    assert [call.args for call in proj.ui.update_overall_progress.call_args_list] == [(0, 3, 20), (1, 3, 0), (2, 3, 0)]


def test_interrupted_save_keeps_the_previous_one(make_project, monkeypatch):
    proj = make_project()
    proj.save()
    before = Path("test.pkl").read_bytes()

    def interrupted(_, file):
        file.write(b"half a proj")
        raise KeyboardInterrupt
    monkeypatch.setattr(project_module.pickle, "dump", interrupted)
    with pytest.raises(KeyboardInterrupt):
        proj.save()
    assert Path("test.pkl").read_bytes() == before


def test_save_and_load(make_project):
    proj = make_project({"name": "Saved"})
    proj.project_state = proj.state.PROCESSING
    proj.save()
    loaded = Project.load_or_build("test")
    assert loaded.project_state is Project.state.PROCESSING
    assert loaded.files[0].name == "Saved"
    assert loaded.profile == proj.profile


def test_state_numbers_never_change():
    """Saved projects store these, so renumbering makes them load as the wrong state."""
    assert {s.name: s.value for s in Project.state} == {
        "NEW": 1, "AUDIO": 3, "SUBS": 4, "PROFILE": 5, "PROCESSING": 6, "DONE": 7}


def test_models_saved_with_a_linear_fit_are_refitted():
    old, new = Model(ModelType.LINEAR), Model(ModelType.EXPONENTIAL)
    for model in (old, new):
        for crf, bitrate in ((30, 3_800_000), (25, 7_000_000), (20, 15_300_000)):
            model.add_data_point(crf, bitrate)
    loaded = pickle.loads(pickle.dumps(old))
    assert loaded.modeltype is ModelType.EXPONENTIAL
    assert loaded.params == new.params


# --- setup -----------------------------------------------------------------

def test_directories_are_created(make_project):
    make_project().set_work_dir("nested/work")
    assert all(Path(d).is_dir() for d in ("work", "out", "fonts", "nested/work"))


def test_fonts_dir_cannot_be_the_work_dir(make_project):
    with pytest.raises(PipelineError, match="cannot be identical"):
        make_project().set_fonts_dir("work")


@pytest.mark.parametrize("num, name, expected", [
    (1, "Pilot", "01 - Pilot.mkv"),
    (100, "Pilot", "100 - Pilot.mkv"),
    (2, "Who: What/Where?", "02 - Who_ What_Where_.mkv"),
    (None, "Who: What/Where?", "Who_ What_Where_.mkv"),
])
def test_output_filename(make_project, num, name, expected):
    assert make_project({"ep_num": num, "name": name}).files[0].output_filename == expected


def test_two_movies(make_project, media, tools):
    """Neither has a number of its own to keep them apart."""
    media["b.mkv"] = media_info(audio_tracks=[audio("FLAC")], text_tracks=[text("ASS", "S_TEXT/ASS")])
    media["a.mkv"] = media["b.mkv"]
    media["aud1.mkv"] = media["aud2.mkv"] = media_info(audio_tracks=[audio("AAC", language=None)])
    media["sub1.srt"] = media["sub2.srt"] = media_info(text_tracks=[text()])
    for info in media.values():
        for track in info.audio_tracks + info.text_tracks:
            track.streamorder = None
    proj = make_project({"vid_src": "a.mkv", "name": "Alien", "ep_num": None}, {"vid_src": "b.mkv", "name": "Aliens", "ep_num": None})
    proj.scan_files()
    proj.process_audio()
    proj.extract_subs_and_fonts()
    proj.encode_files(proj.files.copy(), 20)
    written = [Path(c[-1]).name for c in tools.named("ffmpeg")]
    assert written == ["aud1.mkv", "aud2.mkv", "sub1.srt", "sub2.srt", "vid1.mkv", "vid2.mkv"]
    assert [file.final for file in proj.files] == [Path("out/Alien.mkv"), Path("out/Aliens.mkv")]
    assert [c.args for c in proj.ui.update_task.call_args_list if c.args[0] == "File"] == [("File", 1, 2), ("File", 2, 2)]


# --- cleaning up -----------------------------------------------------------

OURS = ["vid1.mkv", "vid12.mkv", "aud1.dts", "sub1.srt", "hsub1.mks", "hdrsub1.ass", "subsrc1.mks", "hardsubsrc1.mks", "start1.mka"]
THEIRS = ["movie.mkv", "vid1.mkv.bak", "my sub1.srt", "video.mkv"]


def fill_workspace():
    for name in OURS + THEIRS:
        Path("work", name).touch()
    Path("work/vid2.mkv").mkdir()


def test_the_workspace_is_cleaned_when_done(make_project, monkeypatch):
    proj = make_project()
    proj.project_state = proj.state.PROCESSING
    monkeypatch.setattr(Project, "approach_threshhold", lambda self: True)
    fill_workspace()
    proj.process_project()
    assert sorted(path.name for path in Path("work").iterdir()) == sorted(THEIRS + ["vid2.mkv"])
    # Loading it again shouldn't touch what another project is working on
    other = Path("work/vid1.mkv")
    other.touch()
    proj.process_project()
    assert other.exists()


def test_the_workspace_is_kept_until_done(make_project, monkeypatch):
    proj = make_project()
    proj.project_state = proj.state.PROCESSING
    def interrupted(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(Project, "approach_threshhold", interrupted)
    fill_workspace()
    with pytest.raises(KeyboardInterrupt):
        proj.process_project()
    assert all(Path("work", name).exists() for name in OURS)


def test_a_failed_scan_leaves_the_workspace_empty(make_project, media):
    media["video.mkv"] = media_info(audio_tracks=[audio(language=None)])
    proj = make_project()
    Path("work/subsrc1.mks").touch()
    with pytest.raises(PipelineError, match="aud_lang"):
        proj.process_project()
    assert list(Path("work").iterdir()) == []


def test_outputs_are_never_cleaned_up(make_project, monkeypatch):
    proj = make_project({"name": "vid7", "ep_num": None})
    proj.set_output_dir("work")
    proj.files[0].final = Path("work/vid7.mkv")
    proj.project_state = proj.state.PROCESSING
    monkeypatch.setattr(Project, "approach_threshhold", lambda self: True)
    Path("work/vid7.mkv").touch()
    Path("work/vid1.mkv").touch()
    proj.process_project()
    assert [path.name for path in Path("work").iterdir()] == ["vid7.mkv"]


def test_a_file_in_use_does_not_fail_the_project(make_project, monkeypatch, capsys):
    proj = make_project()
    proj.project_state = proj.state.PROCESSING
    monkeypatch.setattr(Project, "approach_threshhold", lambda self: True)
    Path("work/vid1.mkv").touch()
    def locked(self, **_):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(Path, "unlink", locked)
    proj.process_project()
    assert proj.project_state is proj.state.DONE
    assert "vid1.mkv: in use" in capsys.readouterr().out
