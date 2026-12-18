from apptest.core.config import get_settings
from apptest.runner.engine import Runner

settings = get_settings()
runner = Runner(settings=settings)
try:
    result = runner.run_case(
        "demos/cases/deterministic_example.yaml",
        params={"keyword": "猫粮"},
    )
    print("执行汇总:", result.summary())
    print("产物路径:", result.artifacts)
finally:
    runner.close()