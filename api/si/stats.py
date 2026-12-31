"""Significance testing for prompt experiments, without a numerics dependency."""

from __future__ import annotations

import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from statistics import NormalDist
from typing import Any

CONFIDENCE = 0.95
POWER = 0.8
# The normal approximations behind the test are unreliable for smaller groups.
MIN_SAMPLES = 30
METHOD = "Welch's t-test (two-sided) with Bonferroni correction"


@dataclass(frozen=True)
class Sample:
    count: int
    mean: float
    variance: float
    log_variance: float | None = None
    identical: bool = False
    mean_reliable: bool = True

    @classmethod
    def of(cls, values: Sequence[float]) -> Sample:
        count = len(values)
        mean = math.fsum(values) / count if count else 0.0
        identical = count > 1 and not any(value != values[0] for value in values[1:])
        if count < 2 or identical:
            return cls(count, mean, 0.0, identical=identical)

        deviations = [value - mean for value in values]
        scale = max(abs(value) for value in deviations)
        scaled_squares = math.fsum((value / scale) ** 2 for value in deviations)
        log_variance = (2 * math.log(scale)
                        + math.log(scaled_squares / (count - 1)))
        variance = math.fsum(value**2 for value in deviations) / (count - 1)
        # Preserve nonzero variance when its magnitude is below the float range.
        variance = max(variance, math.ulp(0.0))
        mean_reliable = mean >= sys.float_info.min
        return cls(count, mean, variance, log_variance, mean_reliable=mean_reliable)


def _sample_log_variance(sample: Sample) -> float | None:
    if sample.log_variance is not None:
        return sample.log_variance
    return math.log(sample.variance) if sample.variance > 0 else None


def _log_sum_exp(first: float, second: float) -> float:
    maximum = max(first, second)
    return maximum + math.log(math.exp(first - maximum) + math.exp(second - maximum))


def _t_p_value_from_log_statistic(log_statistic: float, freedom: float) -> float:
    if log_statistic == -math.inf:
        return 1.0
    log_ratio = 2 * log_statistic - math.log(freedom)
    log_denominator = (log_ratio + math.log1p(math.exp(-log_ratio))
                       if log_ratio > 0 else math.log1p(math.exp(log_ratio)))
    x = math.exp(-log_denominator)
    return min(1.0, _incomplete_beta(freedom / 2, 0.5, x))


def _beta_fraction(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta function (modified Lentz method)."""
    tiny = 1e-300
    c, d = 1.0, 1 - (a + b) * x / (a + 1)
    d = 1 / (d if abs(d) > tiny else tiny)
    result = d
    for m in range(1, 500):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1 + numerator * d
            d = 1 / (d if abs(d) > tiny else tiny)
            c = 1 + numerator / c
            c = c if abs(c) > tiny else tiny
            result *= d * c
        if abs(d * c - 1) < 1e-14:
            break
    return result


def _incomplete_beta(a: float, b: float, x: float) -> float:
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1) / (a + b + 2):
        return front * _beta_fraction(a, b, x) / a
    return 1 - front * _beta_fraction(b, a, 1 - x) / b


def t_p_value(statistic: float, freedom: float) -> float:
    """Two-sided p-value of a Student t statistic."""
    return _t_p_value_from_log_statistic(
        math.log(abs(statistic)) if statistic else -math.inf, freedom)


def t_critical(alpha: float, freedom: float) -> float:
    """The t value whose two-sided p-value is alpha."""
    low, high = 0.0, 1.0
    while t_p_value(high, freedom) > alpha and high < 1e12:
        high *= 2
    for _ in range(100):
        middle = (low + high) / 2
        low, high = (middle, high) if t_p_value(middle, freedom) > alpha else (low, middle)
    return (low + high) / 2


def mean_interval(sample: Sample) -> tuple[float, float] | None:
    """The confidence interval of one variant's mean; None when it cannot be estimated."""
    log_variance = _sample_log_variance(sample)
    if sample.count < 2 or log_variance is None or not sample.mean_reliable:
        return None
    margin = (t_critical(1 - CONFIDENCE, sample.count - 1)
              * math.exp((log_variance - math.log(sample.count)) / 2))
    return sample.mean - margin, sample.mean + margin


def recommended_samples(samples: Sequence[Sample], minimum_effect: float) -> int | None:
    """Scored subjects per variant needed to detect `minimum_effect`, if representable."""
    contributing = [sample for sample in samples if sample.count > 1]
    if any(not sample.mean_reliable for sample in contributing):
        return None
    log_variances: list[float] = []
    for sample in contributing:
        value = _sample_log_variance(sample)
        if value is not None:
            log_variances.append(value)
    if not log_variances:
        return None
    comparisons = max(1, len(samples) * (len(samples) - 1) // 2)
    normal = NormalDist()
    factor = (normal.inv_cdf(1 - (1 - CONFIDENCE) / comparisons / 2) + normal.inv_cdf(POWER)) ** 2
    if not minimum_effect:
        return None
    log_estimate = math.log(2 * factor) + max(log_variances) - 2 * math.log(abs(minimum_effect))
    if log_estimate > math.log(float.fromhex("0x1.fffffffffffffp+1023")):
        return None
    estimate = math.exp(log_estimate)
    if not math.isfinite(estimate):
        return None
    return max(MIN_SAMPLES, math.ceil(estimate))


def _mean_gap_unreliable(baseline: Sample, other: Sample) -> bool:
    gap = abs(other.mean - baseline.mean)
    return 0 < gap <= math.ulp(baseline.mean) + math.ulp(other.mean)


def compare(baseline: Sample, other: Sample, comparisons: int) -> dict[str, Any]:
    """`other` minus `baseline`; p-value and interval are corrected for `comparisons` tests."""
    difference = other.mean - baseline.mean
    result: dict[str, Any] = {"difference": round(difference, 4), "confidence_interval": None,
                              "p_value": None, "significant": False}
    if (min(baseline.count, other.count) < 2
            or not baseline.mean_reliable or not other.mean_reliable
            or _mean_gap_unreliable(baseline, other)):
        return result
    baseline_log_variance = _sample_log_variance(baseline)
    other_log_variance = _sample_log_variance(other)
    if baseline_log_variance is None and other_log_variance is None:
        return result
    first_log = (baseline_log_variance - math.log(baseline.count)
                 if baseline_log_variance is not None else -math.inf)
    second_log = (other_log_variance - math.log(other.count)
                  if other_log_variance is not None else -math.inf)
    total_log = _log_sum_exp(first_log, second_log)
    first_weight, second_weight = math.exp(first_log - total_log), math.exp(second_log - total_log)
    freedom = 1 / (first_weight**2 / (baseline.count - 1)
                   + second_weight**2 / (other.count - 1))
    error_log = total_log / 2
    log_statistic = (math.log(abs(difference)) - error_log
                     if difference else -math.inf)
    p_value = min(1.0, _t_p_value_from_log_statistic(log_statistic, freedom) * comparisons)
    error = math.exp(error_log)
    margin = t_critical((1 - CONFIDENCE) / comparisons, freedom) * error
    return {"difference": round(difference, 4),
            "confidence_interval": [round(difference - margin, 4), round(difference + margin, 4)],
            "p_value": float(f"{p_value:.4g}"), "significant": p_value < 1 - CONFIDENCE}


def analyze(scores: Mapping[str, Sequence[float]], *, min_samples: int = MIN_SAMPLES,
            minimum_effect: float = 0.05) -> dict[str, Any]:
    """Compare every pair of variants and name a winner only when the data supports one.

    `scores` holds one value per independent subject. Below `min_samples` for any variant the
    estimates are still returned, but nothing is called significant and no winner is named.
    """
    samples = {name: Sample.of(values) for name, values in scores.items()}
    pairs = list(combinations(samples, 2))
    enough = len(samples) > 1 and all(item.count >= min_samples for item in samples.values())
    comparisons, better = [], {name: 0 for name in samples}
    for baseline, other in pairs:
        result = compare(samples[baseline], samples[other], len(pairs))
        result["significant"] = result["significant"] and enough
        if result["significant"]:
            better[other if samples[other].mean > samples[baseline].mean else baseline] += 1
        comparisons.append({"baseline": baseline, "variant": other, **result})
    winner = next((name for name, count in better.items()
                   if pairs and count == len(samples) - 1), None)
    recommended = recommended_samples(list(samples.values()), minimum_effect)
    caveats = []
    if not enough:
        short = ", ".join(f"{name} has {item.count}" for name, item in samples.items()
                          if item.count < min_samples)
        caveats.append(f"Not enough data to name a winner: every variant needs at least "
                       f"{min_samples} scored subjects ({short}).")
    elif winner is None:
        caveats.append("No variant is significantly better than all others. This does not show "
                       "that they perform equally.")
    if enough and recommended and min(item.count for item in samples.values()) < recommended:
        caveats.append(f"Detecting a difference of {minimum_effect:g} with "
                       f"{POWER:.0%} probability takes about {recommended} scored subjects "
                       "per variant.")
    if any(item.identical for item in samples.values()):
        caveats.append("All scores of at least one variant are identical, so its uncertainty is "
                       "underestimated.")
    if any(not item.mean_reliable for item in samples.values()):
        caveats.append("At least one sample mean may be rounded at subnormal scale, so "
                       "significance is not assessed.")
    if any(_mean_gap_unreliable(samples[baseline], samples[other])
           for baseline, other in pairs):
        caveats.append("At least one difference between sample means is too small relative to "
                       "floating-point rounding to assess significance.")
    caveats.append("Decide the sample size before starting: checking repeatedly and stopping at "
                   "the first significant result makes false winners more likely.")
    return {
        "method": METHOD, "confidence_level": CONFIDENCE, "min_samples": min_samples,
        "minimum_effect": minimum_effect, "recommended_samples": recommended,
        "status": ("insufficient_data" if not enough
                   else "significant" if winner else "inconclusive"),
        "winner": winner, "comparisons": comparisons, "caveats": caveats,
    }
