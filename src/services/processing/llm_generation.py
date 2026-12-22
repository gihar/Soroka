"""
LLM generation service.

Extracted from ProcessingService to isolate LLM interaction logic.
"""

import time
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from src.config import settings
from src.exceptions.configuration import AdminConfigurationError
from src.performance.metrics import PerformanceTimer, metrics_collector
from src.services.admin_alerts import notify_brief_mismatch
from src.services.protocol_validator import protocol_validator
from src.utils.date_format import format_russian_date, format_russian_day_month
from src.utils.template_sort import template_name_of


def with_protocol_date_fallback(
    protocol_data: Dict[str, Any],
    *,
    meeting_date: Optional[str],
    processing_moment: datetime,
) -> Dict[str, Any]:
    """Гарантировать непустое поле ``date`` — базовый реквизит пересылки «наверх».

    LLM почти никогда не извлекает дату из аудио, а шапка честно прячет пустое
    поле (`{% if date %}`), так что протокол уходит без даты. Фолбэк
    детерминированный (не промптовый): уже заполненный LLM ``date`` не трогаем;
    иначе берём явную ``meeting_date`` из запроса, а при её отсутствии — дату
    обработки в русском формате. Возвращает новый словарь (без мутации входного).
    """
    existing = protocol_data.get("date")
    if isinstance(existing, str) and existing.strip():
        return protocol_data
    fallback = (meeting_date or "").strip() or format_russian_date(processing_moment)
    return {**protocol_data, "date": fallback}


def protocol_date_source(
    protocol_data: Dict[str, Any],
    *,
    meeting_date: Optional[str],
) -> str:
    """Откуда взялась дата протокола: ``llm`` / ``request`` / ``processing``.

    Читатель пересылает протокол «наверх» и не может отличить дату встречи от
    дня обработки — а по признанию самого фолбэка (см.
    ``with_protocol_date_fallback``) день обработки это штатный путь. Различить
    «знаем» и «подставили» нужно ДО фолбэка, поэтому источник считается
    отдельной чистой функцией, а не выводится из уже заполненного поля.

    Порядок веток обязан совпадать с ``with_protocol_date_fallback``, иначе
    метка соврёт о том, что в итоге попало в шапку.
    """
    existing = protocol_data.get("date")
    if isinstance(existing, str) and existing.strip():
        return "llm"
    if (meeting_date or "").strip():
        return "request"
    return "processing"


def with_protocol_title_fallback(
    protocol_data: Dict[str, Any],
    *,
    meeting_date: Optional[str],
    processing_moment: datetime,
) -> Dict[str, Any]:
    """Осмысленный фолбэк-титула вместо безликого «Резюме встречи».

    Когда LLM не смог назвать встречу, Jinja-фолбэк шаблона даёт родовой титул
    («Резюме встречи»), непересылаемый «наверх». Детерминированный фолбэк из
    того же источника даты, что и ``with_protocol_date_fallback``: явный титул
    LLM не трогаем; иначе «Встреча <дата>» — по ``meeting_date`` из запроса
    (как есть), а при её отсутствии — по дате обработки («Встреча 22 июля»).
    Возвращает новый словарь (без мутации входного).
    """
    existing = protocol_data.get("meeting_title")
    if isinstance(existing, str) and existing.strip():
        return protocol_data
    day = (meeting_date or "").strip() or format_russian_day_month(processing_moment)
    return {**protocol_data, "meeting_title": f"Встреча {day}"}


def effective_stage1_outcome(
    llm_result: Optional[Dict[str, Any]],
    *,
    speaker_mapping_fallback: Optional[Dict[str, str]] = None,
    meeting_type_fallback: Optional[str] = None,
) -> tuple[Optional[Dict[str, str]], Optional[str]]:
    """Итоги ЭТАПА 1, фактически использованные генератором (сопоставление, тип).

    Генератор кладёт их в ``_speaker_mapping``/``_meeting_type``; при пропуске
    анализа берётся фолбэк (значения из запроса или сохранённые в истории). Единый
    источник правды для основного пути и перегенерации — обе ветки капчерят одно и
    то же, чтобы запись истории всегда несла реально использованные значения.
    """
    result = llm_result or {}
    speaker_mapping = result.get('_speaker_mapping') or speaker_mapping_fallback
    meeting_type = result.get('_meeting_type') or meeting_type_fallback
    return speaker_mapping, meeting_type


def record_metric(processing_metrics: Any, field: str, value: Any) -> None:
    """Записать замер, если метрики вообще ведутся.

    Перегенерация метрик не ведёт и передаёт ``None`` (ADR-0003: она выровнена
    по основному пути, но замеры принадлежат первичной обработке). Раньше запись
    шла напрямую, и каждое нажатие «Другой шаблон» падало на
    ``None.llm_duration``. Единая точка записи: новый замер не воспроизведёт это
    падение, забыв про guard.
    """
    if processing_metrics is None:
        return
    setattr(processing_metrics, field, value)


async def resolve_active_preset(app_settings_repo, preset_repo) -> Dict[str, Any]:
    """Return the currently active model preset.

    Raises `AdminConfigurationError` when no key is set or the referenced preset
    is missing/disabled.
    """
    active_key = await app_settings_repo.get_active_model_key()
    if not active_key:
        raise AdminConfigurationError(
            "Активная модель не настроена администратором"
        )
    preset = await preset_repo.get_by_key(active_key)
    if not preset or not preset.get("is_enabled"):
        raise AdminConfigurationError(
            f"Активная модель '{active_key}' недоступна"
        )
    return preset


class LLMGenerationService:
    """Handles LLM-based protocol generation, caching and post-processing."""

    def __init__(self, user_service, template_service, preset: Optional[Dict[str, Any]] = None):
        self._user_service = user_service
        self._template_service = template_service
        # Пресет, закреплённый за экземпляром: перегенерация обкатывает модель,
        # не трогая активный пресет. Пусто — работает активный, как раньше.
        # Генерация и подпись модели берут его из одного места, поэтому
        # «сделано одной моделью, подписано другой» невозможно по построению.
        self._preset = preset

    async def resolve_choice(self, choice, request, transcription_result):
        from src.database import app_settings_repo, model_preset_repo
        from src.llm import MeetingInputs, protocol_generator
        from src.llm.protocol_generator import analysis_call

        if choice.analysis is None:
            # После паузы отправляем только доступные на момент запроса описания.
            choice.candidates = await self._template_service.get_user_templates(request.user_id)
            preset = self._preset or await resolve_active_preset(app_settings_repo, model_preset_repo)
            call = analysis_call(transcription_result.best_transcript, MeetingInputs.from_request(request), preset)
            choice.analysis = await protocol_generator.structured_call(**choice.enrich(call))
            if request.speaker_mapping is None:
                request.speaker_mapping = choice.analysis.get("speaker_mappings") or {}
        available = await self._template_service.get_user_templates(request.user_id)
        return choice.resolve(request, available), choice.analysis.get("meeting_type") or "general"

    async def optimized_llm_generation(
        self,
        transcription_result: Any,
        template: Dict,
        request: Any,
        processing_metrics,
        meeting_type: str = None,
        analysis_complete: bool = False,
    ) -> Any:
        """Оптимизированная генерация LLM с кэшированием, двухэтапным подходом и валидацией"""
        # Пресет экземпляра (обкатка при перегенерации) либо активный —
        # глобальная админ-настройка; резолвим до построения cache key
        from src.database import app_settings_repo, model_preset_repo

        preset_repo = model_preset_repo
        active_preset = self._preset or await resolve_active_preset(
            app_settings_repo, preset_repo
        )
        llm_model_name = active_preset["name"]

        # Выполняем генерацию LLM
        with PerformanceTimer("llm_generation", metrics_collector):
            start_time = time.time()

            # Подготавливаем данные для LLM
            template_variables = self.get_template_variables_from_template(template)
            template_name = template_name_of(template) if getattr(template, "is_default", True) else None

            # Консолидированная двухэтапная генерация — единственный путь;
            # надёжность (rate-limit → circuit-breaker → retry) внутри модуля
            from src.llm import MeetingInputs, protocol_generator

            # Единый фолбэк: форматированная транскрипция из диаризации либо сырая
            transcription_text = transcription_result.best_transcript
            if transcription_result.diarization:
                logger.info("Используется форматированная транскрипция с метками спикеров")
            else:
                logger.info("Используется обычная транскрипция (диаризация недоступна)")

            llm_result_data = await protocol_generator.generate(
                preset=active_preset,
                transcription=transcription_text,
                template_variables=template_variables,
                template_name=template_name,
                meeting=replace(MeetingInputs.from_request(request, meeting_type=meeting_type),
                                analysis_complete=analysis_complete),
            )

            record_metric(processing_metrics, 'llm_duration', time.time() - start_time)
            record_metric(
                processing_metrics, 'prompt_version', llm_result_data.get('_prompt_version', ''),
            )

            # Валидация протокола
            if settings.enable_protocol_validation:
                logger.info("Запуск валидации протокола")

                # Итоговое сопоставление, использованное генератором (включая
                # выведенное на этапе анализа при пропуске подтверждения);
                # при его отсутствии — сопоставление из запроса.
                effective_speaker_mapping = (
                    llm_result_data.get('_speaker_mapping') or request.speaker_mapping
                )

                validation_result = protocol_validator.calculate_quality_score(
                    protocol=llm_result_data,
                    transcription=transcription_result.transcription,
                    template_variables=template_variables,
                    diarization_data=transcription_result.diarization,
                    speaker_mapping=effective_speaker_mapping,
                    template_name=template_name,
                )

                await self._report_brief_conformance(
                    llm_result_data,
                    template_name=template_name,
                    model_name=llm_model_name,
                    processing_metrics=processing_metrics,
                )

                logger.info(
                    f"Валидация завершена: общая оценка {validation_result.overall_score}, "
                    f"полнота {validation_result.completeness_score}, "
                    f"структура {validation_result.structure_score}"
                )

                record_metric(
                    processing_metrics,
                    'protocol_quality_score',
                    validation_result.overall_score,
                )

                if validation_result.overall_score < 0.7:
                    logger.warning(
                        f"Низкое качество протокола ({validation_result.overall_score}). "
                        f"Предупреждения: {validation_result.warnings}"
                    )

                llm_result_data['_validation'] = validation_result.to_dict()

            # Логирование сводки по кешированию токенов
            if (
                settings.log_cache_metrics
                and hasattr(processing_metrics, 'total_cached_tokens')
                and hasattr(processing_metrics, 'get_cache_summary')
                and processing_metrics.total_cached_tokens > 0
            ):
                cache_summary = processing_metrics.get_cache_summary()
                logger.info("=" * 60)
                logger.info("Итоговая сводка по кешированию токенов:")
                logger.info(f"   Prompt токенов: {cache_summary['total_prompt_tokens']:,}")
                logger.info(
                    f"   Кешировано: {cache_summary['total_cached_tokens']:,} "
                    f"({cache_summary['cache_hit_rate_percent']}%)"
                )
                if cache_summary['cost_saved'] > 0:
                    logger.info(
                        f"   Экономия: ${cache_summary['cost_saved']:.4f} "
                        f"({cache_summary['savings_percent']:.1f}%)"
                    )
                    logger.info(
                        f"   Стоимость: ${cache_summary['cost_with_cache']:.4f} "
                        f"(без кеша: ${cache_summary['cost_without_cache']:.4f})"
                    )
                logger.info("=" * 60)

        return llm_result_data

    async def _report_brief_conformance(
        self,
        protocol: Dict[str, Any],
        *,
        template_name: Optional[str],
        model_name: Optional[str],
        processing_metrics,
    ) -> None:
        """Сверить ответ модели с ключами брифа и сообщить о расхождении заметно.

        Строгая схема — обещание, а не гарантия: модель может ответить успехом и
        валидным JSON, выбросив схему молча (ADR-0007). Такой ответ отличим от
        честного только набором ключей, поэтому расхождение уходит в метрики
        обработки и администраторам, а не только в лог: иначе потеря раздела
        остаётся молчаливой.

        Ремонтного повторного вызова здесь нет и не предполагается (ADR-0007):
        при рабочих схемах ему негде сработать, а неисполняемая ветка не
        проверяется в бою. Кастомный шаблон брифа не имеет — сверять не с чем.
        """
        conformance = protocol_validator.check_brief_conformance(protocol, template_name)
        if conformance is None:
            return

        record_metric(processing_metrics, 'protocol_brief_mismatch', not conformance.matches)
        if conformance.matches:
            return

        logger.error(
            f"Ответ модели разошёлся с брифом «{conformance.template_name}»: "
            f"не пришли {list(conformance.missing_keys)}, "
            f"лишние {list(conformance.unexpected_keys)}"
        )
        # Best-effort: сбой уведомления не должен обрушить готовый протокол.
        try:
            await notify_brief_mismatch(conformance, model_name=model_name)
        except Exception as alert_error:
            logger.error(f"Не удалось уведомить админов о расхождении с брифом: {alert_error}")

    def get_template_variables_from_template(self, template) -> Dict[str, str]:
        """Извлечь переменные из конкретного шаблона"""
        try:
            if hasattr(template, 'content'):
                template_content = template.content
            elif isinstance(template, dict):
                template_content = template.get('content', '')
            else:
                template_content = str(template)

            variables_list = self._template_service.extract_template_variables(template_content)

            template_variables = {}

            # Шапка — те же ключи, что у брифов и правил полей (date/time):
            # meeting_date/meeting_time — метки контекста встречи, а не поля
            core_variables = {
                'meeting_title': '',
                'date': '',
                'time': '',
                'participants': '',
            }
            template_variables.update(core_variables)

            for var in variables_list:
                template_variables[var] = ""

            logger.info(f"Подготовлены переменные шаблона: {list(template_variables.keys())}")
            return template_variables

        except Exception as e:
            logger.error(f"Ошибка при извлечении переменных из шаблона: {e}")
            return {
                'meeting_title': '',
                'participants': '',
                'agenda': '',
                'discussion': '',
                'key_points': '',
                'decisions': '',
                'action_items': '',
                'tasks': '',
                'next_steps': '',
                'deadlines': '',
                'issues': '',
                'questions': '',
                'risks_and_blockers': '',
                'technical_issues': '',
                'architecture_decisions': '',
                'technical_tasks': '',
                'speaker_contributions': '',
                'dialogue_analysis': '',
                'speakers_summary': '',
                'next_meeting': '',
                'additional_notes': '',
                'date': '',
                'time': '',
                'managers': '',
                'platform': '',
                'learning_objectives': '',
                'key_concepts': '',
                'examples_and_cases': '',
                'practical_exercises': '',
                'homework': '',
                'materials': '',
                'next_sprint_plans': '',
            }

    async def get_model_display_name(self, preset: Optional[Dict[str, Any]] = None) -> str:
        """Return a human-readable name for the active model preset."""
        if preset:
            return preset.get("name") or preset.get("model") or "GPT"
        return settings.openai_model or "GPT-4o"

    async def resolve_model_display_name(self) -> str:
        """Resolve the currently active model preset's display name.

        Single source of truth for the "name shown next to the result" logic
        that used to be inlined (and duplicated) in ProcessingService. Falls
        back to ``"?"`` when no active preset is configured/available.

        Пресет экземпляра отвечает первым: подпись обязана назвать ту модель,
        которая протокол и сделала, а не активную.
        """
        if self._preset:
            return self._preset.get("name") or self._preset.get("model") or "?"

        from src.database import app_settings_repo, model_preset_repo

        try:
            active_preset = await resolve_active_preset(
                app_settings_repo,
                model_preset_repo,
            )
            return active_preset.get("name") or active_preset.get("model") or "?"
        except Exception:
            return "?"

