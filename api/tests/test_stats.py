import math
import sys

import pytest

from si import stats
from si.db import Experiment, ExperimentExposure


def test_welch_matches_reference_values():
    # scipy.stats.ttest_ind([1, 2, 3, 4, 7], [2, 4, 6, 9, 11, 12], equal_var=False)
    result = stats.compare(stats.Sample.of([1, 2, 3, 4, 7]), stats.Sample.of([2, 4, 6, 9, 11, 12]), 1)
    assert result["p_value"] == pytest.approx(0.0745153, rel=1e-3)
    assert result["confidence_interval"] == pytest.approx([-0.4889, 8.3556], abs=0.00005)
    assert result["significant"] is False
    assert stats.t_critical(0.05, 29) == pytest.approx(2.0452296, abs=1e-6)
    assert stats.t_p_value(0, 5) == 1


def test_winner_needs_the_minimum_sample_and_significance():
    low, high = [0.4, 0.6] * 10, [0.8, 1.0] * 10
    small = stats.analyze({"a": low, "b": high})
    assert (small["status"], small["winner"]) == ("insufficient_data", None)
    assert not any(item["significant"] for item in small["comparisons"])
    assert small["comparisons"][0]["p_value"] < 0.001  # Shown, but not acted on.
    # One short variant is enough to withhold a winner.
    assert stats.analyze({"a": low * 5, "b": high})["winner"] is None

    big = stats.analyze({"a": low * 2, "b": high * 2})
    assert (big["status"], big["winner"]) == ("significant", "b")
    assert stats.analyze({"a": low * 2, "b": high * 2}, min_samples=100)["winner"] is None
    same = stats.analyze({"a": low * 2, "b": low * 2})
    assert (same["status"], same["winner"]) == ("inconclusive", None)
    assert any("does not show" in item for item in same["caveats"])


def test_winner_must_beat_every_other_variant_after_correction():
    low, high = [0.4, 0.6] * 20, [0.8, 1.0] * 20
    tied = stats.analyze({"a": low, "b": high, "c": high})
    assert tied["winner"] is None and len(tied["comparisons"]) == 3
    assert stats.analyze({"a": low, "b": low, "c": high})["winner"] == "c"
    first, second = stats.Sample.of([0, 1] * 20), stats.Sample.of([0, 1, 1, 1] * 10)
    single, corrected = (stats.compare(first, second, count) for count in (1, 3))
    assert corrected["p_value"] == pytest.approx(single["p_value"] * 3, rel=1e-3)
    assert corrected["confidence_interval"][0] < single["confidence_interval"][0]


def test_winner_uses_unrounded_difference():
    baseline = [0.5, 0.50001] * 50
    candidate = [0.50001, 0.50002] * 50
    result = stats.analyze({"baseline": baseline, "candidate": candidate})
    comparison = result["comparisons"][0]
    assert comparison["difference"] == pytest.approx(0.00001)
    assert 0 < comparison["confidence_interval"][0] < comparison["difference"]
    assert comparison["difference"] < comparison["confidence_interval"][1] < 0.00005
    assert result["winner"] == "candidate"


def test_unestimated_comparison_preserves_small_difference():
    result = stats.compare(stats.Sample.of([0.5]), stats.Sample.of([0.50001]), 1)
    assert result["difference"] == pytest.approx(0.00001)
    assert result["confidence_interval"] is None
    assert result["p_value"] is None


def test_identical_scores_are_not_tested():
    result = stats.analyze({"a": [0.1] * 40, "b": [0.3] * 40})
    assert stats.Sample.of([0.1] * 40).variance == 0
    assert result["winner"] is None and result["comparisons"][0]["p_value"] is None
    assert any("identical" in item for item in result["caveats"])


def test_small_nonzero_variance_does_not_create_a_false_winner():
    control = [value for _ in range(20) for value in (0.5 - 0.95e-6, 0.5 + 0.95e-6)]
    candidate = [value for _ in range(20)
                 for value in (0.50000037 - 1.05e-6, 0.50000037 + 1.05e-6)]
    assert 0 < stats.Sample.of(control).variance < 1e-12
    assert stats.Sample.of(candidate).variance > 1e-12

    result = stats.analyze({"control": control, "candidate": candidate})
    assert result["winner"] is None
    assert result["comparisons"][0]["significant"] is False


@pytest.mark.parametrize("scale", [1e-155, 1e-200])
def test_welch_handles_tiny_finite_score_variations(scale):
    control = [value * scale for _ in range(20) for value in (0.0, 1.0)]
    candidate = [value * scale for _ in range(20) for value in (1.0, 2.0)]
    sample = stats.Sample.of(control)
    assert sample.variance > 0
    assert sample.log_variance is not None
    assert stats.Sample.of([scale] * 40).identical
    assert stats.mean_interval(sample) is not None

    result = stats.analyze({"control": control, "candidate": candidate})
    reference = stats.analyze({
        "control": [value for _ in range(20) for value in (0.0, 1.0)],
        "candidate": [value for _ in range(20) for value in (1.0, 2.0)],
    })
    assert result["winner"] == "candidate"
    assert result["comparisons"][0]["p_value"] == reference["comparisons"][0]["p_value"]


def test_subnormal_rounded_means_cannot_create_a_false_winner():
    smallest = 5e-324
    control = [0.0] * 20 + [smallest] * 10
    candidate = [0.0] * 10 + [smallest] * 20
    assert stats.Sample.of(control).mean == 0
    assert stats.Sample.of(candidate).mean == smallest
    assert not stats.Sample.of(control).mean_reliable
    assert not stats.Sample.of(candidate).mean_reliable

    result = stats.analyze({"control": control, "candidate": candidate})
    assert result["winner"] is None
    assert result["comparisons"][0]["p_value"] is None
    assert result["comparisons"][0]["confidence_interval"] is None
    assert result["comparisons"][0]["significant"] is False
    assert stats.mean_interval(stats.Sample.of(control)) is None
    assert stats.recommended_samples(
        [stats.Sample.of(control), stats.Sample.of(candidate)], 0.05) is None
    assert any("subnormal" in item for item in result["caveats"])


def test_mean_reliability_at_normal_boundary():
    minimum_normal = sys.float_info.min
    below = stats.Sample.of([minimum_normal / 4, minimum_normal / 2] * 20)
    at_boundary = stats.Sample.of([
        minimum_normal * (1 - 2**-10), minimum_normal * (1 + 2**-10)
    ] * 20)
    assert 0 < below.mean < minimum_normal
    assert not below.mean_reliable
    assert at_boundary.mean == minimum_normal
    assert at_boundary.mean_reliable

    control = [0.9e-307, 1.1e-307] * 20
    candidate = [1.1e-307, 1.3e-307] * 20
    assert stats.Sample.of(control).mean_reliable
    result = stats.analyze({"control": control, "candidate": candidate})
    assert result["winner"] == "candidate"
    assert result["comparisons"][0]["p_value"] is not None
    assert result["recommended_samples"] is not None


@pytest.mark.parametrize("count", [10, 30])
def test_adjacent_scores_do_not_create_a_false_winner(count):
    low = 0.5
    high = math.nextafter(low, math.inf)
    control = [low] * (2 * count) + [high] * count
    candidate = [low] * count + [high] * (2 * count)
    result = stats.analyze({"control": control, "candidate": candidate})
    assert result["winner"] is None
    assert result["comparisons"][0]["significant"] is False
    if count == 30:
        assert result["comparisons"][0]["p_value"] is None
        assert result["comparisons"][0]["confidence_interval"] is None
        assert any("floating-point rounding" in caveat for caveat in result["caveats"])


def test_recommended_samples():
    # Two groups, sd 0.5, effect 0.1: the textbook answer is about 393 per group.
    samples = [stats.Sample(100, 0.5, 0.25)] * 2
    assert stats.recommended_samples(samples, 0.1) == 393
    assert stats.recommended_samples([stats.Sample.of([])] * 2, 0.1) is None
    for effect in (1e-160, 1e-200, 5e-324):
        assert stats.recommended_samples(samples, effect) is None


def test_results_count_subjects_and_report_caveats(client, database):
    variants = [{"name": "a", "ref": "1", "weight": 1}, {"name": "b", "ref": "2", "weight": 1}]
    with database() as session:
        item = Experiment(project_id="test-one", name="E", prompt_name="p", variants=variants)
        session.add(item)
        session.flush()
        for index in range(40):
            for name, score in (("a", index % 2 * 0.2), ("b", 0.8 + index % 2 * 0.2)):
                session.add(ExperimentExposure(
                    project_id="test-one", experiment_id=item.id, variant=name, version=1,
                    subject=f"{name}{index}", score=score))
        # The same subject saw a later version too; another has no outcome yet.
        session.add_all([
            ExperimentExposure(project_id="test-one", experiment_id=item.id, variant="a", version=2,
                               subject="a0", score=1.0),
            ExperimentExposure(project_id="test-one", experiment_id=item.id, variant="b", version=1,
                               subject="late")])
        session.commit()
        path = f"/v1/experiments/{item.id}/results"
    body = client.get(path).json()
    first = body["variants"][0]
    assert (first["exposures"], first["scored"], first["scored_subjects"]) == (41, 41, 40)
    assert first["average_score"] == 0.1125
    assert first["confidence_interval"][0] < 0.1 < first["confidence_interval"][1]
    significance = body["significance"]
    assert (significance["winner"], significance["min_samples"]) == ("b", 30)
    text = " ".join(significance["caveats"])
    assert "no outcome" in text and "several prompt versions" in text
    assert client.get(path, params={"min_samples": 50}).json()["significance"]["winner"] is None
    assert client.get(path, params={"min_samples": 5}).status_code == 422
    for effect in ("1e-160", "1e-200", "5e-324"):
        response = client.get(path, params={"minimum_effect": effect})
        assert response.status_code == 200
        assert response.json()["significance"]["recommended_samples"] is None


def test_results_preserve_small_differences_in_variant_statistics(client, database):
    variants = [{"name": "a", "ref": "1", "weight": 1}, {"name": "b", "ref": "2", "weight": 1}]
    with database() as session:
        item = Experiment(project_id="test-one", name="E", prompt_name="p", variants=variants)
        session.add(item)
        session.flush()
        for index in range(40):
            for name, base in (("a", 0.5), ("b", 0.50001)):
                session.add(ExperimentExposure(
                    project_id="test-one", experiment_id=item.id, variant=name, version=1,
                    subject=f"{name}{index}", score=base + (index % 2) * 0.000002))
        session.commit()
        path = f"/v1/experiments/{item.id}/results"
    body = client.get(path).json()
    first, second = body["variants"]
    assert first["average_score"] == pytest.approx(0.500001, abs=1e-12)
    assert second["average_score"] == pytest.approx(0.500011, abs=1e-12)
    assert first["confidence_interval"][0] < first["average_score"] < first["confidence_interval"][1]
    comparison = body["significance"]["comparisons"][0]
    assert comparison["difference"] == pytest.approx(0.00001)
    assert 0 < comparison["confidence_interval"][0] < comparison["confidence_interval"][1]
    assert body["significance"]["winner"] == "b"
