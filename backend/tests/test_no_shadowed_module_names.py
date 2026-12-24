"""app の1つのファイルに、同じ名前の関数・正規表現・定数を2つ置かない。

Python は後ろの定義で黙って上書きし、git の合流も行が重ならなければ止まらない。2026-12-23 に2回起きた
（ERRORS.md：別々の作業場所が同じ名前の関数を足した／同じ名前の正規表現が離れた所の別の役目の物に差し替わった）。
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"


def _defined_twice(source: str) -> list[str]:
    names: Counter[str] = Counter()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] += 1
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names[node.target.id] += 1
    return sorted(name for name, count in names.items() if count > 1)


def test_the_check_finds_a_name_defined_twice():
    source = "import re\n_WORDS = re.compile('a')\ndef read():\n    return _WORDS\n_WORDS = re.compile('b')\n"
    assert _defined_twice(source) == ["_WORDS"]


def test_no_module_defines_the_same_name_twice():
    found = {
        str(path.relative_to(APP)): names
        for path in APP.rglob("*.py")
        if (names := _defined_twice(path.read_text(encoding="utf-8-sig")))
    }
    assert found == {}
