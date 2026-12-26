"""Exercise the Bash scope hook without executing any shell commands."""

from types import SimpleNamespace

import pytest
from hooks import scope


@pytest.fixture
def task(tmp_path, monkeypatch):
    root = tmp_path / "task"
    skills = tmp_path / "plugin" / "skills"
    for path in (root / "state", root / "my sql", skills, tmp_path / "other"):
        path.mkdir(parents=True)
    (root / "state/last_user_prompt.txt").write_text("生成特征表 SQL", encoding="utf-8")
    config = SimpleNamespace(read_scope_enabled=True, read_scope_strict=True)
    monkeypatch.setattr(scope, "workspace", lambda *args, **kwargs: root)
    monkeypatch.setattr(scope, "plugin_root", lambda: skills.parent)
    monkeypatch.setattr(scope, "_home_dir", lambda: tmp_path)
    monkeypatch.setattr(scope, "load_config", lambda: config)
    return root, skills, config


def guarded(command, cwd):
    result = scope.guard_bash(
        {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}
    )
    if result is None:
        return False
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    return True


def test_allowed_find_roots(task):
    root, skills, _ = task
    for command in [
        "find",
        "find -name '*.sql'",
        "find . -type f | head",
        "find 'my sql' -type f",
        "find . -name 'find me.sql'",
        f'find "{root / "my sql"}" -print',
        f"find {root} -type f",
        f'find -P "{root}" "{skills}" -name "*.md"',
        'find "$DE_AGENT_WORKSPACE" -type f',
        "find ${DE_AGENT_WORKSPACE}/state",
        'find "$CODEAGENT3_PLUGIN_ROOT/skills"',
        "find ~/task -maxdepth 1",
        'find "$HOME/task"',
    ]:
        assert not guarded(command, root), command


@pytest.mark.parametrize(
    "command",
    [
        "find /",
        'find "/" -name "*.sql"',
        "find /home",
        "find ~",
        'find "$HOME"',
        "find ${HOME}/other",
        'find "/usr"',
        "find -P /opt",
        "find -- /",
        "find -s /",
        "find -PL .",
        "find . /",
        "find . /usr",
        "find $UNKNOWN",
        "find $DE_AGENT_WORKSPACE_OTHER",
        "find $(pwd)",
        'echo "$(find /)"',
        "sh -c 'find /'",
        "/usr/bin/find /",
        "find * -type f",
        "find 'unclosed",
        "find -files0-from -",
        "find . -type f | find /",
        "find . && find /",
        "echo ok;find /",
        "echo ok\nfind /",
        "cd /opt && find .",
        "find . -name tasks.json",
        "find ../other",
    ],
)
def test_denied_find_roots(task, command):
    root, _, _ = task
    assert guarded(command, root)


def test_find_uses_actual_cwd_and_checks_each_root(task):
    root, skills, _ = task
    assert guarded("find .", root.parent)
    assert guarded("find -type f", root.parent)
    assert not guarded("find task plugin/skills", root.parent)
    assert guarded("find task other", root.parent)
    assert guarded(f'find "{skills}" "{skills.parent / "data"}"', root)


def test_workspace_name_with_spaces(task, monkeypatch):
    root, _, _ = task
    spaced = root.rename(root.with_name("task with spaces"))
    monkeypatch.setattr(scope, "workspace", lambda *args, **kwargs: spaced)
    assert not guarded(f'find "{spaced}"', spaced)
    assert not guarded("find " + str(spaced).replace(" ", "\\ "), spaced)
    assert not guarded('find "$DE_AGENT_WORKSPACE" -name "*.sql"', spaced)


def test_find_symlinks(task):
    root, _, _ = task
    (root / "inside").symlink_to(root / "state", target_is_directory=True)
    (root / "outside").symlink_to(root.parent / "other", target_is_directory=True)
    assert not guarded("find inside", root)
    assert guarded("find outside", root)
    assert guarded("find -L .", root)
    assert guarded("find . -follow", root)
    assert guarded(r"find . \( -type f -o -type l \) -follow", root)


def test_find_does_not_change_other_scope_rules(task):
    root, _, config = task
    assert not guarded("ls /usr/bin", root)
    assert guarded("cat /etc/hosts", root)
    config.read_scope_strict = False
    assert not guarded("find /", root)
    assert guarded("find . -name tasks.json", root)
    assert guarded(f"find {root.parent / 'plugin' / 'hooks'}", root)
    sibling = root.parent / "other"
    (sibling / "state").mkdir()
    (sibling / "state/last_user_prompt.txt").touch()
    assert guarded(f"find {sibling}", root)
    config.read_scope_strict = True
    config.read_scope_enabled = False
    assert not guarded("find /", root)
    config.read_scope_enabled = True
    (root / "state/last_user_prompt.txt").write_text("你好", encoding="utf-8")
    assert not guarded("find /", root)
