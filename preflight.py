"""Checks to run before starting (or resuming) a project, so that a missing tool
or file shows up straight away instead of hours into an encode."""

import shutil
import subprocess
import tempfile
from pathlib import Path

from pymediainfo import MediaInfo

from errors import PipelineError

# Every external program that commands.py runs, and what provides it
TOOLS = {
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffmpeg",
    "mkvmerge": "MKVToolNix",
    "mkvextract": "MKVToolNix",
    "mkvpropedit": "MKVToolNix",
}


def run_preflight(project) -> None:
    """Raise a PipelineError listing everything that would stop `project`."""
    if project.project_state is project.state.DONE:
        return
    problems = (_check_tools(project.profile, project.ui) + _check_files(project.files) + _check_outputs(project)
                + _check_workspace(project) + _check_hdr(project) + _check_languages(project.files))
    if problems:
        raise PipelineError("\n".join(["Can't start the project:", *(f"  - {p}" for p in problems)]))
    print("Preflight checks passed")


def _check_tools(profile, ui) -> list:
    problems = [f"{tool} wasn't found, install {package} and make sure it's on the PATH"
                for tool, package in TOOLS.items() if not shutil.which(tool)]
    if not MediaInfo.can_parse():
        problems.append("the MediaInfo library couldn't be loaded, install libmediainfo")
    if shutil.which("ffmpeg"):
        problems += _check_encoder(profile.video_codec, ui)
    return problems


def _check_encoder(codec, ui) -> list:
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
    for line in result.stdout.splitlines():
        ui.log_tool(line)
    return [f"ffmpeg can't encode with {codec} on this machine, its output is in the log above"]


def _check_hdr(project) -> list:
    files = [file.title for file in project.files if project.keeps_hdr(file)]
    if project.profile.is_10_bit or not files:
        return []
    return [f"HDR needs 10-bit video, which the profile doesn't use. Remove 'hdr: true' for: {', '.join(files)}"]


def _check_languages(files) -> list:
    """mkvmerge only complains about these once the video has been encoded."""
    wanted = [(file.title, option, getattr(file, option)) for file in files for option in ("aud_lang", "sub_lang")]
    languages = {lang for _, _, lang in wanted if lang}
    if not languages or not shutil.which("mkvmerge"):
        return []
    # It accepts more than it lists, so try them out on a tiny subtitle file
    with tempfile.TemporaryDirectory() as folder:
        subs = Path(folder) / "test.srt"
        subs.write_text("1\n00:00:00,000 --> 00:00:01,000\ntest\n", encoding="utf-8")
        invalid = {lang for lang in languages if subprocess.run(
            ["mkvmerge", "-o", subs.with_suffix(".mkv"), "--language", f"0:{lang}", subs],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode > 1}
    return [f"{title}: {option} '{lang}' isn't a language code, use one like 'eng', 'ja' or 'pt-BR'"
            for title, option, lang in wanted if lang in invalid]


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


def _check_workspace(project) -> list:
    """Leftovers of another project have the same names as our own files."""
    if project.project_state is not project.state.NEW:
        return [] # we're resuming, so they're ours
    # The other directories can be inside of it
    allowed = [path for folder in (project.outputdir, project.fonts_dir) for path in (folder.absolute(), *folder.absolute().parents)]
    found = sorted(path.name for path in project.workdir.absolute().iterdir() if path not in allowed)
    if not found:
        return []
    names = ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    return [f"the workspace {project.workdir.absolute()} has to be empty, but contains {names}. If that's from a project you "
            "still want to finish, run that one first. Otherwise empty it, or use another work_dir"]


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
