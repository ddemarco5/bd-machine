"""Shared fakes. The fast tests never touch real media: `tools` stands in for
ffmpeg and MKVToolNix, and `media` for what MediaInfo reports about a file."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import commands
import project as project_module
from media_file import MediaFile
from project import Project


def audio(format="AC-3", other=None, profile=None, language="en"):
    return SimpleNamespace(format=format, other_format=[other or format], format_profile=profile, stream_size=1000,
                           language=language, streamorder=None)


def text(format="UTF-8", codec_id="S_TEXT/UTF8", language=None):
    return SimpleNamespace(format=format, codec_id=codec_id, language=language, streamorder=None)


def media_info(audio_tracks=None, text_tracks=(), attachments=None, bit_rate=5_000_000, file_size=1000, **video):
    video = {"duration": 60_000, "hdr_format": None, "hdr_format_profile": None, "transfer_characteristics": None, "scan_type": None,
             "framerate_num": None, "framerate_den": None, "bit_rate": bit_rate, "width": 1920, "height": 1080} | video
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
        self.audio_offset = self.audio_start = 0 # in ms, None if unknown

    def parse(self, path):
        self.parsed.append(Path(path).name)
        return self.get(Path(path).name) or media_info()


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path, monkeypatch):
    """Projects save themselves to the current directory, so keep that out of the repo."""
    monkeypatch.chdir(tmp_path)
    # scan_files waits for the user to confirm
    monkeypatch.setattr("builtins.input", lambda *_: "")


@pytest.fixture
def tools(monkeypatch):
    fake = FakeTools()
    monkeypatch.setattr(commands, "run_tool", lambda command, on_line, on_progress=None: fake.run(command))
    return fake


@pytest.fixture
def media(monkeypatch):
    fake = FakeMedia()
    monkeypatch.setattr(project_module, "MediaInfo", SimpleNamespace(parse=fake.parse))
    monkeypatch.setattr(project_module, "read_audio_offset", lambda *_: fake.audio_offset)
    monkeypatch.setattr(project_module, "read_muxed_audio_start", lambda *_: fake.audio_start)
    return fake


@pytest.fixture
def make_project(tools, media):
    """Build a Project with one MediaFile per dict of MediaFile arguments."""
    def make(*files, **settings):
        proj = Project("test", ui_manager=MagicMock())
        proj.set_work_dir("work")
        proj.set_output_dir("out")
        proj.set_fonts_dir("fonts")
        for name, value in settings.items():
            assert hasattr(proj, name), name
            setattr(proj, name, value)
        for i, kwargs in enumerate(files or [{}], start=1):
            proj.add_file(MediaFile(**{"ep_num": i, "vid_src": "video.mkv", "name": "Pilot"} | kwargs))
        return proj
    return make
