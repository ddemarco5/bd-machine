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
    problems = _check_tools(project.profile) + _check_files(project.files) + _check_outputs(project)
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


def _check_outputs(project) -> list:
    """Check that we won't write over the files we were given."""
    sources = {path for file in project.files
               for path in (file.vid_src, file.aud_src, file.sub_src, file.hardsub_src) if path and path.exists()}
    problems = []
    for file in project.files:
        output = project.outputdir / file.output_filename
        if output.exists() and any(output.samefile(source) for source in sources):
            problems.append(f"{file.title}: the output would replace the source file {output}, "
                            "change its name or the output_dir")
    return problems


def _check_files(files) -> list:
    """Check the files that the rest of the project still has to read."""
    problems = []
    for file in files:
        # Once a stream has been extracted or encoded we read that instead of its source
        needed = [file.vid_src, file.aud_enc or file.aud_src, file.sub_enc or file.sub_src, file.hardsub_enc or file.hardsub_src]
        # Streams often share a file, only report it once
        for path in dict.fromkeys(p for p in needed if p):
            if not path.is_file():
                problems.append(f"{file.title}: {path} doesn't exist")
    return problems
