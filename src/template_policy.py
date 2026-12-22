"""Общее правило для прогона записи и офлайн-проверки без загрузки бота."""

MIN_CONFIDENCE = 0.80


def fallback_reason(score: object, *, available: bool, reason_valid: bool,
                    threshold: float = MIN_CONFIDENCE) -> str | None:
    if not isinstance(score, (float, int)) or isinstance(score, bool) or not 0 <= score <= 1:
        return "invalid_confidence"
    if score < threshold:
        return "low_confidence"
    if not available:
        return "unavailable"
    if not reason_valid:
        return "invalid_reason"
    return None
