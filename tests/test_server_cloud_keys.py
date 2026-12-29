"""A cloud key saved in the app must reach the converter, not only `.env`."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from twomarkdown.agents import image_ocr, page_review
from twomarkdown.config import llm_config
from twomarkdown.server import host
from twomarkdown.server.app import app


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / ".env"
    monkeypatch.setattr(host, "_ENV_PATH", path)
    monkeypatch.setattr(host, "_invalidate_probe_caches", lambda: None)
    return path


def test_save_replace_and_delete_update_the_process_env(env_file: Path) -> None:
    assert host.save_cloud_key("anthropic", " sk-one ")
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-one"
    assert host.save_cloud_key("anthropic", "sk-two")
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-two"
    assert host.delete_cloud_key("anthropic")
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_saving_a_blank_key_clears_it(env_file: Path) -> None:
    os.environ["GROQ_API_KEY"] = "from-shell"
    assert host.save_cloud_key("groq", "  ")
    assert "GROQ_API_KEY" not in os.environ


def test_openai_alias_updates_the_process_env(env_file: Path) -> None:
    assert host.save_openai_key("sk-openai")
    assert os.environ["OPENAI_API_KEY"] == "sk-openai"


def test_startup_loads_keys_and_env_file_beats_the_shell(env_file: Path) -> None:
    env_file.write_text(
        "# comment\n"
        'export ANTHROPIC_API_KEY="from-file"\n'
        "MISTRAL_API_KEY='quoted'\n"
        "GOOGLE_API_KEY=\n"
        "UNRELATED=nope\n",
        encoding="utf-8",
    )
    os.environ["ANTHROPIC_API_KEY"] = "from-shell"
    os.environ["GOOGLE_API_KEY"] = "from-shell"
    os.environ["GROQ_API_KEY"] = "from-shell"
    os.environ.pop("UNRELATED", None)

    host.load_env_keys()

    assert os.environ["ANTHROPIC_API_KEY"] == "from-file"
    assert os.environ["MISTRAL_API_KEY"] == "quoted"
    # A blank or absent line leaves the shell's value alone.
    assert os.environ["GOOGLE_API_KEY"] == "from-shell"
    assert os.environ["GROQ_API_KEY"] == "from-shell"
    assert "UNRELATED" not in os.environ


def test_startup_without_env_file_is_a_noop(env_file: Path) -> None:
    host.load_env_keys()
    assert "OPENAI_API_KEY" not in os.environ


def test_save_and_delete_handle_exported_and_duplicate_lines(env_file: Path) -> None:
    env_file.write_text(
        'export OPENAI_API_KEY="a"\n# keep\nOPENAI_API_KEY=b\n', encoding="utf-8"
    )
    host.save_cloud_key("openai", "c")
    assert env_file.read_text(encoding="utf-8") == 'OPENAI_API_KEY="c"\n# keep\n'
    env_file.write_text("export OPENAI_API_KEY=a\n# keep\n", encoding="utf-8")
    host.delete_cloud_key("openai")
    assert env_file.read_text(encoding="utf-8") == "# keep\n"


@pytest.mark.anyio
async def test_server_startup_loads_the_env_file(env_file: Path, monkeypatch) -> None:
    from twomarkdown.server import jobs, syncs

    monkeypatch.setattr(syncs, "start_all", lambda: None)
    monkeypatch.setattr(syncs, "stop_all", lambda: None)
    monkeypatch.setattr(jobs, "shutdown", lambda: None)
    env_file.write_text("OPENROUTER_API_KEY=from-file\n", encoding="utf-8")
    async with app.router.lifespan_context(app):
        assert os.environ["OPENROUTER_API_KEY"] == "from-file"


@pytest.mark.parametrize(
    ("get_agent", "model_setting"),
    [
        (image_ocr.get_image_ocr_agent, "vision_model"),
        (image_ocr.get_figure_agent, "figure_model"),
        (page_review._agent, "review_model"),
        (page_review._math_agent, "review_model"),
    ],
)
def test_a_reused_thread_picks_up_the_new_key(
    env_file: Path, monkeypatch: pytest.MonkeyPatch, get_agent, model_setting: str
) -> None:
    """Retries run on the server's reused worker threads, which cache agents."""
    monkeypatch.setattr(llm_config, "vision_model", "openai:gpt-5.2")
    monkeypatch.setattr(llm_config, "figure_model", "openai:gpt-5.2")
    monkeypatch.setattr(llm_config, "review_model", "openai:gpt-5.2")

    def key_in_use() -> str:
        return get_agent().model.client.api_key

    with ThreadPoolExecutor(max_workers=1) as same_thread:
        host.save_cloud_key("openai", "sk-old")
        assert same_thread.submit(key_in_use).result() == "sk-old"
        host.save_cloud_key("openai", "sk-new")
        assert same_thread.submit(key_in_use).result() == "sk-new"


def test_key_values_are_never_logged(
    env_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    host.save_cloud_key("anthropic", "sk-secret-value")
    host.load_env_keys()
    host.delete_cloud_key("anthropic")
    assert "sk-secret-value" not in caplog.text


@pytest.mark.parametrize(
    ("module", "get_agent", "model_setting"),
    [
        (image_ocr, image_ocr.get_image_ocr_agent, "vision_model"),
        (image_ocr, image_ocr.get_figure_agent, "figure_model"),
        (page_review, page_review._agent, "review_model"),
        (page_review, page_review._math_agent, "review_model"),
    ],
)
def test_a_save_while_an_agent_is_being_built_is_not_lost(
    env_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    get_agent,
    model_setting: str,
) -> None:
    monkeypatch.setattr(llm_config, "vision_model", "openai:gpt-5.2")
    monkeypatch.setattr(llm_config, "figure_model", "openai:gpt-5.2")
    monkeypatch.setattr(llm_config, "review_model", "openai:gpt-5.2")
    host.save_cloud_key("openai", "sk-old")
    real_agent = module.Agent

    def agent_with_a_save_midway(**kwargs):
        monkeypatch.setattr(module, "Agent", real_agent)
        host.save_cloud_key("openai", "sk-new")
        return real_agent(**kwargs)

    # page_review imports infer_model lazily but `Agent` at module level.
    monkeypatch.setattr(module, "Agent", agent_with_a_save_midway)
    get_agent()

    assert get_agent().model.client.api_key == "sk-new"


@pytest.mark.parametrize(
    "line",
    [
        "ANTHROPIC_API_KEY = old",
        "export\tANTHROPIC_API_KEY=old",
        "'ANTHROPIC_API_KEY'=old",
    ],
)
def test_delete_removes_every_spelling_the_loader_accepts(
    env_file: Path, line: str
) -> None:
    env_file.write_text(line + "\n", encoding="utf-8")
    assert host.delete_cloud_key("anthropic")
    host.load_env_keys()
    assert "ANTHROPIC_API_KEY" not in os.environ


@pytest.mark.parametrize("key", ['ab"cd', "ab'cd", "ab\\ncd", "ab\ncd", "ab\0cd"])
def test_a_key_that_would_not_survive_a_restart_is_refused(
    env_file: Path, key: str
) -> None:
    assert host.save_cloud_key("anthropic", "good")
    assert not host.save_cloud_key("anthropic", key)
    assert os.environ["ANTHROPIC_API_KEY"] == "good"
    assert env_file.read_text(encoding="utf-8") == 'ANTHROPIC_API_KEY="good"\n'
