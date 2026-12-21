"""Shared object-column encoding for step3 training and holdout scoring."""

from __future__ import annotations

import pandas as pd

MISSING_TOKEN = "__MISSING__"


def stringify_object_series(series: pd.Series) -> pd.Series:
    """Normalize missing values before ``astype(str)`` so NaN never becomes ``'nan'``."""
    missing = series.isna()
    text = series.astype(str)
    return text.mask(missing, MISSING_TOKEN)


def fit_object_classes(series: pd.Series) -> list[str]:
    """Return sorted unique string labels, matching ``LabelEncoder.classes_``."""
    values = stringify_object_series(series)
    return sorted({str(value) for value in values.tolist()})


def encode_object_series(series: pd.Series, classes: list[str]) -> pd.Series:
    """Map known classes to their index; unseen values get ``len(classes)``."""
    lookup = {value: index for index, value in enumerate(classes)}
    unknown = len(classes)
    encoded = stringify_object_series(series).map(lambda value: lookup.get(value, unknown))
    return encoded.astype(int)
