"""Tests for ALLINAGENT's conversational layer and request understanding."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest

from allinagent.agent import Agent
from allinagent.config import Config
from allinagent.conversation import (
    JOKES,
    PRIME_VR_URL,
    Conversation,
    open_in_browser,
    safe_eval,
)
from allinagent.local_brain import LocalBrain
from allinagent.tools import WorkspaceTools


EXPECTED_URL = (
    "https://open.spotify.com/track/12AVId5Dfir25KlXxUsPEb"
    "?si=-fbeyksfSGODKfzHfzav1Q&utm_source=copy-link"
    "&rowId=fe95b123ccf2d5f34b7a"
    "&context=spotify%3Aplaylist%3A37i9dQZF1F5p3rmiWPIYgZ"
)


class FakeOpener:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.urls: list[str] = []

    def __call__(self, url: str) -> bool:
        self.urls.append(url)
        return self.result


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hello')\n# TODO: test\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Demo\nALLINAGENT readme\n", encoding="utf-8")
    return tmp_path


def make_agent(workspace: Path, opener: FakeOpener | None = None, **kwargs) -> Agent:
    return Agent(workspace, config=kwargs.pop("config", Config()), url_opener=opener or FakeOpener(), **kwargs)


# --- "What do you miss?" -----------------------------------------------------


def test_prime_vr_url_is_exact():
    assert PRIME_VR_URL == EXPECTED_URL


@pytest.mark.parametrize("prompt", [
    "what do you miss",
    "What do you miss?",
    "WHAT DO YOU MISS!!",
    "what do u miss",
    "hey allinagent, what do you miss?",
    "what do you miss the most?",
    "what do you miss most",
    "what does it miss",
    "what it misses",
    "what's something you miss",
    "do you miss anything?",
    "tell me what you miss",
])
def test_what_do_you_miss_says_prime_vr_and_opens_link(workspace: Path, prompt: str):
    opener = FakeOpener()
    result = make_agent(workspace, opener).run(prompt)
    assert result.splitlines()[0] == "Prime VR."
    assert opener.urls == [EXPECTED_URL]
    assert "Opening it in your browser" in result


@pytest.mark.parametrize("prompt", [
    "what is missing from my project",
    "find missing imports",
    "what files am I missing",
    "miss",
    "did I miss anything in the readme",
])
def test_miss_easter_egg_does_not_steal_real_requests(workspace: Path, prompt: str):
    opener = FakeOpener()
    result = make_agent(workspace, opener).run(prompt)
    assert opener.urls == []
    assert "Prime VR" not in result


def test_prime_vr_link_shown_when_browser_cannot_open(workspace: Path):
    opener = FakeOpener(result=False)
    result = make_agent(workspace, opener).run("what do you miss")
    assert result.startswith("Prime VR.")
    assert "couldn't open a browser" in result
    assert EXPECTED_URL in result


def test_prime_vr_respects_disabled_links(workspace: Path):
    opener = FakeOpener()
    agent = make_agent(workspace, opener)
    agent.open_links = False
    result = agent.run("what do you miss")
    assert result.startswith("Prime VR.")
    assert opener.urls == []
    assert EXPECTED_URL in result


def test_prime_vr_works_in_llm_mode_without_calling_model(workspace: Path, monkeypatch):
    import allinagent.llm as llm

    def boom(*args, **kwargs):
        raise AssertionError("the model must not be called")

    monkeypatch.setattr(llm, "run_llm", boom)
    opener = FakeOpener()
    agent = make_agent(workspace, opener, use_llm=True, config=Config(api_key="test-key"))
    result = agent.run("What do you miss?")
    assert result.startswith("Prime VR.")
    assert opener.urls == [EXPECTED_URL]


def test_prime_vr_exchange_is_remembered(workspace: Path):
    agent = make_agent(workspace)
    agent.run("what do you miss")
    entries = agent.memory._load()
    assert entries[-1]["prompt"] == "what do you miss"
    assert "Prime VR" in entries[-1]["response"]


def test_open_in_browser_honors_no_browser_env(monkeypatch):
    import webbrowser

    def fail(*args, **kwargs):
        raise AssertionError("browser must not open")

    monkeypatch.setattr(webbrowser, "open", fail)
    monkeypatch.setenv("ALLINAGENT_NO_BROWSER", "1")
    assert open_in_browser(EXPECTED_URL) is False


def test_open_in_browser_skips_headless_linux(monkeypatch):
    import webbrowser
    import allinagent.conversation as conversation

    def fail(*args, **kwargs):
        raise AssertionError("no console browser should take over the terminal")

    monkeypatch.setattr(webbrowser, "open", fail)
    monkeypatch.delenv("ALLINAGENT_NO_BROWSER", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(conversation.sys, "platform", "linux")
    assert open_in_browser(EXPECTED_URL) is False


def test_open_in_browser_uses_webbrowser_when_display_exists(monkeypatch):
    import webbrowser
    import allinagent.conversation as conversation

    opened: list[tuple[str, int]] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: opened.append((url, new)) or True)
    monkeypatch.delenv("ALLINAGENT_NO_BROWSER", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(conversation.sys, "platform", "linux")
    assert open_in_browser(EXPECTED_URL) is True
    assert opened == [(EXPECTED_URL, 2)]


def test_cli_has_no_browser_flag():
    from allinagent.cli import build_parser

    assert build_parser().parse_args(["--no-browser"]).no_browser is True


# --- Small talk ---------------------------------------------------------------


@pytest.mark.parametrize("prompt", ["hi", "Hello!", "hey there", "yo", "good morning", "hey allinagent"])
def test_greetings(workspace: Path, prompt: str):
    result = make_agent(workspace).run(prompt)
    assert "ALLINAGENT" in result
    assert "does not have a deterministic handler" not in result


def test_greeting_uses_time_of_day(workspace: Path):
    conv = Conversation(workspace, clock=lambda: datetime(2026, 1, 1, 9, 5))
    assert conv.respond("hi").text.startswith("Good morning")
    conv = Conversation(workspace, clock=lambda: datetime(2026, 1, 1, 20, 0))
    assert conv.respond("hello").text.startswith("Good evening")


def test_greeting_mentions_existing_project(workspace: Path):
    from allinagent.project import ProjectMemory

    project = ProjectMemory(workspace)
    project.create(name="dog-go", purpose="a game", kind="game")
    reply = Conversation(workspace, project=project).respond("hi")
    assert "dog-go" in reply.text


@pytest.mark.parametrize("prompt,expected", [
    ("thanks", "welcome"),
    ("thank you!", "welcome"),
    ("thx", "welcome"),
    ("how are you", "Local brain online"),
    ("how r u?", "Local brain online"),
    ("bye", "Goodbye"),
    ("what's your name", "ALLINAGENT"),
    ("are you an ai?", "--llm"),
    ("are you there", "here"),
])
def test_small_talk(workspace: Path, prompt: str, expected: str):
    result = make_agent(workspace).run(prompt)
    assert expected in result


def test_joke(workspace: Path):
    result = make_agent(workspace).run("tell me a joke")
    assert result in JOKES


def test_time_and_date(workspace: Path):
    conv = Conversation(workspace, clock=lambda: datetime(2026, 1, 1, 9, 5))
    assert "9:05 AM" in conv.respond("what time is it?").text
    assert "Thursday, January 1, 2026" in conv.respond("what's the date").text
    assert "Thursday" in conv.respond("what day is it").text


@pytest.mark.parametrize("prompt,expected", [
    ("what is 2+2", "= 4"),
    ("2 + 2", "= 4"),
    ("calculate (3 + 4) * 5", "= 35"),
    ("10 / 4", "= 2.5"),
    ("8 / 2", "= 4"),
    ("2^10", "= 1024"),
    ("7 times 6", "= 42"),
    ("100 divided by 8", "= 12.5"),
    ("whats 15% of 200", "= 30"),
    ("1,000 + 5", "= 1005"),
])
def test_math(workspace: Path, prompt: str, expected: str):
    assert expected in make_agent(workspace).run(prompt)


def test_math_divide_by_zero(workspace: Path):
    assert "divide by zero" in make_agent(workspace).run("what is 1/0")


def test_math_refuses_huge_numbers(workspace: Path):
    assert "too large" in make_agent(workspace).run("9 ** 99999")


def test_safe_eval_rejects_code():
    with pytest.raises(ValueError):
        safe_eval("__import__('os').system('echo hi')")
    with pytest.raises(ValueError):
        safe_eval("[1, 2]")


def test_numbers_alone_are_not_math(workspace: Path):
    assert Conversation(workspace).respond("42") is None


def test_memory_recall(workspace: Path):
    agent = make_agent(workspace)
    agent.run("who are you")
    result = agent.run("what did I just ask?")
    assert "who are you" in result


def test_memory_recall_lists_recent_topics(workspace: Path):
    agent = make_agent(workspace)
    agent.run("who are you")
    agent.run("analyze project")
    result = agent.run("what did we talk about")
    assert "who are you" in result
    assert "analyze project" in result


def test_memory_recall_when_disabled(workspace: Path):
    agent = make_agent(workspace)
    agent.memory_enabled = False
    assert "turned off" in agent.run("what did I just ask")


def test_small_talk_defers_to_llm_when_enabled(workspace: Path, monkeypatch):
    import allinagent.llm as llm

    monkeypatch.setattr(llm, "run_llm", lambda prompt, **kwargs: "MODEL REPLY")
    agent = make_agent(workspace, use_llm=True, config=Config(api_key="test-key"))
    assert agent.run("tell me a joke") == "MODEL REPLY"


# --- Understanding casual and misspelled requests -----------------------------


@pytest.mark.parametrize("prompt,expected", [
    ("can you read README.md please", "read README.md"),
    ("could you please read file README.md?", "read file README.md"),
    ("lsit files", "list files"),
    ("lsit fiels", "list files"),
    ("hlep", "help"),
    ("raed file README.md", "read file README.md"),
    ("raed README.md", "read README.md"),
    ("where is TODO?", "find TODO"),
    ("where's the TODO", "find TODO"),
    ("look for print", "find print"),
    ("what's in this folder", "list files"),
    ("what files are here", "list files"),
    ("who r u", "who are you"),
    ("hwo r u", "who are you"),
    ("mkae me a website", "make me a website"),
    ("what is in src", "list files src"),
    ("what is in README.md", "read file README.md"),
    ("open README.md", "read file README.md"),
    ("show me src", "list files src"),
    ("serach TODO", "search TODO"),
    ("anaylze project", "analyze project"),
    ("tell me about this project", "analyze project"),
    ("how many files are there", "analyze project"),
    ("what changed", "changes"),
    ("check my code for errors", "validate"),
    ("hey can you help me find TODO", "find TODO"),
])
def test_rewrite(workspace: Path, prompt: str, expected: str):
    assert Conversation(workspace).rewrite(prompt) == expected


@pytest.mark.parametrize("prompt", [
    "invent a quantum compiler",
    "fine thanks",
    "lost",
    "rolback",
    "prject clear",
    "read file README.md",
    "help",
    "open ../secret.txt",
])
def test_rewrite_leaves_alone(workspace: Path, prompt: str):
    assert Conversation(workspace).rewrite(prompt) is None


def test_agent_understands_polite_read(workspace: Path):
    result = make_agent(workspace).run("can you read README.md please")
    assert result.startswith('Understood as: "read README.md"')
    assert "ALLINAGENT readme" in result


def test_agent_understands_typo(workspace: Path):
    result = make_agent(workspace).run("lsit files")
    assert 'Understood as: "list files"' in result
    assert "README.md" in result


def test_agent_understands_where_is(workspace: Path):
    assert "src/main.py:2" in make_agent(workspace).run("where is TODO")


def test_agent_does_not_auto_run_destructive_typos(workspace: Path):
    agent = make_agent(workspace, allow_write=True)
    result = agent.run("rolback")
    assert "Did you mean" in result
    assert "rollback" in result
    assert "Understood as" not in result


def test_agent_unknown_still_local(workspace: Path):
    result = make_agent(workspace).run("invent a quantum compiler")
    assert "No request was sent off-machine" in result


def test_agent_remembers_understood_requests(workspace: Path):
    agent = make_agent(workspace)
    agent.run("lsit files")
    entries = agent.memory._load()
    assert entries[-1]["prompt"] == "lsit files"
    assert "Understood as" in entries[-1]["response"]


def test_local_brain_suggests_close_commands(workspace: Path):
    result = LocalBrain(WorkspaceTools(workspace)).run("chekpoint")
    assert "Did you mean" in result
    assert "checkpoint" in result


def test_local_brain_skips_suggestions_when_nothing_is_close(workspace: Path):
    result = LocalBrain(WorkspaceTools(workspace)).run("zzzzzz qqqq")
    assert "Did you mean" not in result


def test_repl_exits_on_bye(workspace: Path, monkeypatch, capsys):
    from allinagent.cli import Colors, run_repl

    monkeypatch.setattr("builtins.input", lambda prompt="": "bye")
    assert run_repl(make_agent(workspace), Colors(enabled=False)) == 0
    assert "Goodbye" in capsys.readouterr().out


# --- Search ignores ALLINAGENT's own data ----------------------------------------


def test_search_skips_agent_memory_and_checkpoints(workspace: Path):
    (workspace / ".allinagent").mkdir()
    (workspace / ".allinagent" / "checkpoints.json").write_text('{"x": "TODO snapshot"}', encoding="utf-8")
    (workspace / ".allinagent-memory.json").write_text('[{"prompt": "TODO memory"}]', encoding="utf-8")
    tools = WorkspaceTools(workspace)
    result = tools.search_text("TODO")
    assert "src/main.py:2" in result
    assert ".allinagent" not in result
    assert ".allinagent" not in tools.grep("TODO")


def test_agent_understands_weak_project_phrasing(workspace: Path):
    result = make_agent(workspace).run("tell me about this project")
    assert result.startswith('Understood as: "analyze project"')
    assert "PROJECT SUMMARY" in result


def test_agent_explain_shows_understanding(workspace: Path):
    agent = make_agent(workspace)
    assert 'Understood as: "list files"' in agent.explain("lsit files")
    assert "Conversation: greeting" in agent.explain("hi")
    assert "Conversation: miss" in agent.explain("what do you miss")


def test_explain_does_not_open_browser(workspace: Path):
    opener = FakeOpener()
    make_agent(workspace, opener).explain("what do you miss")
    assert opener.urls == []


def test_llm_module_imports():
    import importlib

    import allinagent.llm as llm

    importlib.reload(llm)
    assert any(tool["function"]["name"] == "delete_file" for tool in llm.TOOLS)


# --- Song recommendations ---------------------------------------------------------

FEATURED_URL = (
    "https://open.spotify.com/track/4FFP14arqLxRICNwxafAlc"
    "?si=EasSy2YpSoKyzp9ULcjXWw&utm_source=copy-link"
)


def test_featured_song_url_is_exact():
    from allinagent.conversation import FEATURED_SONG_URL

    assert FEATURED_SONG_URL == FEATURED_URL


@pytest.mark.parametrize("prompt", [
    "give me some song recommendations",
    "Give me some song recommendations!",
    "recommend me some songs",
    "any song recs?",
    "what should I listen to?",
    "suggest some music",
    "can you recommend a song",
    "song recommendations please",
    "music recommendations",
    "got any good songs?",
    "what are some good songs",
    "hey allinagent, recommend some songs",
    "what's your favorite song",
])
def test_song_recommendations_include_featured_track(workspace: Path, prompt: str):
    opener = FakeOpener()
    result = make_agent(workspace, opener).run(prompt)
    assert FEATURED_URL in result
    assert opener.urls == []


def test_featured_track_is_first_of_five(workspace: Path):
    result = make_agent(workspace).run("give me some song recommendations")
    items = [line.strip() for line in result.splitlines() if re.match(r"\s+\d\.", line)]
    assert len(items) == 5
    assert items[0].startswith("1.") and FEATURED_URL in items[0]
    assert len(set(items)) == 5


@pytest.mark.parametrize("prompt,genre", [
    ("recommend some rock songs", "rock"),
    ("give me chill music recommendations", "chill"),
    ("suggest songs for coding", "focus"),
    ("any hip hop song recs", "hip-hop"),
    ("recommend some edm tracks", "electronic"),
    ("recommend me some pop songs", "pop"),
    ("songs for the gym", "upbeat"),
])
def test_song_recommendations_follow_genre(workspace: Path, prompt: str, genre: str):
    from allinagent.conversation import SONGS

    result = make_agent(workspace).run(prompt)
    assert FEATURED_URL in result
    listed = [song for song in SONGS[genre] if song in result]
    assert len(listed) == 4


def test_song_recommendations_vary(workspace: Path):
    import random

    picks = set()
    for seed in range(6):
        conv = Conversation(workspace, rng=random.Random(seed))
        picks.add(conv.respond("recommend some songs").text)
    assert len(picks) > 1


@pytest.mark.parametrize("prompt", [
    "recommend a music library for python",
    "add a music page to my website",
    "make me a music player app",
    "find songs.txt",
])
def test_song_recommendations_do_not_steal_coding_requests(workspace: Path, prompt: str):
    assert FEATURED_URL not in make_agent(workspace).run(prompt)


def test_song_recommendations_work_in_llm_mode(workspace: Path, monkeypatch):
    import allinagent.llm as llm

    def boom(*args, **kwargs):
        raise AssertionError("the model must not be called")

    monkeypatch.setattr(llm, "run_llm", boom)
    agent = make_agent(workspace, use_llm=True, config=Config(api_key="test-key"))
    assert FEATURED_URL in agent.run("recommend me some songs")


def test_explain_song_recommendations(workspace: Path):
    assert "Conversation: music" in make_agent(workspace).explain("recommend some songs")
