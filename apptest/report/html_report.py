"""HTML 报告渲染：把 RunResult 渲染成可回放、可追溯的单文件报告。

- 单文件自包含（内嵌 CSS/截图 base64），方便钉钉/邮件/归档。
- 报告顶部是结论，中间是步骤时间线（含 CV 命中分数），底部是环境快照。
- 阶段 6 的 Jira/禅道回调和 CI 摘要直接复用 to_dict() 的 JSON。
"""

from __future__ import annotations

import base64
import html
import json
from pathlib import Path
from typing import Any

from ..core.logging_setup import get_logger
from ..runner.engine import RunResult

log = get_logger("report")

_STATUS_BADGE = {
    "passed": ("<span class='badge ok'>通过</span>", "#16a34a"),
    "failed": ("<span class='badge fail'>失败</span>", "#dc2626"),
    "error": ("<span class='badge err'>异常</span>", "#9a3412"),
    "skipped": ("<span class='badge skip'>跳过</span>", "#64748b"),
    "pending": ("<span class='badge skip'>待执行</span>", "#64748b"),
}

_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  :root {{
    --bg:#f6f7f9; --card:#fff; --line:#e5e7eb; --text:#111827;
    --muted:#6b7280; --ok:#16a34a; --fail:#dc2626;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
         background:var(--bg); color:var(--text); }}
  .wrap {{ max-width:1080px; margin:0 auto; padding:24px 16px 60px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
          padding:20px 24px; margin-bottom:16px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  h2 {{ font-size:16px; margin:0 0 12px; }}
  .muted {{ color:var(--muted); font-size:13px; }}
  .badge {{ display:inline-block; padding:2px 10px; border-radius:999px;
           font-size:12px; font-weight:600; }}
  .ok   {{ background:#dcfce7; color:#166534; }}
  .fail {{ background:#fee2e2; color:#991b1b; }}
  .err  {{ background:#ffedd5; color:#9a3412; }}
  .skip {{ background:#e2e8f0; color:#334155; }}
  .kpis {{ display:flex; gap:16px; flex-wrap:wrap; margin-top:14px; }}
  .kpi  {{ flex:1 1 120px; background:#f8fafc; border:1px solid var(--line);
          border-radius:10px; padding:12px 14px; }}
  .kpi b {{ display:block; font-size:22px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th,td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line);
          vertical-align:top; }}
  th {{ color:var(--muted); font-weight:600; white-space:nowrap; }}
  tr:hover td {{ background:#f8fafc; }}
  .score {{ font-variant-numeric:tabular-nums; }}
  img.shot {{ max-width:280px; max-height:520px; border:1px solid var(--line);
             border-radius:8px; cursor:zoom-in; }}
  pre {{ background:#0f172a; color:#e2e8f0; padding:12px 14px; border-radius:8px;
        overflow:auto; font-size:12px; }}
  .err-text {{ color:var(--fail); font-size:12px; white-space:pre-wrap; }}
  details summary {{ cursor:pointer; color:var(--muted); font-size:12px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>{status_badge} {case_name}</h1>
    <div class="muted">run_id: {run_id} · 用例文件：{case_path} · 设备：{device}</div>
    <div class="kpis">
      <div class="kpi"><b>{duration}</b><span class="muted">总耗时(秒)</span></div>
      <div class="kpi"><b>{steps_total}</b><span class="muted">步骤数</span></div>
      <div class="kpi" style="color:var(--ok)"><b>{steps_passed}</b><span class="muted">通过</span></div>
      <div class="kpi" style="color:var(--fail)"><b>{steps_failed}</b><span class="muted">失败</span></div>
      <div class="kpi"><b>{steps_skipped}</b><span class="muted">跳过</span></div>
    </div>
    {error_block}
  </div>

  <div class="card">
    <h2>步骤时间线</h2>
    <table>
      <thead><tr>
        <th>#</th><th>动作</th><th>状态</th><th>耗时</th>
        <th>CV 定位</th><th>截图</th><th>备注 / 错误</th>
      </tr></thead>
      <tbody>
{step_rows}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>环境快照</h2>
    <details><summary>展开 JSON（设备 / 配置）</summary>
    <pre>{env_json}</pre></details>
    <div class="muted">报告生成于 {generated_at} · AppTest {stage}</div>
  </div>

  {artifacts_block}
</div>
</body>
</html>"""


def _b64_image(path: str | None) -> str:
    if not path:
        return "<span class='muted'>-</span>"
    p = Path(path)
    if not p.exists():
        return "<span class='muted'>图片缺失</span>"
    try:
        data = base64.b64encode(p.read_bytes()).decode()
        return (f"<a href='data:image/png;base64,{data}' target='_blank'>"
                f"<img class='shot' src='data:image/png;base64,{data}'></a>")
    except Exception as exc:
        log.warning("内嵌截图失败", ctx={"path": str(p), "error": str(exc)})
        return "<span class='muted'>图片读取失败</span>"


def _fmt_match(m: dict[str, Any] | None) -> str:
    if not m:
        return "<span class='muted'>坐标/无定位</span>"
    score = m.get("score")
    found = m.get("found", True)
    if score is not None:
        cls = "score" if found else "score err-text"
        return (f"<span class='{cls}'>score={score:.3f}</span>"
                f"<br><span class='muted'>point=({m.get('point', {}).get('x')},"
                f"{m.get('point', {}).get('y')}) scale={m.get('scale')}</span>")
    return "<span class='muted'>-</span>"


_ARTIFACT_LABELS = {
    "video": "录屏",
    "log": "运行日志",
    "log_jsonl": "结构化日志(JSONL)",
    "screenshots": "步骤截图目录",
    "plan": "AI 规划用例",
    "candidates": "候选元素目录（待审核）",
    "case": "归档用例",
    "instruction": "自然语言意图",
    "watcher": "弹窗守护记录",
    "failure_context": "失败现场",
}


def _artifacts_block(artifacts: dict[str, Any] | None, base_dir: Path) -> str:
    if not artifacts:
        return ""
    rows: list[str] = []
    media: list[str] = []
    for key, val in artifacts.items():
        if not val:
            continue
        label = _ARTIFACT_LABELS.get(key, key)
        # dict 型产物（如 watcher summary）直接渲染为可读表格，不当路径
        if isinstance(val, dict):
            rows.append(
                f"<tr><td>{html.escape(label)}</td>"
                f"<td><pre style='margin:0;max-height:240px'>"
                f"{html.escape(json.dumps(val, ensure_ascii=False, indent=2))}</pre></td></tr>"
            )
            continue
        p = Path(str(val))
        try:
            rel = p.resolve().relative_to(base_dir.resolve()).as_posix()
        except Exception:
            rel = None

        if rel and p.is_file():
            cell = f"<a href='{rel}'>{html.escape(label)}</a>"
            if key == "video":
                media.append(
                    f"<video controls preload='metadata' style='max-width:360px;"
                    f"border:1px solid var(--line);border-radius:8px' src='{rel}'></video>"
                )
        elif p.is_dir():
            cell = f"<span class='muted'>{html.escape(str(p))}</span>"
        else:
            cell = f"<span class='muted'>{html.escape(str(val))}</span>"
        rows.append(f"<tr><td>{html.escape(key)}</td><td>{cell}</td></tr>")

    if not rows:
        return ""
    media_html = (
        f"<h2 style='margin-top:16px'>录屏回放</h2>{''.join(media)}" if media else ""
    )
    return (
        "<div class='card'><h2>运行产物</h2>"
        "<table><thead><tr><th>类型</th><th>位置</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>{media_html}</div>"
    )


def _rel(path: str, base_dir: Path) -> str:
    p = Path(path)
    try:
        return p.resolve().relative_to(base_dir.resolve()).as_posix()
    except Exception:
        return str(p)


def _step_row(sr: dict[str, Any], base_dir: Path) -> str:
    idx = sr.get("index", "")
    action = html.escape(str(sr.get("action", "")))
    status, _ = _STATUS_BADGE.get(sr.get("status", "pending"), _STATUS_BADGE["pending"])
    elapsed = f"{sr.get('elapsed_ms', 0)}ms"
    match = _fmt_match(sr.get("match") or (sr.get("extra", {}) or {}).get("match"))
    shot = _b64_image(sr.get("screenshot"))

    notes = []
    desc = sr.get("desc")
    if desc:
        notes.append(html.escape(str(desc)))
    err = sr.get("error")
    if err:
        notes.append(f"<div class='err-text'>{html.escape(str(err))}</div>")
    extra = sr.get("extra") or {}
    tap = extra.get("tap")
    if tap:
        notes.append(f"<span class='muted'>tap=({tap.get('x')},{tap.get('y')})</span>")
    healed = extra.get("healed")
    if healed:
        point = healed.get("tap") or [0, 0]
        notes.append(
            "<span class='muted'>视觉自愈："
            f"{html.escape(str(healed.get('element', '')))} → "
            f"tap({point[0]},{point[1]})，候选已存入 "
            f"{html.escape(str(healed.get('candidates', '')))}</span>"
        )
    # 定位来源层（L1 控件 / L2 CV / 手动坐标 / L3 自愈）
    layer = extra.get("layer")
    if layer:
        notes.append(f"<span class='muted'>定位层：{html.escape(str(layer))}</span>")
    if extra.get("retried_after_popup"):
        notes.append("<span class='muted'>弹窗拦截后重试成功</span>")
    # 失败现场：当前 Activity / UI 树 / logcat
    fc = extra.get("failure_context") or {}
    if fc:
        ctx_bits: list[str] = []
        act = fc.get("activity")
        if isinstance(act, dict) and act:
            ctx_bits.append(
                "前台：" + html.escape(str(act.get("activity") or act.get("raw", "")))
            )
        elif act:
            ctx_bits.append("前台：" + html.escape(str(act)))
        for key, label in (("ui_xml", "UI 树 XML"), ("logcat", "logcat")):
            val = fc.get(key)
            if val:
                ctx_bits.append(f"<a href='{html.escape(_rel(str(val), base_dir))}'>{label}</a>")
        if ctx_bits:
            notes.append("<span class='muted'>现场：" + " · ".join(ctx_bits) + "</span>")
    note_html = "<br>".join(notes) if notes else "<span class='muted'>-</span>"

    return (f"<tr><td>{idx}</td><td><b>{action}</b></td><td>{status}</td>"
            f"<td class='score'>{elapsed}</td><td>{match}</td><td>{shot}</td>"
            f"<td>{note_html}</td></tr>")


def render_report(result: RunResult, out_path: str | Path) -> Path:
    d = result.to_dict()
    status_key = result.status if result.status in ("passed", "failed", "error") else "pending"
    badge = _STATUS_BADGE[status_key][0]

    err_block = ""
    if result.error:
        err_block = f"<pre class='err-text'>{html.escape(str(result.error))}</pre>"

    body = _TEMPLATE.format(
        title=f"{result.case_name} - {result.status}",
        status_badge=badge,
        case_name=html.escape(result.case_name),
        run_id=result.run_id,
        case_path=html.escape(result.case_path),
        device=html.escape(str(d.get("device", {}).get("display_name", result.device.get("serial", "-")))),
        duration=result.duration_s,
        steps_total=len(result.steps),
        steps_passed=sum(1 for s in result.steps if s.status == "passed"),
        steps_failed=sum(1 for s in result.steps if s.status == "failed"),
        steps_skipped=sum(1 for s in result.steps if s.status == "skipped"),
        error_block=err_block,
        step_rows="\n".join(_step_row(s.to_dict(), Path(out_path).parent) for s in result.steps),
        env_json=html.escape(json.dumps(d.get("settings", {}), ensure_ascii=False, indent=2)),
        generated_at=__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        stage=__import__("apptest", fromlist=["STAGE"]).STAGE,
        artifacts_block=_artifacts_block(result.artifacts, Path(out_path).parent),
    )
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    log.info("HTML 报告已生成", ctx={"path": str(p)})
    return p
