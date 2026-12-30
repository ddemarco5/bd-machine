from pathlib import Path
from types import SimpleNamespace

import pytest

import constants
import preflight
from errors import PipelineError


@pytest.fixture
def machine(monkeypatch):
    """A machine with everything installed, for tests to take things away from."""
    state = SimpleNamespace(tools=set(preflight.TOOLS), mediainfo=True, encoder_exit_code=0)
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: tool if tool in state.tools else None)
    monkeypatch.setattr(preflight.MediaInfo, "can_parse", lambda: state.mediainfo)
    monkeypatch.setattr(preflight.subprocess, "run",
                        lambda *_, **__: SimpleNamespace(returncode=state.encoder_exit_code, stdout="no capable devices"))
    Path("video.mkv").touch()
    return state


def test_everything_present(machine, make_project):
    preflight.run_preflight(make_project())


def test_all_problems_are_listed_together(machine, make_project):
    machine.tools = {"ffmpeg"}
    machine.mediainfo = False
    machine.encoder_exit_code = 1
    with pytest.raises(PipelineError) as error:
        preflight.run_preflight(make_project({"aud_src": "gone.mka"}))
    for expected in ("mkvmerge", "mkvextract", "mkvpropedit", "MediaInfo", "hevc_nvenc", "gone.mka"):
        assert expected in str(error.value)
    assert "video.mkv" not in str(error.value)


def test_missing_ffmpeg(machine, make_project):
    machine.tools.remove("ffmpeg")
    with pytest.raises(PipelineError, match="ffmpeg wasn't found"):
        preflight.run_preflight(make_project())


def test_resuming_needs_the_extracted_file_not_its_source(machine, make_project):
    proj = make_project({"aud_src": "gone.mka"})
    proj.project_state = proj.state.SUBS
    proj.files[0].aud_enc = Path("work/aud1.dts")
    with pytest.raises(PipelineError, match="aud1.dts doesn't exist"):
        preflight.run_preflight(proj)
    Path("work/aud1.dts").touch()
    preflight.run_preflight(proj)


def test_the_workspace_has_to_be_empty(machine, make_project):
    proj = make_project()
    for i in range(1, 8):
        Path(f"work/vid{i}.mkv").touch()
    with pytest.raises(PipelineError, match=r"has to be empty, but contains vid1.mkv, .*vid5.mkv and 2 more\. "):
        preflight.run_preflight(proj)
    proj.project_state = proj.state.PROCESSING # these are its own
    preflight.run_preflight(proj)


def test_other_directories_can_be_in_the_workspace(machine, make_project):
    proj = make_project()
    proj.set_fonts_dir("work/fonts")
    proj.set_output_dir("work/some/output")
    preflight.run_preflight(proj)
    Path("work/other").mkdir()
    with pytest.raises(PipelineError, match="contains other\\. "):
        preflight.run_preflight(proj)


def test_sources_are_never_replaced(machine, make_project):
    movies = [{"vid_src": "out/Alien.mkv", "name": "Aliens", "ep_num": None}, {"name": "Alien", "ep_num": None}]
    proj = make_project(*movies)
    Path("out/Alien.mkv").touch()
    with pytest.raises(PipelineError, match="Alien: the output would replace the source"):
        preflight.run_preflight(proj)
    proj.files[1].name = "Alien 1979"
    Path("out/Alien 1979.mkv").touch() # from an earlier pass
    preflight.run_preflight(proj)


def test_hdr_needs_a_10_bit_profile(machine, make_project):
    proj = make_project({"name": "One", "hdr": True}, {"name": "Two"}, profile=constants.BDP_S3700)
    with pytest.raises(PipelineError, match="HDR needs 10-bit video.* for: 01 - One$"):
        preflight.run_preflight(proj)
    proj.files[0].hdr = None
    preflight.run_preflight(proj)


def test_languages_are_checked_before_encoding(machine, make_project, monkeypatch):
    def run(command, **_):
        rejected = command[0] == "mkvmerge" and "0:english" in command
        return SimpleNamespace(returncode=2 if rejected else 0, stdout="")
    monkeypatch.setattr(preflight.subprocess, "run", run)
    with pytest.raises(PipelineError) as error:
        preflight.run_preflight(make_project({"name": "One", "aud_lang": "english"}, {"name": "Two", "aud_lang": "eng"}, {"name": "Three"},
                                            {"name": "Four", "aud_lang": "eng", "sub_lang": "english"}))
    assert "01 - One: aud_lang 'english' isn't a language code" in str(error.value)
    assert "04 - Four: sub_lang 'english' isn't a language code" in str(error.value)
    assert "Four: aud_lang" not in str(error.value)
    assert "Two" not in str(error.value) and "Three" not in str(error.value)


def test_finished_projects_are_skipped(machine, make_project):
    machine.tools.clear()
    proj = make_project({"vid_src": "gone.mkv"})
    proj.project_state = proj.state.DONE
    preflight.run_preflight(proj)
