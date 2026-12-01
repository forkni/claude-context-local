"""Unit tests for scripts/resolve_project_selection.py (launcher multi-project picker).

The script imports its siblings by bare name (as when run from ``scripts/``), so
the tests put ``scripts/`` on ``sys.path`` the same way.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType

import pytest


REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import resolve_project_selection

    return resolve_project_selection


@pytest.fixture
def list_file(tmp_path: Path) -> Path:
    path = tmp_path / "picker.txt"
    path.write_text(
        "1|alpha|D:/code/alpha|M (8d)|-|-\n"
        "2|beta|D:/code/beta|M (8d)|-|-\n"
        "3|gamma|D:/code/gamma|M (8d), N (4d)|-|-\n",
        encoding="utf-8",
    )
    return path


def _run(resolver: ModuleType, list_file: Path, choice: str, *extra: str):
    return resolver.main(["--list", str(list_file), "--choice", choice, *extra])


class TestChoiceParsing:
    @pytest.mark.parametrize(
        ("choice", "names"),
        [
            ("2", ["beta"]),
            ("1,3", ["alpha", "gamma"]),
            ("1 3", ["alpha", "gamma"]),
            ("3, 1  2", ["gamma", "alpha", "beta"]),
            ("2,2 2", ["beta"]),
            ("01", ["alpha"]),
        ],
        ids=[
            "one",
            "comma",
            "space",
            "mixed-typed-order",
            "duplicates",
            "leading-zero",
        ],
    )
    def test_valid_choice_prints_rows_in_typed_order(
        self, resolver, list_file: Path, capsys, choice: str, names: list[str]
    ) -> None:
        assert _run(resolver, list_file, choice) == resolver.EXIT_OK
        lines = capsys.readouterr().out.splitlines()
        assert [line.split("|")[0] for line in lines] == names
        assert all(len(line.split("|")) == 3 for line in lines)

    @pytest.mark.parametrize("choice", ["", "   ", "0"], ids=["empty", "blank", "zero"])
    def test_cancel(self, resolver, list_file: Path, capsys, choice: str) -> None:
        assert _run(resolver, list_file, choice) == resolver.EXIT_CANCEL
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("choice", "message"),
        [
            ("4", "no project number 4"),
            ("1,x", "'x' is not a project number"),
            ("1-3", "'1-3' is not a project number"),
            ("0 1", "0 cancels"),
        ],
        ids=["unknown", "non-number", "range", "zero-mixed"],
    )
    def test_invalid_choice(
        self, resolver, list_file: Path, capsys, choice: str, message: str
    ) -> None:
        assert _run(resolver, list_file, choice) == resolver.EXIT_INVALID
        captured = capsys.readouterr()
        assert captured.out == ""
        assert message in captured.err

    def test_single_refuses_two(self, resolver, list_file: Path, capsys) -> None:
        assert _run(resolver, list_file, "1 2", "--single") == resolver.EXIT_INVALID
        assert "takes one project" in capsys.readouterr().err

    def test_single_accepts_one(self, resolver, list_file: Path, capsys) -> None:
        assert _run(resolver, list_file, "3", "--single") == resolver.EXIT_OK
        assert capsys.readouterr().out.splitlines() == [
            "gamma|D:/code/gamma|M (8d), N (4d)"
        ]

    def test_locale_encoded_list(self, resolver, tmp_path: Path) -> None:
        path = tmp_path / "picker.txt"
        path.write_bytes("1|caf\xe9|D:/caf\xe9|M (8d)|-|-\r\n".encode("cp1252"))
        rows = resolver.read_rows(path)
        assert rows["1"][2].startswith("D:/caf")


class TestRustScipField:
    @pytest.fixture
    def storage(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        root = tmp_path / "storage"
        (root / "projects").mkdir(parents=True)
        monkeypatch.setenv("CODE_SEARCH_STORAGE", str(root))
        monkeypatch.setenv("CLAUDE_EMBEDDING_MODEL", "org/Model-A")
        monkeypatch.setenv("CLAUDE_DISABLE_PROJECT_OVERRIDES", "")
        return root

    @staticmethod
    def _model_dir(
        storage: Path, project: str, model: str, rust_scip: bool | None
    ) -> None:
        model_dir = storage / "projects" / f"{Path(project).name}_{model[-1]}"
        model_dir.mkdir()
        info = {
            "project_name": Path(project).name,
            "project_path": project,
            "embedding_model": model,
            "model_dimension": 8,
        }
        (model_dir / "project_info.json").write_text(json.dumps(info), "utf-8")
        if rust_scip is not None:
            overrides = {"overrides": {"call_graph": {"rust_scip": rust_scip}}}
            (model_dir / "search_overrides.json").write_text(
                json.dumps(overrides), "utf-8"
            )

    def test_flag_follows_the_configured_model_folder(
        self, resolver, storage: Path, list_file: Path, capsys
    ) -> None:
        # alpha: on for the configured model A, off for model B -> on.
        self._model_dir(storage, "D:/code/alpha", "org/Model-A", True)
        self._model_dir(storage, "D:/code/alpha", "org/Model-B", False)
        # beta: only indexed under model B -> off (no folder for model A).
        self._model_dir(storage, "D:/code/beta", "org/Model-B", True)
        # gamma: model A folder with rust_scip off.
        self._model_dir(storage, "D:/code/gamma", "org/Model-A", False)

        assert _run(resolver, list_file, "1 2 3", "--rust-scip") == resolver.EXIT_OK
        lines = capsys.readouterr().out.splitlines()
        assert [line.rsplit("|", 1)[1] for line in lines] == ["on", "off", "off"]
        assert lines[0] == "alpha|D:/code/alpha|M (8d)|on"
