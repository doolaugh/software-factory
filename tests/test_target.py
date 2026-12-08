import pytest

from factory import target
from factory.config import DEFAULTS


def test_a_label_is_the_prefix_and_the_branch_and_reads_back_as_that_branch():
    assert target.PREFIX == "base:" and target.label("try-x") == "base:try-x"
    assert target.read([target.label("feature/login")]) == ("feature/login", "")


def test_an_issue_without_a_target_label_targets_nothing_of_its_own():
    assert target.read(["factory", "p1"]) == (None, "")
    assert target.read([]) == (None, "") and target.read(None) == (None, "")
    # The prefix is case-sensitive, and it is a prefix: neither of these is a target label.
    assert target.read(["Base:try-x", "BASE:try-x", "database:x", "base", "rebase:x"]) == (None, "")


def test_one_valid_target_label_names_the_branch():
    assert target.read(["factory", "base:try-x"]) == ("try-x", "")
    assert target.read(["base:feature/login"]) == ("feature/login", "")
    assert target.read(["base:  release/1.2  ", "factory"]) == ("release/1.2", "")     # whitespace around the name is not part of it
    assert target.read(["base:try-x", "factory", "base:try-x", "base: try-x"]) == ("try-x", "")   # the same branch twice is one target


def test_several_target_labels_name_no_branch_and_the_reason_lists_them():
    branch, reason = target.read(["base:a", "factory", "base:b"])
    assert branch is None and reason == "It has two target labels (base:a, base:b). Keep one."
    assert target.read(["base:a", "base:b", "base:c"]) == (None, "It has three target labels (base:a, base:b, base:c). Keep one.")
    assert target.read(["base:a", "base:b", "base:c", "base:d"])[1].startswith("It has 4 target labels (base:a, base:b, base:c, base:d)")
    # Two labels are two labels even when one of them could not be followed alone.
    branch, reason = target.read(["base:a", "base:"])
    assert branch is None and "base:a" in reason and "Keep one." in reason


@pytest.mark.parametrize("bad", ["base:", "base:   ", "base:-x", "base:a..b", "base:a b", "base:a~1", "base:x.lock", "base:/x", "base:x/",
                                 "base:a:b"])
def test_a_target_label_that_names_no_valid_branch_gives_a_reason_naming_it(bad):
    branch, reason = target.read(["factory", bad])
    assert branch is None and reason == f"`{bad.strip()}` does not name a valid git branch."


@pytest.mark.parametrize("name", ["main", "try-x", "feature/login", "release/1.2", "a.b", "user@host", "x.locked", "lock", "a-", "a/-b",
                                  "head", "HEAD/x", "@x", "a{b}", "caf\u00e9", "x" * 200])
def test_names_git_accepts_as_a_branch_are_valid(name):
    assert target.valid(name)


@pytest.mark.parametrize("name", [
    "", None, 7, "-x", "--upload-pack=x", "@", "HEAD", "a..b", "a@{b", "@{-1}", "a.", "a/", "/a", "a//b", ".a", "a/.b", "a.lock",
    "a.lock/b", "a b", " a", "a\tb", "a\nb", "a\x7fb", "a\x00b", "a~1", "a^", "a:b", "a?", "a*", "a[b", "a\\b", "x" * 201,
])
def test_names_git_refuses_as_a_branch_are_not_valid(name):
    assert not target.valid(name)


def test_an_item_targets_its_own_branch_or_else_the_projects_base_branch():
    assert DEFAULTS["base_branch"] == "main"
    assert target.of({"id": "demo"}, {}) == "main"                                   # the project sets none
    assert target.of({"id": "demo", "base_branch": None}, {"item_id": "1"}) == "main"
    assert target.of({"id": "demo", "base_branch": "develop"}, {}) == "develop"
    assert target.of({"id": "demo", "base_branch": "develop"}, {"target_branch": ""}) == "develop"
    assert target.of({"id": "demo"}, {"target_branch": "try-x"}) == "try-x"
    assert target.of({"id": "demo", "base_branch": "develop"}, {"target_branch": "try-x"}) == "try-x"


def test_the_module_needs_nothing_but_the_factorys_config():
    """It is imported by the Lambda, the sandbox and the desktop app, so it brings nothing with it."""
    import ast
    import pathlib

    imports = [node for node in ast.walk(ast.parse(pathlib.Path(target.__file__).read_text())) if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert [(node.level, node.module, [a.name for a in node.names]) for node in imports
            if isinstance(node, ast.ImportFrom)] == [(1, "config", ["project_setting"])]
    assert len(imports) == 1
