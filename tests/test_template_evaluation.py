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
