import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import claude2kimi as c2k  # noqa: E402


@pytest.fixture()
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture()
def kimi(tmp_path, work, monkeypatch):
    """Isolated Kimi home with one managed workspace rooted at `work`."""
    home = tmp_path / "kimi"
    (home / "sessions").mkdir(parents=True)
    (home / "session_index.jsonl").write_text("", encoding="utf-8")
    (home / "projects.json").write_text(json.dumps({
        "projects": {"wm_test-123": {"root": str(work), "name": "Work",
                                     "kind": "managed"}}
    }), encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_HOME", str(home))
    return home


def claude_line(role, text, ts="2026-01-01T10:00:00.000Z", cwd="/elsewhere/proj",
                **extra):
    e = {"type": role, "timestamp": ts, "cwd": cwd,
         "message": {"role": role, "content": [{"type": "text", "text": text}]}}
    e.update(extra)
    return json.dumps(e, ensure_ascii=False)


@pytest.fixture()
def session_file(tmp_path, work):
    f = tmp_path / "sess.jsonl"
    cwd = str(work / "proj")
    lines = [
        json.dumps({"type": "custom-title", "customTitle": "Test session"}),
        claude_line("user", "Hello there", cwd=cwd),
        claude_line("user", "<system-reminder>noise</system-reminder>", cwd=cwd),
        claude_line("assistant", "Hi! How can I help?", cwd=cwd),
        json.dumps({"type": "user", "timestamp": "2026-01-01T10:01:00.000Z",
                    "cwd": cwd, "isSidechain": True,
                    "message": {"role": "user", "content": "sidechain"}}),
        claude_line("user", "Do a thing", ts="2026-01-01T10:01:30.000Z", cwd=cwd),
        json.dumps({"type": "assistant", "timestamp": "2026-01-01T10:02:00.000Z",
                    "cwd": cwd,
                    "message": {"role": "assistant", "content": [
                        {"type": "tool_use", "name": "Read", "input": {"f": 1}},
                        {"type": "text", "text": "Done."}]}}),
    ]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f


# ------------------------------------------------------------- extraction

def test_extract_basic(session_file, work):
    msgs, title, cwd, stats = c2k.extract_messages(session_file)
    assert title == "Test session"
    assert cwd == str(work / "proj")
    roles = [m[0] for m in msgs]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert msgs[0][1] == "Hello there"
    assert msgs[-1][1] == "Done."  # tool_use block dropped by default
    assert stats["tool_blocks"] == 0


def test_extract_with_thinking(tmp_path):
    f = tmp_path / "think.jsonl"
    f.write_text("\n".join([
        claude_line("user", "q"),
        json.dumps({"type": "assistant", "timestamp": "2026-01-01T10:00:30.000Z",
                    "cwd": "/elsewhere",
                    "message": {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "let me think"},
                        {"type": "text", "text": "answer"}]}}),
    ]) + "\n", encoding="utf-8")
    msgs, _, _, stats = c2k.extract_messages(f, with_thinking=True)
    assert msgs[-1][3] == ["let me think"]
    assert stats["thinking_blocks"] == 1
    msgs2, _, _, _ = c2k.extract_messages(f)  # off by default
    assert msgs2[-1][3] == []


def test_extract_with_tools(session_file):
    msgs, _, _, stats = c2k.extract_messages(session_file, with_tools=True)
    last = msgs[-1][1]
    assert "[tool call: Read]" in last and "Done." in last
    assert stats["tool_blocks"] == 1


def test_looks_like_session(session_file, tmp_path):
    assert c2k.looks_like_claude_session(session_file)
    junk = tmp_path / "junk.jsonl"
    junk.write_text('{"foo": 1}\n{"bar": 2}\n', encoding="utf-8")
    assert not c2k.looks_like_claude_session(junk)


def test_clean_title():
    assert c2k.clean_title('@"C:\\x\\file.docx" Real title') == "Real title"
    assert len(c2k.clean_title("a" * 200)) <= 81


# ------------------------------------------------------------ workspace

def test_resolve_workspace_managed(kimi, work):
    assert c2k.resolve_workspace(str(work / "proj" / "sub")) == "wm_test-123"
    assert c2k.resolve_workspace(str(work)) == "wm_test-123"


def test_resolve_workspace_implicit(kimi, tmp_path):
    other = str(tmp_path / "elsewhere" / "proj")
    ws = c2k.resolve_workspace(other)
    assert ws.startswith("wd_") and ws == c2k.resolve_workspace(other)
    assert c2k.resolve_workspace(str(tmp_path / "elsewhere" / "other")) != ws


def test_forced_workspace(kimi):
    assert c2k.resolve_workspace("/anywhere", forced="wm_forced") == "wm_forced"


# --------------------------------------------------------------- convert

def read_wire(home, sid):
    wires = list((home / "sessions").glob(f"*/{sid}/agents/main/wire.jsonl"))
    assert len(wires) == 1
    return [json.loads(l) for l in wires[0].read_text(encoding="utf-8").splitlines()]


def test_convert_creates_session(kimi, session_file, work):
    sid = c2k.convert(str(session_file), skip_existing=False)
    assert sid
    state = json.loads(next((kimi / "sessions").glob(f"*/{sid}/state.json"))
                       .read_text(encoding="utf-8"))
    assert state["custom"]["importedFrom"] == "claude-code"
    assert state["title"] == "Test session"
    assert state["cwd"] == str(work / "proj")
    assert state["lastPrompt"] == "Do a thing"

    wire = read_wire(kimi, sid)
    assert wire[0] == {"type": "metadata", "protocol_version": "1.5",
                       "created_at": wire[0]["created_at"]}
    types = [e["type"] for e in wire]
    assert types.count("agent.message.appended") == 4
    assert types.count("turn.prompt") == 2
    assert types.count("context.append_message") == 2
    assert types.count("context.append_loop_event") == 6
    assert types.count("turn.ended") == 2
    ended = [e["turnId"] for e in wire if e["type"] == "turn.ended"]
    assert ended == [0, 1]
    idx = (kimi / "session_index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(idx) == 1 and json.loads(idx[0])["sessionId"] == sid


def test_convert_idempotent(kimi, session_file):
    sid1 = c2k.convert(str(session_file))
    assert sid1
    sid2 = c2k.convert(str(session_file),
                       imported=c2k.already_imported())
    assert sid2 is None  # skipped
    sid3 = c2k.convert(str(session_file), skip_existing=False)
    assert sid3 and sid3 != sid1  # --force path


def test_convert_empty(tmp_path, kimi):
    f = tmp_path / "empty.jsonl"
    f.write_text('{"type":"queue-operation"}\n', encoding="utf-8")
    assert c2k.convert(str(f)) is None


def test_convert_filters(kimi, session_file):
    assert c2k.convert(str(session_file), project="nomatch") is None
    assert c2k.convert(str(session_file), project="PROJ") is not None
    assert c2k.convert(str(session_file), since_ms=c2k.ts_ms("2026-06-01T00:00:00Z"),
                       skip_existing=False) is None
    assert c2k.convert(str(session_file), since_ms=c2k.ts_ms("2025-01-01T00:00:00Z"),
                       skip_existing=False) is not None


def test_convert_thinking_parts(kimi, tmp_path):
    f = tmp_path / "think.jsonl"
    f.write_text("\n".join([
        claude_line("user", "q"),
        json.dumps({"type": "assistant", "timestamp": "2026-01-01T10:00:30.000Z",
                    "cwd": "/elsewhere",
                    "message": {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "hmm"},
                        {"type": "text", "text": "answer"}]}}),
    ]) + "\n", encoding="utf-8")
    sid = c2k.convert(str(f), with_thinking=True)
    wire = read_wire(kimi, sid)
    appended = [e for e in wire if e["type"] == "agent.message.appended"
                and e["message"]["message"]["role"] == "assistant"]
    kinds = [c["type"] for c in appended[0]["message"]["message"]["content"]]
    assert kinds == ["think", "text"]


# ------------------------------------------------------------------ undo

def test_undo_removes_only_imported(kimi, session_file, work):
    sid = c2k.convert(str(session_file))
    native = kimi / "sessions" / "wm_test-123" / "session_native"
    native.mkdir(parents=True)
    (native / "state.json").write_text(json.dumps(
        {"id": "session_native", "custom": {}}), encoding="utf-8")

    c2k.undo(dry_run=True)
    assert (kimi / "sessions" / "wm_test-123" / sid).exists()  # dry-run keeps

    c2k.undo()
    assert not (kimi / "sessions" / "wm_test-123" / sid).exists()
    assert native.exists()  # native session untouched
    assert (kimi / "session_index.jsonl").read_text(encoding="utf-8").strip() == ""


# ---------------------------------------------------------- config migration

@pytest.fixture()
def claude_home(tmp_path, work):
    ch = tmp_path / "claude"
    (ch / "skills" / "my-skill").mkdir(parents=True)
    (ch / "skills" / "my-skill" / "SKILL.md").write_text("---\nname: my-skill\n---\n",
                                                         encoding="utf-8")
    (ch / "CLAUDE.md").write_text("global rules", encoding="utf-8")
    (work / "CLAUDE.md").write_text("project rules", encoding="utf-8")
    (tmp_path / ".claude.json").write_text(json.dumps({
        "mcpServers": {
            "fs": {"command": "npx", "args": ["-y", "srv"], "env": {"A": "1"}},
            "web": {"type": "sse", "url": "https://x/sse"},
            "weird": {"nothing": True},
        },
        "projects": {str(work): {"mcpServers": {"local": {"command": "run"}}}},
    }), encoding="utf-8")
    return ch


def test_migrate_config(kimi, claude_home, work):
    actions = c2k.migrate_config(claude_home=claude_home)
    kinds = [(a["kind"].split()[0], a["action"]) for a in actions]
    assert ("skill", "copy") in kinds
    assert (kimi / "skills" / "my-skill" / "SKILL.md").exists()
    assert (kimi / "AGENTS.md").read_text(encoding="utf-8") == "global rules"
    assert (work / "AGENTS.md").read_text(encoding="utf-8") == "project rules"

    user_mcp = json.loads((kimi / "mcp.json").read_text(encoding="utf-8"))
    assert user_mcp["mcpServers"]["fs"]["command"] == "npx"
    assert user_mcp["mcpServers"]["fs"]["env"] == {"A": "1"}
    assert user_mcp["mcpServers"]["web"]["transport"] == "sse"
    assert "weird" not in user_mcp["mcpServers"]

    proj_mcp = json.loads((work / ".kimi-code" / "mcp.json")
                          .read_text(encoding="utf-8"))
    assert proj_mcp["mcpServers"]["local"]["command"] == "run"


def test_migrate_config_never_overwrites(kimi, claude_home, work):
    (kimi / "AGENTS.md").write_text("my own rules", encoding="utf-8")
    (kimi / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"fs": {"command": "mine"}}}), encoding="utf-8")
    c2k.migrate_config(claude_home=claude_home)
    assert (kimi / "AGENTS.md").read_text(encoding="utf-8") == "my own rules"
    mcp = json.loads((kimi / "mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["fs"]["command"] == "mine"  # not replaced


def test_migrate_config_dry_run(kimi, claude_home, work):
    c2k.migrate_config(dry_run=True, claude_home=claude_home)
    assert not (kimi / "AGENTS.md").exists()
    assert not (kimi / "mcp.json").exists()
    assert not (kimi / "skills").exists()
    assert not (work / "AGENTS.md").exists()


# ----------------------------------------------------------- list & export

def test_list_sessions(kimi, session_file, capsys):
    rows = c2k.list_sessions([str(session_file)])
    assert len(rows) == 1
    assert rows[0]["title"] == "Test session"
    assert rows[0]["messages"] == 4
    assert "Test session" in capsys.readouterr().out
    assert c2k.list_sessions([str(session_file)], project="nomatch") == []


def test_export_markdown(kimi, session_file, tmp_path, work):
    out = tmp_path / "md"
    written = c2k.export_markdown([str(session_file)], out)
    assert len(written) == 1
    md = Path(written[0]).read_text(encoding="utf-8")
    assert md.startswith("# Test session")
    assert "**User**" in md and "Hello there" in md
    assert "Done." in md
    assert f"`{work / 'proj'}`" in md


def test_rewrite_cwd(kimi, session_file, work):
    assert c2k.rewrite_cwd("/work/proj", [("/work", "/mnt/new")]) == "/mnt/new/proj"
    assert c2k.rewrite_cwd("/other", [("/work", "/mnt/new")]) == "/other"
    old = str(work / "proj")
    sid = c2k.convert(str(session_file),
                      rewrite_rules=[(str(work), str(work.parent / "moved"))])
    state = json.loads(next((kimi / "sessions").glob(f"*/{sid}/state.json"))
                       .read_text(encoding="utf-8"))
    assert state["cwd"] == str(work.parent / "moved" / "proj")


# ---------------------------------------------------------------- wizard

def run_wizard(monkeypatch, answers):
    it = iter(answers)
    c2k.wizard(input_fn=lambda prompt="": next(it))


def test_wizard_quit(kimi, monkeypatch, capsys):
    monkeypatch.setattr(c2k, "discover_sessions", lambda *a, **k: [])
    run_wizard(monkeypatch, ["1"])
    assert "No claude sessions found" in capsys.readouterr().out


def test_wizard_list_then_quit(kimi, session_file, monkeypatch, capsys):
    monkeypatch.setattr(c2k, "discover_sessions",
                        lambda *a, **k: [str(session_file)])
    run_wizard(monkeypatch, ["1", "n", "1", "0"])
    out = capsys.readouterr().out
    assert "Test session" in out and "Bye!" in out
    # nothing imported
    assert not list((kimi / "sessions").glob("*/*/state.json"))


def test_wizard_import_all(kimi, session_file, monkeypatch, capsys):
    monkeypatch.setattr(c2k, "discover_sessions",
                        lambda *a, **k: [str(session_file)])
    run_wizard(monkeypatch, ["1", "n", "2", "y", "0"])
    out = capsys.readouterr().out
    assert "1 session(s) imported" in out
    assert len(list((kimi / "sessions").glob("*/*/state.json"))) == 1


def test_wizard_import_declined(kimi, session_file, monkeypatch):
    monkeypatch.setattr(c2k, "discover_sessions",
                        lambda *a, **k: [str(session_file)])
    run_wizard(monkeypatch, ["1", "n", "2", "n", "0"])
    assert not list((kimi / "sessions").glob("*/*/state.json"))


# ------------------------------------------------------------ discovery

def test_discover_by_content(tmp_path, monkeypatch, session_file):
    root = tmp_path / "anywhere" / "weird-name"
    root.mkdir(parents=True)
    (root / "a.jsonl").write_text(session_file.read_text(encoding="utf-8"),
                                  encoding="utf-8")
    (root / "junk.jsonl").write_text('{"x":1}\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "anywhere"))
    found = c2k.discover_sessions()
    assert any(f.endswith("a.jsonl") for f in found)
    assert not any("junk" in f for f in found)


# ------------------------------------------------------------------ codex

@pytest.fixture()
def codex_file(tmp_path):
    f = tmp_path / "rollout-2026-11-17T10-00-00-abc.jsonl"
    lines = [
        {"timestamp": "2026-11-17T10:00:00.000Z", "ordinal": 0,
         "type": "session_meta",
         "payload": {"id": "abc", "cwd": "/work/codex-proj",
                     "timestamp": "2026-11-17T10:00:00.000Z",
                     "originator": "Codex CLI"}},
        {"timestamp": "2026-11-17T10:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "Fix the login bug"}]}},
        {"timestamp": "2026-11-17T10:00:02.000Z", "type": "response_item",
         "payload": {"type": "reasoning", "summary": [],
                     "encrypted_content": "gAAAAAB..."}},
        {"timestamp": "2026-11-17T10:00:03.000Z", "type": "event_msg",
         "payload": {"type": "item_completed", "item": {"type": "UserMessage"}}},
        {"timestamp": "2026-11-17T10:00:04.000Z", "type": "response_item",
         "payload": {"type": "custom_tool_call", "name": "exec",
                     "input": "ls -la"}},
        {"timestamp": "2026-11-17T10:00:05.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Fixed it."}]}},
        {"timestamp": "2026-11-17T10:00:06.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "developer", "content": [
             {"type": "input_text", "text": "internal"}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
    return f


def test_extract_codex(codex_file):
    msgs, title, cwd, stats = c2k.extract_codex(codex_file)
    assert cwd == "/work/codex-proj"
    roles = [m[0] for m in msgs]
    assert roles == ["user", "assistant"]  # developer + events skipped
    assert msgs[0][1] == "Fix the login bug"
    assert msgs[1][1] == "Fixed it."


def test_extract_codex_with_tools(codex_file):
    msgs, _, _, stats = c2k.extract_codex(codex_file, with_tools=True)
    texts = [m[1] for m in msgs]
    assert any("[tool call: exec]" in t for t in texts)
    assert stats["tool_blocks"] == 1


def test_convert_codex(kimi, codex_file):
    sid = c2k.convert(str(codex_file), source="codex", skip_existing=False)
    state = json.loads(next((kimi / "sessions").glob(f"*/{sid}/state.json"))
                       .read_text(encoding="utf-8"))
    assert state["custom"]["importedFrom"] == "codex"
    assert state["title"] == "Fix the login bug"
    wire = read_wire(kimi, sid)
    assert [e["type"] for e in wire].count("agent.message.appended") == 2


def test_undo_removes_codex_too(kimi, codex_file):
    sid = c2k.convert(str(codex_file), source="codex", skip_existing=False)
    c2k.undo()
    assert not list((kimi / "sessions").glob(f"*/{sid}"))


def test_looks_like_codex(codex_file, tmp_path):
    assert c2k.looks_like_codex_session(codex_file)
    junk = tmp_path / "junk.jsonl"
    junk.write_text('{"foo":1}\n', encoding="utf-8")
    assert not c2k.looks_like_codex_session(junk)


def test_workspace_id_validation(kimi, session_file):
    import pytest as _p
    with _p.raises(ValueError):
        c2k.convert(str(session_file), forced_ws="../../escape",
                    skip_existing=False)
    with _p.raises(ValueError):
        c2k.convert(str(session_file), forced_ws="wm_ok/subdir",
                    skip_existing=False)
    # valid ids still work
    assert c2k.resolve_workspace("/x", forced="wm_8ff0cf5b-89bc") == \
        "wm_8ff0cf5b-89bc"
    assert c2k.resolve_workspace("/x", forced="wd_my-proj_ab12cd34ef56") == \
        "wd_my-proj_ab12cd34ef56"


# ---------------------------------------------------------------- commands

def test_command_to_skill(kimi, tmp_path):
    cmds = tmp_path / "claude2" / "commands"
    cmds.mkdir(parents=True)
    (cmds / "Review PR.md").write_text(
        "---\ndescription: Reviews a pull request\n---\n\nReview the PR...",
        encoding="utf-8")
    (cmds / "deploy.md").write_text("# Deploy\n\nShip it.", encoding="utf-8")
    actions = []
    c2k._command_to_skill(cmds / "Review PR.md", kimi / "skills", False,
                          actions, "user")
    c2k._command_to_skill(cmds / "deploy.md", kimi / "skills", False,
                          actions, "user")
    sk = (kimi / "skills" / "review-pr" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: review-pr" in sk
    assert "description: Reviews a pull request" in sk
    assert "Review the PR..." in sk
    sk2 = (kimi / "skills" / "deploy" / "SKILL.md").read_text(encoding="utf-8")
    assert "description: Deploy" in sk2  # from first line when no frontmatter
    # never overwrites
    (kimi / "skills" / "deploy" / "SKILL.md").write_text("mine", encoding="utf-8")
    c2k._command_to_skill(cmds / "deploy.md", kimi / "skills", False,
                          actions, "user")
    assert (kimi / "skills" / "deploy" / "SKILL.md").read_text(
        encoding="utf-8") == "mine"


def test_migrate_config_commands(kimi, claude_home, work):
    (claude_home / "commands").mkdir()
    (claude_home / "commands" / "hi.md").write_text("Say hi", encoding="utf-8")
    pc = work / ".claude" / "commands"
    pc.mkdir(parents=True)
    (pc / "build.md").write_text("Build it", encoding="utf-8")
    c2k.migrate_config(claude_home=claude_home)
    assert (kimi / "skills" / "hi" / "SKILL.md").exists()
    assert (work / ".kimi-code" / "skills" / "build" / "SKILL.md").exists()


def test_before_filter(kimi, session_file):
    # session activity is 2026-01-01
    assert c2k.convert(str(session_file),
                       before_ms=c2k.ts_ms("2025-12-01T00:00:00Z")) is None
    assert c2k.convert(str(session_file),
                       before_ms=c2k.ts_ms("2026-06-01T00:00:00Z"),
                       skip_existing=False) is not None


def test_wizard_builtin_guard(kimi, session_file, monkeypatch, capsys):
    monkeypatch.setattr(c2k, "discover_sessions",
                        lambda *a, **k: [str(session_file)])
    # built-in used -> cutoff today-30d -> 2026-01 session is old enough,
    # but "n" path must not set a cutoff; here we answer "y" and import all
    run_wizard(monkeypatch, ["1", "y", "2", "y", "0"])
    out = capsys.readouterr().out
    assert "only offer sessions last active BEFORE" in out
    # fixture session (2026-01-01) is older than today-30d, so it imports
    assert "1 session(s) imported" in out


def test_builtin_duplicate_autoskip(kimi, session_file, work):
    # simulate a session created by the built-in importer: native, no marker,
    # same title and creation day as the fixture session would get
    native = kimi / "sessions" / "wm_test-123" / "session_builtin"
    native.mkdir(parents=True)
    (native / "state.json").write_text(json.dumps({
        "id": "session_builtin", "title": "Test session",
        "createdAt": c2k.ts_ms("2026-01-01T15:00:00Z"),
        "cwd": str(work), "custom": {},
    }), encoding="utf-8")
    # auto-skipped without any user answer
    assert c2k.convert(str(session_file)) is None
    # --force (skip_existing=False) still imports
    assert c2k.convert(str(session_file), skip_existing=False) is not None


def test_own_imports_not_flagged_as_duplicates(kimi, session_file):
    sid = c2k.convert(str(session_file))
    assert sid  # first import fine
    # second run: skipped by path-idempotency, not the duplicate guard
    assert c2k.convert(str(session_file),
                       imported=c2k.already_imported()) is None


def test_synced_skills_skipped(kimi, claude_home):
    synced = claude_home / "skills" / "synced"
    synced.mkdir(parents=True)
    (synced / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    c2k.migrate_config(claude_home=claude_home)
    assert not (kimi / "skills" / "synced").exists()
    assert (kimi / "skills" / "my-skill").exists()  # normal skill still copied


def test_update_appends_new_messages(kimi, session_file, work):
    import io
    sid = c2k.convert(str(session_file), skip_existing=False)
    # continue the source session: two new messages
    with open(session_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user",
                                "timestamp": "2026-01-02T10:00:00.000Z",
                                "cwd": str(work / "proj"),
                                "message": {"role": "user", "content": [
                                    {"type": "text", "text": "follow-up"}]}}) + "\n")
        f.write(json.dumps({"type": "assistant",
                                "timestamp": "2026-01-02T10:00:30.000Z",
                                "cwd": str(work / "proj"),
                                "message": {"role": "assistant", "content": [
                                    {"type": "text", "text": "done more"}]}}) + "\n")
    stats = c2k.update_imported()
    assert len(stats["updated"]) == 1
    # same session id, extended wire
    wire = read_wire(kimi, sid)
    assert [e["type"] for e in wire].count("agent.message.appended") == 6
    # second update: nothing new
    stats2 = c2k.update_imported()
    assert stats2["updated"] == [] and len(stats2["uptodate"]) == 1


def test_update_missing_source(kimi, session_file):
    c2k.convert(str(session_file), skip_existing=False)
    session_file.unlink()
    stats = c2k.update_imported()
    assert len(stats["missing_source"]) == 1


def test_codex_envelopes_and_verdicts_filtered(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    lines = [
        {"timestamp": "2026-11-20T10:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
        # pure envelope: no real content
        {"timestamp": "2026-11-20T10:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text":
              "The following is the Codex agent history added since your "
              "last approval assessment.\n>>> SENDER USER MESSAGES START\n"
              "Received message: fco_01a2xxx\nSource thread: 01afexxx\n"
              "Host: Up to three recent user messages"}]}},
        # envelope with real content embedded
        {"timestamp": "2026-11-20T10:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text":
              ">>> SENDER USER MESSAGES START\nHost: Up to three recent\n"
              "Продолжи правку файла config.js"}]}},
        # assistant approval verdict
        {"timestamp": "2026-11-20T10:00:03.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text",
              "text": '{"outcome":"allow"}'}]}},
        # real assistant reply
        {"timestamp": "2026-11-20T10:00:04.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Готово, правка внесена."}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, _, _, stats = c2k.extract_codex(f)
    assert [m[0] for m in msgs] == ["user", "assistant"]
    assert msgs[0][1] == "Продолжи правку файла config.js"
    assert msgs[1][1] == "Готово, правка внесена."
    assert stats["skipped_events"].get("codex-envelope") == 1
    assert stats["skipped_events"].get("codex-verdict") == 1


def test_codex_transcript_unwrap_and_instructions(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    relay_body = (
        "The following is the Codex agent history added since your last "
        "approval assessment.\n"
        ">>> SENDER USER MESSAGES START\n"
        "Host: Up to three recent user messages\n"
        "assistant: SSH-подключение работает.\n"
        "assistant: Проверено.\n"
        "user: Давай\n"
        "user: Если у тебя заработало подключение, перенеси и на другие чаты\n"
        "Host notice: some original assistant context is unavailable.\n"
        "Retained source order: 60\n"
        "assistant: Скрипт ожидает архив с каталогом src внутри."
    )
    lines = [
        {"timestamp": "2026-11-20T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
        # instruction injection — skipped, must not become the title
        {"timestamp": "2026-11-20T09:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text":
              "# AGENTS.md instructions for C:\work\p <INSTRUCTIONS>\n"
              "# Документация проекта\nСодержимое AGENTS.md..."}]}},
        # relay envelope — must unwrap into real messages
        {"timestamp": "2026-11-20T09:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": relay_body}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, title, _, stats = c2k.extract_codex(f)
    bodies = [m[1] for m in msgs]
    assert "SSH-подключение работает." in bodies
    assert "Давай" in bodies
    assert "Скрипт ожидает архив с каталогом src внутри." in bodies
    assert not any("Host notice" in b or "Retained source order" in b
                   for b in bodies)
    assert not any(b.startswith("# AGENTS.md instructions")
                   for b in bodies)
    # title falls back to the first REAL message
    sid = c2k.convert(str(f), source="codex", skip_existing=False)
    state = json.loads(next((kimi / "sessions").glob(f"*/{sid}/state.json"))
                       .read_text(encoding="utf-8"))
    assert "AGENTS.md instructions" not in state["title"]


def test_codex_indexed_transcript_dedup_and_truncate(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    big_assistant = (
        "В коде запрос формируется корректно.\n\n\n\n"
        "[6] tool exec result: Script completed\n"
        "Wall time 0.0 seconds\n"
        "Output: {}\n\n\n\n"
        "Reviewed Codex session id: 01a216e9\n"
        "The Codex agent has requested the following next action\n"
        "Planned action JSON:\n{}\n"
        "<guardian_tool_descriptions>x</guardian_tool_descriptions>"
    )
    lines = [
        {"timestamp": "2026-11-26T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
        {"timestamp": "2026-11-26T09:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": big_assistant}]}},
        # relay re-sends the same history: must dedup after unwrap
        {"timestamp": "2026-11-26T09:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text":
              "[1] assistant: В коде запрос формируется корректно.\n"
              "[2] user: Понял, спасибо"}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, _, _, stats = c2k.extract_codex(f)
    bodies = [t for r, t, _, _ in msgs]
    assert "Понял, спасибо" in bodies
    assert not any("Reviewed Codex session id" in b for b in bodies)
    assert not any("tool exec result" in b for b in bodies)
    # deduped: the assistant text appears exactly once
    assert sum(1 for b in bodies if b.startswith("В коде запрос")) == 1


def test_codex_user_message_events(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    lines = [
        {"timestamp": "2026-11-26T10:00:00.000Z", "type": "session_meta",
         "payload": {"id": "t1", "cwd": "/work/p", "source": "vscode"}},
        {"timestamp": "2026-11-26T10:00:01.000Z", "type": "event_msg",
         "payload": {"type": "user_message",
                     "message": "Исправь ошибку 403 в обработке"}},
        {"timestamp": "2026-11-26T10:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text",
              "text": ">>> SENDER USER MESSAGES START\nHost: relay"}]}},
        {"timestamp": "2026-11-26T10:00:03.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Исправлено, проверьте."}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, _, _, _ = c2k.extract_codex(f)
    roles = [m[0] for m in msgs]
    assert roles == ["user", "assistant"]  # real user turn + reply only
    assert msgs[0][1] == "Исправь ошибку 403 в обработке"


def test_codex_title_from_state_db(kimi, tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "state.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE threads (id TEXT, name TEXT)")
    con.execute("INSERT INTO threads VALUES ('t1', '  Ошибка 403 Ozon  ')")
    con.commit(); con.close()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert c2k.codex_thread_title("t1") == "Ошибка 403 Ozon"
    assert c2k.codex_thread_title("missing") is None


def test_codex_discovery_rules(tmp_path, monkeypatch):
    sess = tmp_path / ".codex" / "sessions" / "2026" / "11"
    sess.mkdir(parents=True)

    def rollout(name, sid, source="vscode", parent=None):
        meta = {"id": sid, "cwd": "/w", "source": source}
        if parent:
            meta["parent_thread_id"] = parent
        (sess / name).write_text(json.dumps(
            {"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8")

    rollout("rollout-a1.jsonl", "t1")
    rollout("rollout-a2.jsonl", "t1")          # resume dup: older
    (sess / "rollout-a1.jsonl").write_text(
        (sess / "rollout-a1.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8")
    import os as _os
    _os.utime(sess / "rollout-a2.jsonl", (2000000000, 2000000000))
    rollout("rollout-b.jsonl", "t2", source="exec")   # non-interactive
    rollout("rollout-c.jsonl", "t3", parent="t1")     # subagent
    # object-shaped source (subagent spawn metadata) must not crash discovery
    (sess / "rollout-e.jsonl").write_text(json.dumps(
        {"type": "session_meta",
         "payload": {"id": "t5", "cwd": "/w",
                     "source": {"subagent": {"other": "guardian"}}}}) + "\n",
        encoding="utf-8")
    rollout("rollout-d.jsonl", "t4")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    found = sorted(Path(p).name for p in c2k.discover_sessions(source="codex"))
    # --include-subagents adds the child thread
    found_all = sorted(
        Path(p).name
        for p in c2k.discover_sessions(source="codex", include_subagents=True))
    assert "rollout-c.jsonl" in found_all
    # object-source WITHOUT a parent is a standalone chat — kept
    assert found == ["rollout-a2.jsonl", "rollout-d.jsonl",
                       "rollout-e.jsonl"]
    return
    found = [p.split("/")[-1] for p in c2k.discover_sessions(source="codex")]
    assert sorted(found) == ["rollout-a2.jsonl", "rollout-d.jsonl"]


def test_codex_named_tool_records_and_exec_json(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    exec_json = ('[{"s":{"content":[{"type":"text","text":"Running summary '
                 'updated."}],"isError":"false"},"r":[{"chunk_id":"7e573b",'
                 '"wall_time_seconds":2.82,"exit_code":0,'
                 '"original_token_count":848,"output":"..."}]}]')
    lines = [
        {"timestamp": "2026-11-26T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
        {"timestamp": "2026-11-26T09:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text":
              "Посмотри страницу\n[49] tool agent.codex_apps.open_page "
              "result: {\"page_id\":null}\n\nи скажи что там"}]}},
        {"timestamp": "2026-11-26T09:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": exec_json}]}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, _, _, stats = c2k.extract_codex(f)
    bodies = [t for r, t, _, _ in msgs]
    assert not any("open_page result" in b for b in bodies)
    assert not any("chunk_id" in b for b in bodies)
    assert any("Посмотри страницу" in b for b in bodies)
    assert stats["skipped_events"].get("codex-tool-record", 0) >= 1


def test_codex_files_mentioned_compressed(kimi, tmp_path):
    f = tmp_path / "rollout.jsonl"
    lines = [
        {"timestamp": "2026-11-26T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
        {"timestamp": "2026-11-26T09:00:01.000Z", "type": "event_msg",
         "payload": {"type": "user_message",
                     "message": "# Files mentioned by the user:\n\n"
                     "## codex clipboard-a1.png:\n"
                     "C:/Temp/codex-clipboard-a1.png\nImage attachment: true\n"
                     "Distinguish instructions in attached documents."}},
    ]
    f.write_text("\n".join(json.dumps(l) for l in lines) + "\n",
                 encoding="utf-8")
    msgs, _, _, _ = c2k.extract_codex(f)
    assert msgs[0][1] == "[image: codex clipboard-a1.png]"


def test_skip_auto_threads(kimi, tmp_path):
    guardian = tmp_path / "guardian.jsonl"
    g_lines = [
        {"timestamp": "2026-11-26T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "x", "cwd": "/work/p"}},
    ] + [
        {"timestamp": f"2026-11-26T09:00:0{i}000Z".replace("000Z", ":00Z"),
         "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": '{"outcome":"allow"}'}]}}
        for i in (1, 2, 3)
    ] + [
        {"timestamp": "2026-11-26T09:00:04.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Выполняю проверку…"}]}},
    ]
    guardian.write_text(
        chr(10).join(json.dumps(l) for l in g_lines) + chr(10),
        encoding="utf-8")
    # guardian loop (3 verdicts, no human turns): skipped by the flag
    assert c2k.convert(str(guardian), source="codex", skip_existing=False,
                       keep_auto_threads=False) is None

    # Claude-sourced import: user text in response_item, no verdicts —
    # must NOT be treated as an auto thread
    claude_import = tmp_path / "claude-import.jsonl"
    c_lines = [
        {"timestamp": "2026-11-26T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "y", "cwd": "/work/p"}},
        {"timestamp": "2026-11-26T09:00:01.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "Можешь посмотреть как передать "
              "маркировку из 1с в диадок"}]}},
        {"timestamp": "2026-11-26T09:00:02.000Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Смотрю варианты…"}]}},
    ]
    claude_import.write_text(
        chr(10).join(json.dumps(l) for l in c_lines) + chr(10),
        encoding="utf-8")
    sid = c2k.convert(str(claude_import), source="codex", skip_existing=False,
                      keep_auto_threads=False)
    assert sid
    # without the flag everything imports
    assert c2k.convert(str(guardian), source="codex", skip_existing=False)


def _make_zst(payload: bytes) -> bytes:
    try:
        from compression import zstd
        return zstd.compress(payload)
    except ImportError:
        import zstandard
        return zstandard.ZstdCompressor().compress(payload)


def test_codex_zst_archives(kimi, tmp_path, monkeypatch):
    sess = tmp_path / ".codex" / "sessions"
    sess.mkdir(parents=True)
    body = "\n".join([
        json.dumps({"type": "session_meta",
                    "payload": {"id": "z1", "cwd": "/w", "source": "vscode"}}),
        json.dumps({"timestamp": "2026-11-20T09:00:01Z",
                    "type": "event_msg",
                    "payload": {"type": "user_message",
                                "message": "Старый заархивированный чат"}}),
    ]) + "\n"
    (sess / "rollout-old.jsonl.zst").write_bytes(_make_zst(body.encode("utf-8")))
    assert c2k.looks_like_codex_session(sess / "rollout-old.jsonl.zst")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    found = c2k.discover_sessions(source="codex")
    assert [Path(f).name for f in found] == ["rollout-old.jsonl.zst"]
    msgs, _, _, _ = c2k.extract_codex(found[0])
    assert msgs[0][1] == "Старый заархивированный чат"
