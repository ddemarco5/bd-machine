"""Shared fakes. The fast tests never touch real media: `tools` stands in for
ffmpeg and MKVToolNix, and `media` for what MediaInfo reports about a file."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import project as project_module
from episode import Episode
from project import Project
from ui_redirector import FFmpegOutputHandler


def audio(format="AC-3", other=None, profile=None):
    return SimpleNamespace(format=format, other_format=[other or format], format_profile=profile, stream_size=1000)


def text(format="UTF-8", codec_id="S_TEXT/UTF8"):
    return SimpleNamespace(format=format, codec_id=codec_id)


def media_info(audio_tracks=None, text_tracks=(), attachments=None, bit_rate=5_000_000, file_size=1000, **video):
    video = {"duration": 60_000, "hdr_format": None, "hdr_format_profile": None, "scan_type": None,
             "framerate_num": None, "framerate_den": None, "bit_rate": bit_rate} | video
    return SimpleNamespace(
        tracks=[SimpleNamespace(attachments=attachments, file_size=file_size)],
        video_tracks=[SimpleNamespace(**video)],
        audio_tracks=[audio()] if audio_tracks is None else audio_tracks,
        text_tracks=list(text_tracks))


class FakeTools:
    """Records every external command, and returns `exit_codes[tool]` or 0."""
    def __init__(self):
        self.commands = []
        self.exit_codes = {}

    def run(self, command):
        self.commands.append(command)
        return self.exit_codes.get(command[0], 0)

    def named(self, tool):
        return [c for c in self.commands if c[0] == tool]


class FakeMedia(dict):
    """Maps file names to the media_info() they report. Others get a plain file."""
    def __init__(self):
        super().__init__()
        self.parsed = []

    def parse(self, path):
        self.parsed.append(Path(path).name)
        return self.get(Path(path).name) or media_info()


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path, monkeypatch):
    """Projects save themselves to the current directory, so keep that out of the repo."""
    monkeypatch.chdir(tmp_path)
    # scan_episodes waits for the user to confirm
    monkeypatch.setattr("builtins.input", lambda *_: "")


@pytest.fixture
def tools(monkeypatch):
    fake = FakeTools()
    monkeypatch.setattr(FFmpegOutputHandler, "run_command", lambda self, command, shell=False: fake.run(command))
    return fake


@pytest.fixture
def media(monkeypatch):
    fake = FakeMedia()
    monkeypatch.setattr(project_module, "MediaInfo", SimpleNamespace(parse=fake.parse))
    return fake


@pytest.fixture
def make_project(tools, media):
    """Build a Project with one Episode per dict of Episode arguments."""
    def make(*episodes, **settings):
        proj = Project("test", ui_manager=MagicMock())
        proj.set_work_dir("work")
        proj.set_output_dir("out")
        proj.set_fonts_dir("fonts")
        for name, value in settings.items():
            assert hasattr(proj, name), name
            setattr(proj, name, value)
        for i, kwargs in enumerate(episodes or [{}], start=1):
            proj.add_episode(Episode(**{"ep_num": i, "origin_src": None, "vid_src": "video.mkv", "name": "Pilot"} | kwargs))
        return proj
    return make
