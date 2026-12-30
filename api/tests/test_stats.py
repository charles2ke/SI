import pytest

from si import stats
from si.db import Experiment, ExperimentExposure


def test_welch_matches_reference_values():
    # scipy.stats.ttest_ind([1, 2, 3, 4, 7], [2, 4, 6, 9, 11, 12], equal_var=False)
    result = stats.compare(stats.Sample.of([1, 2, 3, 4, 7]), stats.Sample.of([2, 4, 6, 9, 11, 12]), 1)
    assert result["p_value"] == pytest.approx(0.0745153, rel=1e-3)
    assert result["confidence_interval"] == [-0.4889, 8.3556]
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
    assert result["comparisons"][0]["difference"] == 0
    assert result["winner"] == "candidate"


def test_identical_scores_are_not_tested():
    result = stats.analyze({"a": [0.1] * 40, "b": [0.3] * 40})
    assert result["winner"] is None and result["comparisons"][0]["p_value"] is None
    assert any("identical" in item for item in result["caveats"])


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
