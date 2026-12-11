"""The few numerical routines the optimizer needs, so that tf2bench has no dependencies.

Student-t probabilities go through the regularized incomplete beta function; least squares
uses Gauss-Jordan elimination on the normal equations, which is ample for the small, nearly
orthogonal designs fitted here.
"""

from __future__ import annotations

import math
from typing import Sequence


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    """Lentz's method for the continued fraction of the incomplete beta function."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        for numerator in (m * (b - m) * x / ((qam + m2) * (a + m2)),
                          -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + numerator * d
            if abs(d) < tiny:
                d = tiny
            c = 1.0 + numerator / c
            if abs(c) < tiny:
                c = tiny
            d = 1.0 / d
            delta = d * c
            h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_continued_fraction(a, b, x) / a
    return 1.0 - front * _beta_continued_fraction(b, a, 1.0 - x) / b


def t_sf(t: float, df: float) -> float:
    """P(T > t) for Student's t with ``df`` degrees of freedom."""
    if df <= 0:
        raise ValueError("degrees of freedom must be positive")
    tail = 0.5 * betainc(df / 2.0, 0.5, df / (df + t * t))
    return tail if t >= 0 else 1.0 - tail


def t_cdf(t: float, df: float) -> float:
    return 1.0 - t_sf(t, df)


def t_ppf(p: float, df: float) -> float:
    """Quantile of Student's t: the value with ``p`` of the distribution below it."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be strictly between 0 and 1")
    if p < 0.5:
        return -t_ppf(1.0 - p, df)
    low, high = 0.0, 1.0
    while t_cdf(high, df) < p:
        high *= 2.0
        if high > 1e12:
            return high
    for _ in range(200):
        mid = 0.5 * (low + high)
        if t_cdf(mid, df) < p:
            low = mid
        else:
            high = mid
        if high - low < 1e-12 * max(1.0, high):
            break
    return 0.5 * (low + high)


def f_sf(f: float, df1: float, df2: float) -> float:
    """P(F > f) for the F distribution."""
    if f <= 0:
        return 1.0
    return betainc(df2 / 2.0, df1 / 2.0, df2 / (df2 + df1 * f))


def invert(matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    """Inverse of a square matrix by Gauss-Jordan elimination with partial pivoting."""
    n = len(matrix)
    work = [list(map(float, row)) + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(matrix)]
    for column in range(n):
        pivot = max(range(column, n), key=lambda r: abs(work[r][column]))
        if abs(work[pivot][column]) < 1e-12:
            raise ValueError("matrix is singular")
        work[column], work[pivot] = work[pivot], work[column]
        scale = work[column][column]
        work[column] = [value / scale for value in work[column]]
        for row in range(n):
            if row != column and work[row][column] != 0.0:
                factor = work[row][column]
                work[row] = [value - factor * base for value, base in zip(work[row], work[column])]
    return [row[n:] for row in work]


class Fit:
    """Ordinary least squares result."""

    def __init__(self, coefficients: list[float], covariance_unscaled: list[list[float]], rss: float, df: int):
        self.coefficients = coefficients
        self.covariance_unscaled = covariance_unscaled      # (X'X)^-1
        self.rss = rss
        self.df = df                                        # residual degrees of freedom

    def variance(self, index: int, sigma2: float) -> float:
        return sigma2 * self.covariance_unscaled[index][index]


def least_squares(rows: Sequence[Sequence[float]], y: Sequence[float]) -> Fit:
    """Fit ``y = X b`` where ``rows`` are the rows of X."""
    n, k = len(rows), len(rows[0])
    if n < k:
        raise ValueError("more coefficients than observations")
    xtx = [[sum(row[i] * row[j] for row in rows) for j in range(k)] for i in range(k)]
    xty = [sum(row[i] * value for row, value in zip(rows, y)) for i in range(k)]
    inverse = invert(xtx)
    beta = [sum(inverse[i][j] * xty[j] for j in range(k)) for i in range(k)]
    rss = sum((value - sum(b * x for b, x in zip(beta, row))) ** 2 for row, value in zip(rows, y))
    return Fit(beta, inverse, rss, n - k)


def benjamini_hochberg(p_values: Sequence[float], q: float) -> list[bool]:
    """Which hypotheses are rejected at false-discovery rate ``q``."""
    order = sorted(range(len(p_values)), key=lambda i: p_values[i])
    cutoff = -1
    for rank, index in enumerate(order, 1):
        if p_values[index] <= q * rank / len(p_values):
            cutoff = rank
    rejected = [False] * len(p_values)
    for rank, index in enumerate(order, 1):
        if rank <= cutoff:
            rejected[index] = True
    return rejected


def mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def variance(values: Sequence[float]) -> float:
    """Sample variance (n - 1 in the denominator); 0 for fewer than two values."""
    if len(values) < 2:
        return 0.0
    centre = mean(values)
    return math.fsum((v - centre) ** 2 for v in values) / (len(values) - 1)
