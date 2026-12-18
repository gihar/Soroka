"""Проверки переходов между экранами без подключения к Telegram."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.handlers import admin_handlers as admin
from src.handlers import admin_model_handlers as models
from src.handlers import message_handlers as messages


def click(data):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(message_id=7), answer=AsyncMock(),
    )


async def test_admin_reset_requires_confirmation(monkeypatch):
    from src.llm import protocol_generator
    from src.reliability.health_check import HealthStatus

    edit = AsyncMock()
    monkeypatch.setattr(admin, "is_admin", lambda uid: uid == 42)
    monkeypatch.setattr(admin, "safe_edit_text", edit)
    monkeypatch.setattr(protocol_generator, "reset", AsyncMock())
    health = SimpleNamespace(consecutive_failures=2, status=HealthStatus.UNHEALTHY)
    monkeypatch.setattr(admin.health_checker, "component_health", {"test": health})
    service = AsyncMock()
    router = admin.setup_admin_handlers(service)
    await router.callback_query.trigger(click("admin_reset"))
    buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard
    await router.callback_query.trigger(click(buttons[1][0].callback_data))
    protocol_generator.reset.assert_not_awaited()
    service.processing_circuit_breaker.reset.assert_not_awaited()
    assert health.consecutive_failures == 2
    await router.callback_query.trigger(click("admin_reset"))
    await router.callback_query.trigger(click(buttons[0][0].callback_data))
    protocol_generator.reset.assert_awaited_once()
    service.processing_circuit_breaker.reset.assert_awaited_once()
    assert health.consecutive_failures == 0
    assert health.status == HealthStatus.UNKNOWN


async def test_model_delete_requires_confirmation_and_admin(monkeypatch):
    from src.database import model_preset_repo

    edit = AsyncMock()
    monkeypatch.setattr(models, "is_admin", lambda uid: uid == 42)
    monkeypatch.setattr(models, "safe_edit_text", edit)
    monkeypatch.setattr(model_preset_repo, "get_by_key", AsyncMock(return_value={"name": "A&B"}))
    monkeypatch.setattr(model_preset_repo, "delete", AsyncMock(return_value=True))
    monkeypatch.setattr(model_preset_repo, "get_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(models, "_models_list_screen", AsyncMock(return_value=("Список", None)))
    router = models.setup_admin_model_handlers()
    await router.callback_query.trigger(click("admin_model_delete_demo"))
    assert "A&amp;B" in edit.await_args.args[1]
    buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard
    await router.callback_query.trigger(click(buttons[1][0].callback_data))
    forbidden = click(buttons[0][0].callback_data)
    forbidden.from_user.id = 99
    await router.callback_query.trigger(forbidden)
    model_preset_repo.delete.assert_not_awaited()
    await router.callback_query.trigger(click(buttons[0][0].callback_data))
    model_preset_repo.delete.assert_awaited_once_with("demo")


@pytest.mark.parametrize("default_id", [None, 0, 7])
async def test_template_menu_matches_defaults(monkeypatch, default_id):
    service = AsyncMock()
    service.get_template_by_id.return_value = SimpleNamespace(name="A&B")
    user = SimpleNamespace(default_template_id=default_id, saved_participants='[{"name":"Иван"}]')
    monkeypatch.setattr(messages.UserService, "get_user_by_telegram_id", AsyncMock(return_value=user))
    monkeypatch.setattr(messages.UserService, "get_user_default_template_id", AsyncMock(return_value=default_id))
    text, _ = await messages._record_menu(42, service)
    assert "списке — 1" in text
    assert ("A&amp;B" if default_id else "подберу шаблон") in text
    answer = AsyncMock()
    monkeypatch.setattr(messages, "safe_answer", answer)
    message = SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42), bot=None)
    await messages._show_template_selection_step2(message, service, participants_count=1)
    assert "сохран" not in answer.await_args.args[1]
    rows = answer.await_args.kwargs["reply_markup"].inline_keyboard
    actions = [row[0].callback_data for row in rows]
    assert actions.count("quick_smart_select") == 1
    assert actions.count("use_saved_default") == int(bool(default_id))


@pytest.mark.parametrize("action", ["save_meeting_info", "save_and_confirm_participants"])
async def test_failed_participant_save_keeps_form_open(monkeypatch, action):
    from src.database import user_repo
    from src.handlers.participants_handlers import setup_participants_handlers

    save = AsyncMock(return_value=False)
    monkeypatch.setattr(user_repo, "update_saved_participants", save)
    monkeypatch.setattr(messages, "_show_template_selection_step2", AsyncMock())
    state = AsyncMock()
    state.get_data.return_value = {"meeting_info": {"topic": "Тема"}, "participants_list": [{"name": "Иван"}]}
    event = click(action)
    await setup_participants_handlers().callback_query.trigger(event, state=state)
    save.assert_awaited_once()
    assert "Не удалось сохранить список" in event.answer.await_args.args[0]
    messages._show_template_selection_step2.assert_not_awaited()


@pytest.mark.parametrize("history_id", [None, 42])
async def test_incomplete_delivery_offers_available_recovery(monkeypatch, history_id):
    from src.services import result_sender as sender

    monkeypatch.setattr(messages.UserService, "get_user_by_telegram_id", AsyncMock(return_value=None))
    monkeypatch.setattr(sender, "_send_summary_message", AsyncMock())
    monkeypatch.setattr(sender, "send_protocol_body", AsyncMock(return_value=False))
    send = AsyncMock()
    monkeypatch.setattr(sender, "safe_send_message", send)
    request = SimpleNamespace(file_name="recording.mp3")
    result = SimpleNamespace(history_id=history_id, protocol_text="Текст", transcription_result=None,
                             llm_provider_used="openai")
    assert not await sender.send_result_to_user(None, 1, 1, request, result)
    reply = send.await_args.kwargs
    if history_id:
        buttons = reply["reply_markup"].inline_keyboard[0]
        assert [b.callback_data for b in buttons] == ["proto_pdf_42", "proto_docx_42"]
    else:
        assert reply["reply_markup"] is None
        assert "/settings" in reply["text"] and "пришлите запись" in reply["text"]
