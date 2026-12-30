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


def test_options_can_be_left_empty():
    proj = load({"cropstring": None}, [EPISODE | {"aud_src": None, "hardsub_src": None, "hardsub_track": None}])
    assert proj.cropstring is None
    assert (proj.episodes[0].hardsub_src, proj.episodes[0].hardsub_track) == (None, None)


@pytest.mark.parametrize("config, message", [
    ({"project": {"hardsubs": True}}, r"unknown keys: \['hardsubs'\]"),
    ({"project": {"profile": None}}, r"missing required keys: \['profile'\]"),
    ({"project": {"profile": "NOPE"}}, "Unknown profile 'NOPE'"),
    ({"project": {"target_size": "NOPE"}}, "Unknown target_size 'NOPE'"),
    ({"episodes": [EPISODE | {"audtrack": 1}]}, r"unknown keys: \['audtrack'\]"),
    ({"episodes": [{"ep_num": 1}]}, r"episode entry 1 is missing required keys: \['vid_src'\]"),
    ({"episodes": [EPISODE | {"source": "dvd"}]}, "source named 'dvd'"),
    ({"sources": [{"title": "dvd"}]}, r"unknown keys: \['title'\]"),
    ({"sources": [{"name": None}]}, r"missing required keys: \['name'\]"),
    ({"sources": ["dvd"]}, "a source must be a list of 'key: value' options"),
    ({"episodes": ["video.mkv"]}, "episode entry 1 must be a list of 'key: value' options"),
    ({"episodes": [EPISODE | {"origin_src": "dvd"}]}, r"unknown keys: \['origin_src'\]"),
    ({"episodes": [EPISODE | {"self": 1}]}, r"unknown keys: \['self'\]"),
    ({"episodes": [EPISODE, EPISODE]}, "episode entry 2 has the same ep_num as an earlier one: 1"),
    ({"episodes": [EPISODE | {"ep_num": "1"}]}, "ep_num has to be a whole number"),
    ({"episodes": [EPISODE | {"ep_num": 1.5}]}, "ep_num has to be a whole number"),
    ({"episodes": [EPISODE | {"aud_track": -1}]}, "aud_track has to be a whole number"),
    ({"episodes": [EPISODE | {"sub_track": True}]}, "sub_track has to be a whole number"),
    ({"episodes": [EPISODE | {"vid_src": 24}]}, "vid_src has to be text"),
    ({"project": {"hdr": "false"}}, "hdr has to be true or false"),
    ({"project": {"cropstring": 414864020}}, "cropstring has to be text"), # an unquoted 1920:40:0:20
    ({"project": {"target_size": 25_000_000_000}}, "Unknown target_size 25000000000, expected one of: BD_SIZE, BD_DL_SIZE"),
    ({"project": {"target_size": "THRESHHOLD"}}, "Unknown target_size 'THRESHHOLD'"),
    ({"project": {"profile": "BD_SIZE"}}, "Unknown profile 'BD_SIZE', expected one of: BDP_S3700, UBP_X700"),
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
