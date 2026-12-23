"""Общее правило для прогона записи и офлайн-проверки без загрузки бота."""

MIN_CONFIDENCE = 0.80
TECHNICAL_RESULTS = ("issue", "decision", "task")


def fallback_reason(score: object, *, available: bool, reason_valid: bool,
                    is_od: bool = False, od_confirmed: object = False,
                    is_technical: bool = False, technical_subject: object = False,
                    technical_result: object = None, threshold: float = MIN_CONFIDENCE) -> str | None:
    if not isinstance(score, (float, int)) or isinstance(score, bool) or not 0 <= score <= 1:
        return "invalid_confidence"
    if score < threshold:
        return "low_confidence"
    if not available:
        return "unavailable"
    if not reason_valid:
        return "invalid_reason"
    if is_od and od_confirmed is not True:
        return "unconfirmed_od"
    if is_technical and (technical_subject is not True or technical_result not in TECHNICAL_RESULTS):
        return "unconfirmed_technical"
    return None
