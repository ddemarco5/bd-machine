"""The search for the CRF (or bitrate) that fills the disc, run against made-up
discs where size follows a known curve."""

import math
from pathlib import Path

import pytest

import constants
from errors import PipelineError
from models import Model, ModelType
from project import Project
from ui import PlainUI

MINUTE = 60_000


class Disc:
    """Replaces encoding with a formula giving the fraction we're off target by."""
    def __init__(self, proj, percent_off):
        self.tried = []
        proj.total_duration = proj.total_duration or 120 * MINUTE

        def encode_files(queue, crf):
            self.tried.append(float(crf))
            queue.clear()

        def check_size(_=None):
            off = percent_off(self.tried[-1])
            proj.total_project_size = proj.TARGET_SIZE * (1 + off)
            return off

        proj.encode_files = encode_files
        proj.check_size_threshhold = check_size
        proj.project_state = proj.state.PROCESSING
        proj.save = lambda: None


def steep(k, ideal):
    return lambda crf: math.exp(-k * (crf - ideal)) - 1


# 0.39 is the slope measured near the target of a real two hour 4k encode
@pytest.mark.parametrize("k", [0.12, 0.16, 0.25, 0.39, 0.45])
@pytest.mark.parametrize("ideal", [19.0, 19.3, 19.55, 20.8])
@pytest.mark.parametrize("start", [16, 19, 24])
def test_search_settles_undersized(make_project, k, ideal, start):
    proj = make_project()
    disc = Disc(proj, steep(k, ideal))
    proj.process_project(crf_hint=start)
    assert proj.project_state is proj.state.DONE
    assert proj.last_percent_off <= 0
    assert len(disc.tried) <= constants.MAX_PASSES
    assert [call.args[0] for call in proj.ui.update_pass.call_args_list] == list(range(1, len(disc.tried) + 1))
    # Only settle outside the window if one step better is known not to fit
    one_better = disc.tried[-1] - constants.NVENC_CQ_STEP
    assert proj._on_target() or proj.crf_results.get(one_better, 0) > 0


@pytest.mark.parametrize("k, ideal, start", [
    (0.12, 7.1, 20), # short content, which can use a very low CRF
    (0.12, 7.1, 30),
    (0.16, 34, 10),
    (0.39, 7.1, 24),
])
def test_finds_a_far_away_answer_quickly(make_project, k, ideal, start):
    proj = make_project()
    disc = Disc(proj, steep(k, ideal))
    proj.process_project(crf_hint=start)
    assert proj.project_state is proj.state.DONE
    assert len(disc.tried) <= 7


@pytest.mark.parametrize("bitrate", [1_000, 10**12])
def test_model_can_be_solved_for_any_bitrate(bitrate):
    """The answer can be a CRF that doesn't exist, which gets clamped later."""
    model = Model(ModelType.EXPONENTIAL)
    for crf, measured in PROFILED.items():
        model.add_data_point(crf, measured)
    assert model.bitrate_given_crf(model.crf_given_bitrate(bitrate)) == pytest.approx(bitrate)


def test_every_crf_stays_in_range(make_project):
    proj = make_project()
    disc = Disc(proj, steep(0.6, 45)) # so far off that it won't finish in one run
    with pytest.raises(PipelineError):
        proj.process_project(crf_hint=5)
    assert len(disc.tried) == constants.MAX_PASSES
    assert all(constants.CRF_MIN <= crf <= constants.CRF_MAX for crf in disc.tried)


def test_project_that_can_never_fit(make_project):
    proj = make_project()
    Disc(proj, lambda crf: 5.0)
    proj.last_attempted_crf = proj.current_crf = constants.CRF_MAX
    proj.last_percent_off = 5.0
    proj.crf_results = {constants.CRF_MAX: 5.0}
    with pytest.raises(PipelineError, match="can't fit the disc"):
        proj.process_project()


def test_gives_up_after_the_pass_limit(make_project):
    proj = make_project(two_pass=True)
    disc = Disc(proj, lambda bitrate: -0.5) # never gets any bigger
    with pytest.raises(PipelineError, match="Run the project again"):
        proj.process_project()
    assert len(disc.tried) == constants.MAX_PASSES


def test_landing_on_the_last_allowed_pass_still_finishes(make_project, monkeypatch):
    proj = make_project()
    disc = Disc(proj, steep(0.39, 19.05))
    proj.process_project(crf_hint=18)
    needed = len(disc.tried)

    monkeypatch.setattr(constants, "MAX_PASSES", needed)
    again = make_project()
    Disc(again, steep(0.39, 19.05))
    again.process_project(crf_hint=18)
    assert again.project_state is again.state.DONE


def test_two_pass_rescales_the_bitrate(make_project):
    proj = make_project(two_pass=True)
    wanted = proj.TARGET_SIZE * 8 / (120 * 60)
    disc = Disc(proj, lambda bitrate: bitrate * 1.1 / wanted - 1) # comes out 10% over
    proj.process_project()
    assert len(disc.tried) == 2
    assert proj._on_target()


@pytest.mark.parametrize("results, proposed, expected", [
    ({20.0: -0.1}, 19.0, 19.0),
    ({20.0: -0.1}, 21.0, 19.75),            # already fits, so only try better
    ({20.0: -0.1}, 20.0, 19.75),
    ({1.0: -0.1}, 1.0, 1.0),                # already the best there is
    ({20.0: 0.1}, 21.0, 21.0),
    ({20.0: 0.1}, 19.0, 20.25),             # already too big, so never go bigger
    ({19.0: 0.1, 20.0: -0.1}, 19.25, 19.25),
    ({19.0: 0.1, 20.0: -0.1}, 18.0, 19.5),  # split the difference
    ({19.0: 0.1, 20.0: -0.1}, 23.0, 19.5),
    ({19.0: 0.1, 20.0: -0.1}, 20.0, 19.5),  # don't settle while there's something to try
    ({19.75: 0.1, 20.0: -0.1}, 18.0, 20.0), # nothing left in between
])
def test_bracketing(make_project, results, proposed, expected):
    proj = make_project()
    proj.crf_results = results
    proj.last_attempted_crf = next(reversed(results))
    assert proj._bracket_crf(proposed) == expected


@pytest.mark.parametrize("crf, expected", [(20.01, 20.25), (20.25, 20.25), (0, 1), (300, 51)])
def test_snapping(make_project, crf, expected):
    assert make_project()._snap_crf(crf) == expected


# Measured from a real project
PROFILED = {30.0: 3_813_884, 26.75: 5_713_022, 23.5: 8_674_860, 20.0: 15_348_654}


@pytest.mark.parametrize("minutes, expected", [
    (1, 1.0),       # would fit at any quality, used to crash
    (45, 8.5),
    (172, 18.25),
    (300, 22.25),
    (10_000, 40.0), # won't fit at any quality we'd want
])
def test_first_guess(make_project, minutes, expected):
    proj = make_project()
    proj.files[0].duration_src = minutes * MINUTE
    for crf, bitrate in PROFILED.items():
        proj.sources[0].add_data_point(crf, bitrate)
    assert proj.calc_target_crf() == expected


@pytest.mark.parametrize("minutes, expected", [
    ((172, 0), 18.25),
    ((0, 172), 23.25), # needs twice the bitrate, so a higher crf
    ((86, 86), 21.0),
])
def test_first_guess_weighs_sources_by_runtime(make_project, minutes, expected):
    proj = make_project({}, {"source": 2}) # 1 is unused
    for file, length in zip(proj.files, minutes):
        file.duration_src = length * MINUTE
    for crf, bitrate in PROFILED.items():
        proj.sources[0].add_data_point(crf, bitrate)
        proj.sources[2].add_data_point(crf, bitrate * 2)
    assert proj.calc_target_crf() == expected


def test_the_hint_is_remembered(make_project, monkeypatch):
    """Stopped during the first encode, and then resumed without the hint."""
    crfs = []
    def interrupted(files, crf):
        crfs.append(crf)
        raise KeyboardInterrupt
    proj = make_project(ui=PlainUI())
    monkeypatch.setattr(Project, "encode_files", lambda self, files, crf: interrupted(files, crf))
    with pytest.raises(KeyboardInterrupt):
        proj.process_project(crf_hint=18)
    with pytest.raises(KeyboardInterrupt):
        Project.load_or_build("test", ui_manager=PlainUI()).process_project()
    with pytest.raises(KeyboardInterrupt): # given while resuming
        Project.load_or_build("test", ui_manager=PlainUI()).process_project(crf_hint=22)
    with pytest.raises(KeyboardInterrupt):
        Project.load_or_build("test", ui_manager=PlainUI()).process_project()
    assert crfs == [18, 18, 22, 22]


def test_a_hint_does_not_save_an_unscanned_project(make_project, monkeypatch):
    """The config couldn't be changed anymore."""
    proj = make_project(ui=PlainUI())
    def failing(self):
        raise PipelineError("bad config")
    monkeypatch.setattr(Project, "scan_files", failing)
    with pytest.raises(PipelineError):
        proj.process_project(crf_hint=18)
    assert not Path("test.pkl").exists()
