"""Build a Project from a YAML config file.

Schema (see example.yaml):

    project:
      work_dir: <path>         # required
      output_dir: <path>       # required
      fonts_dir: <path>        # required
      profile: <str>           # required, name of a PlayerProfile in `constants` (e.g. "UBP_X700")
      hdr: <bool>              # optional, default False
      hardsub: <bool>          # optional, default False
      encode_aud: <bool>       # optional
      target_size: <str>       # optional, name of a constants attr (e.g. "BD_SIZE", "BD_DL_SIZE")
      cropstring: <str>        # optional
      scalestring: <str>       # optional
      videotune: <str>         # optional

    sources:                   # optional; if omitted a default source is auto-created
      - name: <str>

    episodes:
      - ep_num: <int>          # required
        vid_src: <path>        # required
        name: <str>            # optional
        source: <str>          # optional, must match a name under `sources:`
        aud_track: <int>       # optional, default 0
        sub_track: <int>       # optional, default 0
        aud_src: <path>        # optional
        sub_src: <path>        # optional

Project-level settings not covered above stay at the Project class defaults.
"""

import inspect
from pathlib import Path

import yaml

import constants
from episode import Episode
from errors import PipelineError
from project import Project


def _resolve_constant(kind, name):
    resolved = getattr(constants, name, None)
    if resolved is None:
        raise PipelineError(f"Unknown {kind} '{name}' (no such attribute in constants.py)")
    return resolved


def _as_is(value):
    return value


# Optional `project:` keys -> (Project attribute, conversion). Keys left out of
# the YAML keep the Project's current value.
OPTIONAL_SETTINGS = {
    "target_size": ("TARGET_SIZE", lambda name: _resolve_constant("target_size", name)),
    "hdr": ("hdr", bool),
    "hardsub": ("hardsub_all", bool),
    "encode_aud": ("encode_aud", bool),
    "cropstring": ("cropstring", _as_is),
    "scalestring": ("scalestring", _as_is),
    "videotune": ("videotune", _as_is),
}
REQUIRED_SETTINGS = ("work_dir", "output_dir", "fonts_dir", "profile")
PROJECT_KEYS = {*REQUIRED_SETTINGS, *OPTIONAL_SETTINGS}


def _require(cfg, keys, where):
    missing = [k for k in keys if cfg.get(k) is None]
    if missing:
        raise PipelineError(f"{where} is missing required keys: {missing}")


def build_project_from_yaml(yaml_path, ui_manager=None):
    """Parse `yaml_path` and return a configured (but un-processed) Project."""
    yaml_path = Path(yaml_path)

    # Validate file extension
    if yaml_path.suffix.lower() not in ('.yaml', '.yml'):
        raise PipelineError(f"{yaml_path}: not a YAML file (expected .yaml or .yml extension)")

    with yaml_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    if not isinstance(config, dict):
        raise PipelineError(f"{yaml_path}: top-level YAML must be a mapping")

    proj_cfg = config.get("project")
    if not proj_cfg:
        raise PipelineError(f"{yaml_path}: missing required 'project' section")

    unknown = set(proj_cfg) - PROJECT_KEYS
    if unknown:
        raise PipelineError(f"{yaml_path}: 'project' has unknown keys: {sorted(unknown)}")
    _require(proj_cfg, REQUIRED_SETTINGS, f"{yaml_path}: 'project'")

    episodes_cfg = config.get("episodes") or []
    if not isinstance(episodes_cfg, list):
        raise PipelineError(f"{yaml_path}: 'episodes' must be a list")

    sources_cfg = config.get("sources") or []
    if not isinstance(sources_cfg, list):
        raise PipelineError(f"{yaml_path}: 'sources' must be a list")

    # --- Project-level setup (mirrors setup_and_run_project) ---
    # Use the YAML filename (without extension) as the project name.
    name = yaml_path.stem
    proj = Project.load_or_build(name, ui_manager=ui_manager)

    proj.set_work_dir(proj_cfg["work_dir"])
    proj.set_output_dir(proj_cfg["output_dir"])
    proj.set_fonts_dir(proj_cfg["fonts_dir"])
    proj.profile = _resolve_constant("profile", proj_cfg["profile"])

    for key, (attr, convert) in OPTIONAL_SETTINGS.items():
        if key in proj_cfg:
            setattr(proj, attr, convert(proj_cfg[key]))

    # --- Sources ---
    for src in sources_cfg:
        _require(src, ["name"], f"{yaml_path}: a source")
        proj.add_source(src["name"])

    # --- Episodes ---
    # Build Episode instances directly from each YAML entry and hand them to
    # the project. The accepted keys are derived from Episode.__init__'s
    # signature so adding a new field to Episode is picked up here
    # automatically — no Project.add_episode passthrough to keep in sync.
    ep_params = set(inspect.signature(Episode.__init__).parameters)
    # Handled explicitly below / already required positional args.
    reserved = {"self", "ep_num", "vid_src", "origin_src"}
    yaml_only = {"source"}  # YAML aliases that map to a different ctor kwarg
    for i, ep in enumerate(episodes_cfg, start=1):
        _require(ep, ["ep_num", "vid_src"], f"{yaml_path}: episode entry {i}")
        unknown = set(ep) - ep_params - yaml_only - {"ep_num", "vid_src"}
        if unknown:
            raise PipelineError(
                f"{yaml_path}: episode {ep.get('ep_num')!r} has unknown keys: {sorted(unknown)}"
            )
        kwargs = {k: v for k, v in ep.items() if k in ep_params and k not in reserved}
        origin_src = proj.get_source(ep["source"]) if "source" in ep else None
        episode = Episode(ep["ep_num"], origin_src, ep["vid_src"], **kwargs)
        proj.add_episode(episode)

    return proj
