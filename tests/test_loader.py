from pathlib import Path

import pytest
import yaml

import constants
from errors import PipelineError
from project_loader import build_project_from_yaml

REQUIRED = {"work_dir": "work", "output_dir": "out", "fonts_dir": "fonts", "profile": "UBP_X700"}
EPISODE = {"ep_num": 1, "vid_src": "video.mkv"}


def load(project=(), episodes=(EPISODE,), sources=()):
    config = {"project": REQUIRED | dict(project), "episodes": list(episodes), "sources": list(sources)}
    Path("show.yaml").write_text(yaml.dump(config), encoding="utf-8")
    return build_project_from_yaml("show.yaml")


def test_minimal_project():
    proj = load()
    assert proj.name == "show"
    assert proj.profile is constants.UBP_X700
    assert proj.TARGET_SIZE == constants.BD_SIZE
    assert [e.vid_src for e in proj.episodes] == [Path("video.mkv")]


def test_optional_settings():
    proj = load({"target_size": "BD_DL_SIZE", "hdr": True, "hardsub": True, "encode_aud": True,
                 "cropstring": "1:2:3:4", "scalestring": "1920:-2", "videotune": "film"})
    assert proj.TARGET_SIZE == constants.BD_DL_SIZE
    assert proj.hdr and proj.hardsub_all and proj.encode_aud
    assert (proj.cropstring, proj.scalestring, proj.videotune) == ("1:2:3:4", "1920:-2", "film")


def test_episode_options():
    [ep] = load(sources=[{"name": "bluray"}], episodes=[
        EPISODE | {"name": "Pilot", "source": "bluray", "aud_track": 1, "sub_track": 2, "hardsub_track": 0}]).episodes
    assert (ep.ep_name, ep.source.name, ep.aud_track, ep.sub_track, ep.hardsub_track) == ("Pilot", "bluray", 1, 2, 0)


@pytest.mark.parametrize("config, message", [
    ({"project": {"hardsubs": True}}, r"unknown keys: \['hardsubs'\]"),
    ({"project": {"profile": None}}, r"missing required keys: \['profile'\]"),
    ({"project": {"profile": "NOPE"}}, "Unknown profile 'NOPE'"),
    ({"project": {"target_size": "NOPE"}}, "Unknown target_size 'NOPE'"),
    ({"episodes": [EPISODE | {"audtrack": 1}]}, r"unknown keys: \['audtrack'\]"),
    ({"episodes": [{"ep_num": 1}]}, r"episode entry 1 is missing required keys: \['vid_src'\]"),
    ({"episodes": [EPISODE | {"source": "dvd"}]}, "source named 'dvd'"),
    ({"sources": [{"title": "dvd"}]}, r"missing required keys: \['name'\]"),
])
def test_mistakes_are_explained(config, message):
    with pytest.raises(PipelineError, match=message):
        load(**config)


def test_example_is_valid():
    example = Path(__file__).parent.parent / "example.yaml"
    assert len(build_project_from_yaml(example).episodes) == 2


@pytest.mark.parametrize("change", [{"video_max_bitrate": None}, {"audio_codec": ...}])
def test_incomplete_profiles_are_rejected(change):
    fields = vars(constants.UBP_X700) | change
    with pytest.raises((TypeError, ValueError)):
        constants.PlayerProfile(**{k: v for k, v in fields.items() if v is not ...})
