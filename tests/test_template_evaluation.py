import json
import subprocess
import sys


def test_compare_saved_predictions(tmp_path):
    cases = [
        dict(id="a", expected="standard", legacy="od", meeting_type="status", recommended="od",
             confidence=0.79, calls=[2, 2, 2], lost_sections={"legacy": ["risks"]}),
        dict(id="b", expected="daily", legacy="daily", meeting_type="status", recommended="daily",
             confidence=0.8, calls=[2, 2, 2]),
    ]
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps(dict(preset="fixture", cases=cases)))
    command = [sys.executable, "-m", "tools.compare_templates", str(dataset)]
    result = subprocess.check_output(command)
    assert result == subprocess.check_output(command)
    report = json.loads(result)
    assert report["legacy"]["false_assignments"] == {"od": 1}
    assert report["legacy"]["lost_sections"] == {"a": ["risks"]}
    assert report["fixed"]["accuracy"] == 0.5
    assert report["llm"]["accuracy"] == 1
    assert report["llm"]["fallback_rate"] == 0.5
    assert report["llm"]["calls"] == 4


def test_invalid_explanation_cannot_promote_a_specialized_template(tmp_path):
    dataset = tmp_path / "cases.json"
    case = dict(id="x", expected="standard", legacy="standard", meeting_type="management",
                recommended="od", confidence=1, od_confirmed=True, reason_valid=False, calls=[2, 2, 2])
    dataset.write_text(json.dumps(dict(preset="fixture", cases=[case])))
    result = subprocess.check_output([sys.executable, "-m", "tools.compare_templates", str(dataset)])
    assert json.loads(result)["llm"]["fallback_rate"] == 1


def test_od_guard_matches_live_selection():
    from tools.compare_templates import compare

    case = dict(legacy="standard", meeting_type="management", recommended="od",
                confidence=1, calls=[0, 1, 1])
    cases = [dict(case, id="a", expected="standard"),
             dict(case, id="b", expected="standard", od_confirmed=False),
             dict(case, id="c", expected="od", od_confirmed=True)]
    report = compare(dict(preset="fixture", cases=cases), 0.8)
    assert report["llm"]["accuracy"] == 1
    assert report["llm"]["fallback_rate"] == 2 / 3
    assert report["fixed"]["false_od"] == 2


def test_technical_guard_matches_live_selection():
    from tools.compare_templates import compare

    case = dict(legacy="standard", meeting_type="technical", recommended="technical",
                confidence=1, calls=[0, 1, 1])
    cases = [dict(case, id="a", expected="standard"),
             dict(case, id="b", expected="standard", technical_subject=False, technical_result="task"),
             dict(case, id="c", expected="standard", technical_subject=True, technical_result="none"),
             dict(case, id="d", expected="technical", technical_subject=True, technical_result="issue")]
    report = compare(dict(preset="fixture", cases=cases), 0.8)
    assert report["llm"]["accuracy"] == 1
    assert report["llm"]["fallback_rate"] == 0.75
    assert report["fixed"]["accuracy"] == 0.25
