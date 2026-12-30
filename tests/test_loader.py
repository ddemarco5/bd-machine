from pathlib import Path

import pytest
import yaml

import constants
from errors import PipelineError
from project_loader import build_project_from_yaml

REQUIRED = {"work_dir": "work", "output_dir": "out", "fonts_dir": "fonts", "profile": "UBP_X700"}
FILE = {"vid_src": "video.mkv", "name": "Pilot"}


def load(project=(), files=(FILE,)):
    config = {"project": REQUIRED | dict(project), "files": list(files)}
    Path("show.yaml").write_text(yaml.dump(config), encoding="utf-8")
    return build_project_from_yaml("show.yaml")


def test_minimal_project():
    proj = load()
    assert proj.name == "show"
    assert proj.profile is constants.UBP_X700
    assert proj.TARGET_SIZE == constants.BD_SIZE
    assert [e.vid_src for e in proj.files] == [Path("video.mkv")]


def test_optional_settings():
    proj = load({"target_size": "BD_DL_SIZE", "hdr": True, "hardsub": True, "encode_aud": True,
                 "cropstring": "1:2:3:4", "scalestring": "1920:-2", "videotune": "film"})
    assert proj.TARGET_SIZE == constants.BD_DL_SIZE
    assert proj.hdr and proj.hardsub_all and proj.encode_aud
    assert (proj.cropstring, proj.scalestring, proj.videotune) == ("1:2:3:4", "1920:-2", "film")


def test_file_options():
    [file] = load(files=[
        FILE | {"source": 2, "aud_track": 1, "sub_track": 2, "hardsub_track": 0, "aud_lang": "pt-BR", "sub_lang": "ja"}]).files
    assert (file.name, file.source, file.aud_track, file.sub_track, file.hardsub_track, file.aud_lang, file.sub_lang) == ("Pilot", 1, 1, 2, 0, "pt-BR", "ja")


def test_sources_are_counted_from_1_and_optional():
    proj = load(files=[FILE | {"ep_num": 1}, FILE | {"ep_num": 2, "source": 3}, FILE | {"ep_num": 3, "source": 1}])
    assert [file.source for file in proj.files] == [0, 2, 0]
    assert len(proj.sources) == 3


def test_hdr_is_left_to_the_profile_unless_set():
    proj = load(files=[FILE, FILE | {"name": "SDR", "hdr": False}])
    assert proj.hdr is None
    assert [file.hdr for file in proj.files] == [None, False]


def test_options_can_be_left_empty():
    proj = load({"cropstring": None, "hdr": None}, [FILE | {"ep_num": None, "aud_src": None, "hardsub_src": None, "hardsub_track": None}])
    assert proj.cropstring is None
    assert (proj.files[0].hardsub_src, proj.files[0].hardsub_track) == (None, None)


@pytest.mark.parametrize("config, message", [
    ({"project": {"hardsubs": True}}, r"unknown keys: \['hardsubs'\]"),
    ({"project": {"profile": None}}, r"missing required keys: \['profile'\]"),
    ({"project": {"profile": "NOPE"}}, "Unknown profile 'NOPE'"),
    ({"project": {"target_size": "NOPE"}}, "Unknown target_size 'NOPE'"),
    ({"files": [FILE | {"audtrack": 1}]}, r"unknown keys: \['audtrack'\]"),
    ({"files": [{"ep_num": 1}]}, r"file entry 1 is missing required keys: \['vid_src', 'name'\]"),
    ({"files": [FILE | {"name": " "}]}, "name can't be empty"),
    ({"files": [FILE | {"name": 1917}]}, "name has to be text, put quotes around it"),
    ({"files": []}, "'files' must be a list with at least one file"),
    ({"files": [FILE | {"source": "dvd"}]}, "source has to be a whole number"),
    ({"files": [FILE | {"source": 0}]}, "source is counted from 1"),
    ({"files": ["video.mkv"]}, "file entry 1 must be a list of 'key: value' options"),
    ({"files": [FILE | {"self": 1}]}, r"unknown keys: \['self'\]"),
    ({"files": [FILE, FILE | {"name": "PILOT"}]}, "file entry 2 has the same ep_num or output filename as entry 1"),
    ({"files": [FILE | {"ep_num": 1}, FILE | {"ep_num": 1, "name": "Other"}]}, "same ep_num or output filename as entry 1: '01 - Other' and '01 - Pilot'"),
    ({"files": [FILE | {"ep_num": "1"}]}, "ep_num has to be a whole number"),
    ({"files": [FILE | {"ep_num": 1.5}]}, "ep_num has to be a whole number"),
    ({"files": [FILE | {"aud_track": -1}]}, "aud_track has to be a whole number"),
    ({"files": [FILE | {"sub_track": True}]}, "sub_track has to be a whole number"),
    ({"files": [FILE | {"vid_src": 24}]}, "vid_src has to be text"),
    ({"project": {"hdr": "false"}}, "hdr has to be true or false"),
    ({"files": [FILE | {"aud_lang": False}]}, "aud_lang has to be text"), # an unquoted no, for Norwegian
    ({"files": [FILE | {"sub_track": "nope"}]}, "sub_track has to be a whole number"),
    ({"files": [FILE | {"sub_lang": False}]}, "sub_lang has to be text"),
    ({"files": [FILE | {"hdr": "false"}]}, "hdr has to be true or false"),
    ({"project": {"cropstring": 414864020}}, "cropstring has to be text"), # an unquoted 1920:40:0:20
    ({"project": {"target_size": 25_000_000_000}}, "Unknown target_size 25000000000, expected one of: BD_SIZE, BD_DL_SIZE"),
    ({"project": {"target_size": "THRESHHOLD"}}, "Unknown target_size 'THRESHHOLD'"),
    ({"project": {"profile": "BD_SIZE"}}, "Unknown profile 'BD_SIZE', expected one of: BDP_S3700, UBP_X700"),
])
def test_mistakes_are_explained(config, message):
    with pytest.raises(PipelineError, match=message):
        load(**config)


def test_movies_do_not_need_a_number():
    proj = load(files=[FILE | {"name": "Alien"}, FILE | {"name": "Aliens"}, FILE | {"name": "Extra", "ep_num": 7}])
    assert [file.output_filename for file in proj.files] == ["Alien.mkv", "Aliens.mkv", "07 - Extra.mkv"]
    assert [file.number for file in proj.files] == [1, 2, 3]


@pytest.mark.parametrize("project, files, changes", [
    ({"target_size": "BD_DL_SIZE"}, [FILE], ["project: target_size was not set, and is now 'BD_DL_SIZE'"]),
    ({"hardsub": False}, [FILE], ["project: hardsub was True, and is now False"]),
    ({"hardsub": None}, [FILE], ["project: hardsub was True, and is now not set"]),
    ({}, [FILE | {"name": "Other", "sub_track": 0}],
     ["file entry 1: name was 'Pilot', and is now 'Other'", "file entry 1: sub_track was not set, and is now 0"]),
    ({}, [FILE, FILE | {"name": "Two"}], ["file entry 2: vid_src was not set, and is now 'video.mkv'",
                                          "file entry 2: name was not set, and is now 'Two'"]),
])
def test_a_changed_config_is_not_resumed(project, files, changes):
    load({"hardsub": True}).save()
    before = Path("show.pkl").read_bytes()
    with pytest.raises(PipelineError) as error:
        load({"hardsub": True} | project, files)
    lines = str(error.value).splitlines()
    assert sorted(lines[1:-1]) == sorted(f"  - {change}" for change in changes)
    assert f"delete {Path('show.pkl').absolute()}" in lines[-1]
    assert Path("show.pkl").read_bytes() == before
    Path("show.pkl").unlink()
    load({"hardsub": True} | {key: value for key, value in project.items() if value is not None}, files)


def test_only_the_options_have_to_match():
    load().save()
    Path("show.yaml").write_text("""# a comment
files: [{name: "Pilot", vid_src: 'video.mkv', ep_num: }]
project: {profile: UBP_X700, fonts_dir: fonts, output_dir: out, work_dir: work, hdr: null}
""", encoding="utf-8")
    assert len(build_project_from_yaml("show.yaml").files) == 1


def test_projects_saved_before_configs_were(capsys):
    proj = load()
    proj.config = None
    proj.save()
    again = load({"hardsub": True})
    assert "can't be detected" in capsys.readouterr().out
    again.save()
    with pytest.raises(PipelineError, match="hardsub was True, and is now not set"):
        load()


def test_files_are_not_added_again_when_resuming():
    files = [FILE | {"name": "Alien"}, FILE | {"name": "Extra", "ep_num": 7}]
    load(files=files).save()
    assert [file.number for file in load(files=files).files] == [1, 2]


@pytest.mark.parametrize("section, message", [("episodes", "now called 'files'"), ("sources", r"unknown keys: \['sources'\]")])
def test_old_sections_are_explained(section, message):
    Path("old.yaml").write_text(yaml.dump({"project": REQUIRED, section: [FILE]}), encoding="utf-8")
    with pytest.raises(PipelineError, match=message):
        build_project_from_yaml("old.yaml")


def test_example_is_valid():
    example = Path(__file__).parent.parent / "example.yaml"
    assert len(build_project_from_yaml(example).files) == 2


@pytest.mark.parametrize("change", [{"video_max_bitrate": None}, {"audio_codec": ...}, {"hdr": ...}, {"pixel_format": "yuv420p"}])
def test_incomplete_profiles_are_rejected(change):
    fields = vars(constants.UBP_X700) | change
    with pytest.raises((TypeError, ValueError)):
        constants.PlayerProfile(**{k: v for k, v in fields.items() if v is not ...})


@pytest.mark.parametrize("value, expected", [("none", "none"), (None, None), (0, 0)])
def test_subtitles_are_optional(value, expected):
    assert load(files=[FILE | {"sub_track": value}]).files[0].sub_track == expected


@pytest.mark.parametrize("content, problem", [
    (None, "Can't open config.yaml: No such file"),
    (b'vid_src: "C:\\Movies"', "(?s)isn't valid YAML.*single quotes.*line 1"),
    (b"name: caf\xe9", "isn't saved as UTF-8"),
])
def test_unreadable_configs(content, problem):
    if content is not None:
        Path("config.yaml").write_bytes(content)
    with pytest.raises(PipelineError, match=problem):
        build_project_from_yaml("config.yaml")
