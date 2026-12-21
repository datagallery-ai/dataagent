"""Object encoding keeps missing values and unseen labels out of real classes."""

from __future__ import annotations

import importlib.util
from io import StringIO
from pathlib import Path

import pandas as pd

_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
    / "skill"
    / "model_engineer"
    / "scripts"
    / "object_encoding.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("object_encoding_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stringify_marks_missing_before_astype() -> None:
    encoding = _load()
    series = pd.Series([None, float("nan"), "a", pd.NA], dtype=object)
    assert encoding.stringify_object_series(series).tolist() == [
        "__MISSING__",
        "__MISSING__",
        "a",
        "__MISSING__",
    ]
    # The old order turned NaN into the literal 'nan'.
    assert series.astype(str).fillna("__MISSING__").tolist()[1] == "nan"


def test_unseen_labels_get_a_dedicated_code() -> None:
    encoding = _load()
    classes = encoding.fit_object_classes(pd.Series(["b", "a", None], dtype=object))
    assert classes == ["__MISSING__", "a", "b"]
    encoded = encoding.encode_object_series(pd.Series(["a", "c", None], dtype=object), classes)
    assert encoded.tolist() == [1, 3, 0]


def test_numeric_looking_strings_do_not_become_float_text() -> None:
    encoding = _load()
    frame = pd.read_csv(StringIO("code\n3\n4\n"), dtype={"code": str})
    classes = encoding.fit_object_classes(pd.Series(["3", "4"], dtype=object))
    encoded = encoding.encode_object_series(frame["code"], classes)
    assert encoded.tolist() == [classes.index("3"), classes.index("4")]
    # A float-inferred holdout column would stringify to '3.0' and miss class '3'.
    as_float = pd.Series([3.0, 4.0])
    assert as_float.astype(str).tolist() == ["3.0", "4.0"]
    missed = encoding.encode_object_series(as_float, classes)
    assert missed.tolist() == [len(classes), len(classes)]
