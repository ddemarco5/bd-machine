"""Checks to run before starting (or resuming) a project, so that a missing tool
or file shows up straight away instead of hours into an encode."""

import shutil
import subprocess

from pymediainfo import MediaInfo

from errors import PipelineError

# Every external program that commands.py runs, and what provides it
TOOLS = {
    "ffmpeg": "ffmpeg",
    "mkvmerge": "MKVToolNix",
    "mkvextract": "MKVToolNix",
    "mkvpropedit": "MKVToolNix",
}


def run_preflight(project) -> None:
    """Raise a PipelineError listing everything that would stop `project`."""
    if project.project_state is project.state.DONE:
        return
    problems = _check_tools(project.profile) + _check_files(project.episodes)
    if problems:
        raise PipelineError("\n".join(["Can't start the project:", *(f"  - {p}" for p in problems)]))
    print("Preflight checks passed")


def _check_tools(profile) -> list:
    problems = [f"{tool} wasn't found, install {package} and make sure it's on the PATH"
                for tool, package in TOOLS.items() if not shutil.which(tool)]
    if not MediaInfo.can_parse():
        problems.append("the MediaInfo library couldn't be loaded, install libmediainfo")
    if shutil.which("ffmpeg"):
        problems += _check_encoder(profile.video_codec)
    return problems


def _check_encoder(codec) -> list:
    """Encode a single frame. This covers ffmpeg builds without the encoder as
    well as hardware encoders that can't use the GPU."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error",
         "-f", "lavfi", "-i", "color=size=640x360",
         "-frames:v", "1",
         "-c:v", codec,
         "-f", "null", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace")
    if result.returncode == 0:
        return []
    print(result.stdout)
    return [f"ffmpeg can't encode with {codec} on this machine, its output is in the log above"]


def _check_files(episodes) -> list:
    """Check the files that the rest of the project still has to read."""
    problems = []
    for e in episodes:
        # Once a stream has been extracted or encoded we read that instead of its source
        needed = [e.vid_src, e.aud_enc or e.aud_src, e.sub_enc or e.sub_src, e.hardsub_enc or e.hardsub_src]
        # Streams often share a file, only report it once
        for path in dict.fromkeys(p for p in needed if p):
            if not path.is_file():
                problems.append(f"episode {e.ep_num}: {path} doesn't exist")
    return problems
