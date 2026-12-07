"""提示词集中管理：规划器（文本模型）与识别器（视觉模型）。

约定：
- 模型只输出 JSON，字段名与用例 DSL / 候选库一一对应，解析层不做语义猜测；
- 坐标一律要求原图像素，模型若返回归一化坐标（0~1 或 0~1000）由解析层换算。
"""

from __future__ import annotations

import json
from typing import Any

DSL_SPEC = """\
可用 action（只能用这些，字段名必须一致）：
- launch_app            {package}                     启动 App
- stop_app              {package}                     结束 App
- tap                  {element} 或 {x,y}              点击
- long_tap             {element|x,y, duration}        长按（秒）
- input                {element|x,y, text}            点击聚焦后输入文本
- swipe                {direction: up|down|left|right} 或 {from:[x,y], to:[x,y]}
- wait_element         {element, timeout}             等待元素出现（秒）
- assert_exists        {element, message}             断言元素存在
- assert_not_exists    {element, message}             断言元素不存在
- keyevent             {key: back|home|enter|...}     按键
- sleep                {seconds}
- screenshot           {}
每个 step 可带 desc（中文说明，写给报告读者）。

经验规则：
1. 优先使用「已有元素」里的名字；没有合适元素时，用语义化英文名（如 publish_btn、
   login_input），运行时会用视觉模型定位并把截图裁剪进候选库。
2. 输入框用 input，不要先 tap；中文输入完成后如需让按钮恢复可点击态，
   补一个 {action: keyevent, key: back} 收起键盘。
3. 关键节点补 assert_exists 作为断言，不要每一步都断言。
4. 不要臆造屏幕外的步骤，步骤数控制在 4~12 步。
"""

PLAN_SYSTEM = (
    "你是 Android 真机 UI 自动化测试的规划器。"
    "用户用一句话描述测试意图，你把它翻译成可执行的步骤 JSON。"
    "只输出 JSON，不要任何解释、不要 Markdown。"
)

PLAN_SCHEMA = """\
输出 JSON 结构：
{
  "name": "用例名（中文，简短）",
  "app": "元素库目录名",
  "package": "被测 App 包名，未知则为 null",
  "steps": [ {"action": "...", ...}, ... ]
}
"""


def plan_user_prompt(
    instruction: str,
    *,
    app: str,
    package: str | None,
    catalog: list[dict[str, Any]],
    device: dict[str, Any],
    screen_size: tuple[int, int],
) -> str:
    catalog_lines = [
        f"- {c.get('name')}｜{c.get('description') or '无描述'}｜page={c.get('page') or '-'}"
        for c in catalog
    ] or ["- （图标库为空，全部使用语义化名字，运行时会自动识别并生成候选）"]
    return (
        f"测试意图：{instruction}\n\n"
        f"被测 App：{app}（package={package or '未知'}）\n"
        f"设备：{device.get('brand', '')} {device.get('model', '')} "
        f"Android {device.get('android_version', '')}，"
        f"屏幕 {screen_size[0]}x{screen_size[1]}（坐标为像素）\n\n"
        f"已有元素（可直接引用）：\n" + "\n".join(catalog_lines) + "\n\n"
        f"{DSL_SPEC}\n{PLAN_SCHEMA}"
    )


DETECT_SCHEMA = """\
输出 JSON：
{
  "elements": [
    {
      "name": "publish_btn",                  // 小写英文蛇形命名，可用作文件名
      "description": "右上角蓝色圆形加号，发布动态入口",  // 中文描述，写清位置与外观
      "page": "home",                          // 英文页面标识，如 home/publish/mine
      "box": [x1, y1, x2, y2],                 // 元素在原图中的像素坐标
      "confidence": 0.0-1.0
    }
  ]
}
"""


def detect_prompt(
    *,
    screen_size: tuple[int, int],
    page: str = "",
    hint: str = "",
    max_elements: int = 12,
) -> str:
    w, h = screen_size
    return (
        "你是移动端 UI 元素标注助手。请找出这张 Android 截图中「可以点击的按钮、图标、"
        "Tab、输入框入口」，忽略纯文本段落、大面积留白、系统状态栏。\n"
        f"图片尺寸：{w}x{h} 像素（box 必须用原图像素坐标，左上角为原点）。\n"
        f"页面标识：{page or 'unknown'}。\n"
        + (f"额外要求：{hint}\n" if hint else "")
        + f"最多返回 {max_elements} 个最有代表性的元素，不要返回重复元素。\n"
        "description 用中文，必须写清「位置 + 外观 + 作用」，例如"
        "「首页右上角蓝色圆形加号，进入发布动态页」。\n\n" + DETECT_SCHEMA
    )


LOCATE_SCHEMA = """\
输出 JSON：
{"found": true, "name": "publish_btn", "description": "右上角蓝色圆形加号",
 "box": [x1, y1, x2, y2], "confidence": 0.0-1.0}
找不到时输出 {"found": false, "reason": "原因"}
"""


def locate_prompt(target: str, *, screen_size: tuple[int, int]) -> str:
    w, h = screen_size
    return (
        "你是移动端 UI 元素定位助手。在截图中找到与下面描述最匹配的「可点击元素」，"
        "只返回一个最可能的。\n"
        f"目标：{target}\n"
        f"图片尺寸：{w}x{h} 像素（box 用原图像素坐标）。\n\n" + LOCATE_SCHEMA
    )


def dumps(obj: Any) -> str:  # pragma: no cover - 调试辅助
    return json.dumps(obj, ensure_ascii=False)
