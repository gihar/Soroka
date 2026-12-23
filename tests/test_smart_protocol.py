"""Умный выбор через публичный прогон записи, вплоть до отправки протокола."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_record_lifetime import World, _telegram_request, _with_speakers

from src.config import settings
from src.database import app_settings_repo, model_preset_repo
from src.services.processing.llm_generation import LLMGenerationService
from src.services.processing.protocol_formatter import ProtocolFormatter
from src.services.template_library import TemplateLibrary
from src.services.template_service import TemplateService


@pytest.fixture
def run(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "llm_template_selection", True)
    monkeypatch.setattr(settings, "enable_protocol_validation", False)
    monkeypatch.setattr(app_settings_repo, "get_active_model_key", AsyncMock(return_value="fixture"))
    preset = dict(name="fixture", is_enabled=True, api_key="fixture", mapping_model="mapping",
                  analysis_model="analysis", model="protocol")
    monkeypatch.setattr(model_preset_repo, "get_by_key", AsyncMock(return_value=preset))
    w.calls = []
    w.recommendation = dict(template_id=5, confidence=0.8, reason="Синхронизация команды")

    def respond(**kwargs):
        w.calls.append(kwargs)
        if kwargs["model"] == "protocol":
            data = dict(protocol_data=dict(meeting_title="Планёрка", today_plans="Тестирование",
                                           decisions="Решение команды — в пятницу провести приёмочное тестирование и опубликовать подробный отчёт о выявленных проблемах.", tasks_od="Поручение"))
        else:
            data = dict(meeting_type="status", speaker_mappings={"SPEAKER_1": "Иван Иванов"},
                        confidence_scores={"SPEAKER_1": 0.95}, template_recommendation=w.recommendation)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)))])

    monkeypatch.setattr("openai.OpenAI", lambda **kw: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=respond))))
    from src.llm import protocol_generator
    monkeypatch.setattr(protocol_generator, "_client_cache", {})
    monkeypatch.setattr(protocol_generator, "_rate_limiter", SimpleNamespace(acquire=AsyncMock()))
    w.templates = [SimpleNamespace(**dict(row, id=i))
                   for i, row in enumerate(TemplateLibrary().get_all_templates(), 1)]
    templates = TemplateService()
    templates.get_user_templates = AsyncMock(return_value=w.templates)
    templates.get_template_by_id = AsyncMock(side_effect=lambda i: w.templates[i-1])
    w.history = AsyncMock(return_value=1)
    w._deps = lambda: SimpleNamespace(llm_gen=LLMGenerationService(None, templates),
                                      formatter=ProtocolFormatter(),
                                      history=SimpleNamespace(save_processing_history=w.history))
    service = w.service()
    service.template_service = templates
    w.service = lambda: service
    w.request = _telegram_request()
    w.request.template_id = None
    yield w
    for timer in w.timers:
        timer.close()


async def test_deferred_selection_after_card(run):
    run.transcription = _with_speakers()
    await run.run(run.request)
    assert not run.calls
    await run.close_pause()
    assert [c["model"] for c in run.calls] == ["analysis", "protocol"]
    assert run.history.await_args.args[0].template_id == 5
    assert "Сегодня" in run.chat.delivered[0].protocol_text


async def test_mapping_selects_once_before_confirmation(run):
    run.transcription = _with_speakers()
    run.request.participants_list = [{"name": "Иван Иванов", "role": "Ведущий"}]
    await run.run(run.request)
    assert [c["model"] for c in run.calls] == ["mapping"]
    assert "Дейли" in run.calls[0]["messages"][1]["content"]
    run.store.peek(42).speaker_mapping = {"SPEAKER_1": "Ирина"}
    await run.close_pause()
    assert [c["model"] for c in run.calls] == ["mapping", "protocol"]
    assert run.chat.delivered[0].speaker_mapping == {"SPEAKER_1": "Ирина"}
    assert run.chat.delivered[0].template_used["id"] == 5


@pytest.mark.parametrize("key, score, expected", [
    (4, 1, 4), (4, 0.79, 1), (4, 1.1, 1), (4, -1, 1), (4, "1", 1),
    (4, True, 1), (900, 0.9, 1), (None, None, 1),
])
async def test_quick_selection(run, key, score, expected):
    run.recommendation = dict(template_id=key, confidence=score, reason="Итог", od_confirmed=True) if key else None
    await run.run(run.request)
    assert [c["model"] for c in run.calls] == ["analysis", "protocol"]
    assert run.chat.delivered[0].template_used["id"] == expected
    assert run.history.await_args.args[0].template_id == expected


@pytest.mark.parametrize("confirmation", [None, False, 1, "true", True])
async def test_od_requires_explicit_confirmation_after_pause(run, confirmation):
    run.transcription = _with_speakers()
    run.request.participants_list = [{"name": "Иван Иванов"}]
    run.recommendation.update(template_id=4, confidence=1)
    if confirmation is not None:
        run.recommendation["od_confirmed"] = confirmation
    await run.run(run.request)
    schema = run.calls[0]["response_format"]["json_schema"]["schema"]
    recommendation = schema["properties"]["template_recommendation"]
    assert "od_confirmed" in recommendation["required"]
    assert recommendation["properties"]["od_confirmed"] == {"type": "boolean"}
    await run.close_pause()
    expected = 4 if confirmation is True else 1
    assert run.chat.delivered[0].template_used["id"] == expected
    assert run.history.await_args.args[0].template_id == expected
    assert [c["model"] for c in run.calls] == ["mapping", "protocol"]


@pytest.mark.parametrize("subject, result, score, expected", [
    (True, "issue", 0.8, 3), (True, "decision", 1, 3), (True, "task", 0.95, 3),
    (True, "task", 0.79, 1), (False, "issue", 1, 1), (1, "task", 1, 1),
    (True, "none", 1, 1), (True, "unknown", 1, 1), (True, [], 1, 1),
    (None, "task", 1, 1), (True, None, 1, 1),
])
async def test_technical_requires_subject_and_result(run, subject, result, score, expected):
    run.recommendation.update(template_id=3, confidence=score, reason="Разбор причины сбоя")
    if subject is not None:
        run.recommendation["technical_subject"] = subject
    if result is not None:
        run.recommendation["technical_result"] = result
    await run.run(run.request)
    schema = run.calls[0]["response_format"]["json_schema"]["schema"]
    rec = schema["properties"]["template_recommendation"]
    assert set(rec["required"]) == set(rec["properties"])
    assert rec["properties"]["technical_subject"] == {"type": "boolean"}
    assert set(rec["properties"]["technical_result"]["enum"]) == {"none", "task", "issue", "decision"}
    assert [c["model"] for c in run.calls] == ["analysis", "protocol"]
    assert run.chat.delivered[0].template_used["id"] == expected
    assert run.history.await_args.args[0].template_id == expected


@pytest.mark.parametrize("template_id", [3, 4])
async def test_explicit_template_bypasses_automatic_selection(run, template_id):
    run.request.template_id = template_id
    await run.run(run.request)
    assert run.history.await_args.args[0].template_id == template_id
    assert "template_recommendation" not in str(run.calls[0]["response_format"])


async def test_private_template_deleted_while_on_card(run):
    run.templates.insert(0, SimpleNamespace(id=99, name="Стандартный протокол встречи",
                                            description="Мой формат", is_default=False, content="{{ decisions }}"))
    run.transcription = _with_speakers()
    run.request.participants_list = [{"name": "Иван Иванов"}]
    run.recommendation["template_id"] = 99
    await run.run(run.request)
    assert "Мой формат" in run.calls[0]["messages"][1]["content"]
    run.templates.pop(0)
    await run.close_pause()
    assert run.chat.delivered[0].template_used["id"] == 1


async def test_cached_choice_preserves_history_and_is_private(run, monkeypatch):
    from src.services.processing import completion, record_preparation

    entries = {}

    async def put(key, result, **kwargs):
        entries[key] = result

    cache = SimpleNamespace(get=AsyncMock(side_effect=entries.get), set=put)
    for module in (completion, record_preparation):
        monkeypatch.setattr(module, "performance_cache", cache)
    first = run.request.model_copy()
    await run.run(first.model_copy())
    await run.run(first.model_copy())
    assert len(run.calls) == 2
    assert run.history.await_args.args[0].template_id == 5
    await run.run(first.model_copy(update={"user_id": 43}))
    assert len(run.calls) == 4
    await run.run(first.model_copy(update={"template_id": 1}))
    assert len(run.calls) == 6
    assert "template_recommendation" not in str(run.calls[-2]["response_format"])
    assert run.chat.delivered[-1].template_used["id"] == 1


@pytest.mark.parametrize("reason", ["skipped", "expired"])
async def test_manual_names_on_late_analysis(run, reason):
    from src.services.processing.mapping_pause import CloseReason

    run.transcription = _with_speakers()
    await run.run(run.request)
    session = run.store.take(42)
    session.speaker_mapping = {"SPEAKER_1": "Ирина"}
    await run.pause().close(session, CloseReason(reason), channel=run.chat)
    result, = run.chat.delivered
    assert (result.speaker_mapping or {}) == ({} if reason == "skipped" else {"SPEAKER_1": "Ирина"})
    assert run.history.await_count == 1


async def test_custom_template_only_for_owner(run):
    personal = SimpleNamespace(id=88, name="Мой обзор", description="Личный шаблон",
                               is_default=False, content="Сводка {{ decisions }}")
    run.service().template_service.get_user_templates = AsyncMock(
        side_effect=lambda user: run.templates + ([personal] if user == 42 else []))
    run.recommendation["template_id"] = 88
    await run.run(run.request.model_copy())
    assert "Сводка Решение" in run.chat.delivered[0].protocol_text
    await run.run(run.request.model_copy(update={"user_id": 43}))
    assert "Личный шаблон" not in str(run.calls[-2])
    assert run.chat.delivered[1].template_used["id"] == 1


async def test_missing_standard_is_a_selection_failure(run):
    from src.exceptions.processing import ProcessingError

    run.templates.pop(0)
    run.recommendation = None
    with pytest.raises(ProcessingError, match="Стандартный протокол"):
        await run.run(run.request)
    assert not run.chat.delivered


async def test_mapping_provider_refusal_is_not_a_bad_recommendation(run, monkeypatch):
    from src.exceptions.processing import LLMAccessNotPurchasedError
    from src.llm import protocol_generator

    failure = LLMAccessNotPurchasedError("403")
    monkeypatch.setattr(protocol_generator, "structured_call", AsyncMock(side_effect=failure))
    run.request.participants_list = [{"name": "Иван Иванов"}]
    run.transcription = _with_speakers()
    with pytest.raises(LLMAccessNotPurchasedError):
        await run.run(run.request)
    assert not run.chat.delivered


async def test_late_analysis_does_not_send_a_removed_description(run):
    run.templates.append(SimpleNamespace(id=90, name="Моя сводка", description="Удалённое описание",
                                         is_default=False, content="{{ decisions }}"))
    run.service().template_service.get_user_templates = AsyncMock(side_effect=lambda user: list(run.templates))
    run.transcription = _with_speakers()
    await run.run(run.request)
    run.templates.pop()
    await run.close_pause()
    assert "Удалённое описание" not in str(run.calls[0])
