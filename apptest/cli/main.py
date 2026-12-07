"""命令行入口。

用法：
    apptest devices                      # 列出 adb 可见设备
    apptest run demos/cases/login.yaml   # 执行用例（自动找设备）
    apptest run demos/cases/login.yaml --serial <serial> --mock
    apptest run case.yaml -P username=admin -P password=xxx   # 注入模板变量
    apptest init                         # 生成示例图标库 + 示例用例 + 目录
    apptest version
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .. import STAGE, __version__
from ..core.config import Settings, get_settings
from ..core.errors import AppTestError, ConfigValidationError
from ..core.logging_setup import configure_logging, get_logger

log = get_logger("cli")


def _load_dotenv() -> None:
    """轻量 .env 支持：只做 KEY=VALUE 注入，不引入依赖。"""
    for candidate in (Path(".env"), Path(".env.local")):
        if not candidate.exists():
            continue
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                import os

                os.environ.setdefault(k, v)
        except Exception as exc:
            log.warning(".env 读取失败", ctx={"file": str(candidate), "error": str(exc)})


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="apptest", description="AppTest 真机自动化测试平台")
    ap.add_argument("--env-file", default=None, help="指定 .env 文件路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_dev = sub.add_parser("devices", help="列出 adb 可见设备")
    p_dev.add_argument("--json", action="store_true", help="JSON 输出")

    p_run = sub.add_parser("run", help="执行用例")
    p_run.add_argument("case", help="用例 YAML 路径（或目录，执行其中全部用例）")
    p_run.add_argument("--serial", default=None, help="指定设备序列号")
    p_run.add_argument("--mock", action="store_true", help="使用 Mock 驱动（无真机联调）")
    p_run.add_argument("-P", "--param", action="append", default=[], metavar="K=V",
                       help="注入模板变量，可多次")
    p_run.add_argument("--out", default=None, help="报告输出目录（默认 runs/<run_id>）")
    p_run.add_argument("--no-html", action="store_true", help="不生成 HTML 报告")

    p_ai = sub.add_parser("ai", help="一句话执行：大模型规划 + 视觉识别 + 真机执行")
    p_ai.add_argument("instruction", help="自然语言测试意图，如「打开 PetSpace 发一条动态，标题和正文都写加油」")
    p_ai.add_argument("--serial", default=None, help="指定设备序列号")
    p_ai.add_argument("--app", default=None, help="元素库目录名（默认 demo）")
    p_ai.add_argument("--package", default=None, help="被测 App 包名")
    p_ai.add_argument("--page", default="", help="当前页面标识，写进候选元素元数据")
    p_ai.add_argument("--mock", action="store_true", help="使用 Mock 驱动（无真机联调）")
    p_ai.add_argument("--dry-run", action="store_true", help="只生成用例草稿并打印，不执行")
    p_ai.add_argument("--save-case", action="store_true", help="把生成的用例归档到 cases/generated/")
    p_ai.add_argument("--no-detect", action="store_true", help="跳过整屏元素识别（省一次视觉调用）")
    p_ai.add_argument("--no-record", action="store_true", help="本次不录屏")
    p_ai.add_argument("--no-html", action="store_true", help="不生成 HTML 报告")
    p_ai.add_argument("--out", default=None, help="报告输出目录（默认 runs/<run_id>）")

    p_el = sub.add_parser("elements", help="图标库：AI 识别候选 → 人工审核 → 入库")
    el_sub = p_el.add_subparsers(dest="elements_cmd", required=True)

    p_det = el_sub.add_parser("detect", help="截图并用视觉模型识别可点元素，存入候选库")
    p_det.add_argument("--app", required=True, help="元素库目录名，如 petspace")
    p_det.add_argument("--serial", default=None, help="指定设备序列号")
    p_det.add_argument("--page", default="", help="页面标识，如 home/publish")
    p_det.add_argument("--hint", default="", help="额外识别要求，如「只看底部 Tab 栏」")
    p_det.add_argument("--max", type=int, default=12, help="最多返回多少个候选")
    p_det.add_argument("--mock", action="store_true", help="使用 Mock 驱动（无真机联调）")

    p_rev = el_sub.add_parser("review", help="列出待审核候选与审核页路径")
    p_rev.add_argument("--app", default=None, help="只看某个 App 的候选")
    p_rev.add_argument("--session", default=None, help="只看指定会话目录")

    p_app = el_sub.add_parser("approve", help="审核通过：候选图并入正式图标库并合并 _meta.yaml")
    p_app.add_argument("--app", required=True, help="元素库目录名")
    p_app.add_argument("--session", default=None, help="指定会话目录，默认最新一次")
    p_app.add_argument("--names", default=None, help="逗号分隔的元素名，默认全部")
    p_app.add_argument("--overwrite", action="store_true", help="覆盖正式库中的同名元素")

    p_init = sub.add_parser("init", help="初始化示例图标库与示例用例")
    p_init.add_argument("--force", action="store_true", help="覆盖已存在文件")

    sub.add_parser("version", help="版本信息")
    return ap


def cmd_devices(args: argparse.Namespace, settings: Settings) -> int:
    from ..driver import list_devices

    devices = list_devices(settings)
    if args.json:
        print(json.dumps(devices, ensure_ascii=False, indent=2))
        return 0
    if not devices:
        print("未检测到任何设备。请检查：adb 是否安装、USB 是否连接、是否授权调试。")
        return 1
    print(f"共 {len(devices)} 台：")
    for d in devices:
        flag = "✓" if d["status"] == "device" else "×"
        line = f"  {flag} {d['serial']}  [{d['status']}]"
        extra = []
        if d.get("brand"):
            extra.append(d["brand"])
        if d.get("model"):
            extra.append(d["model"])
        if d.get("android_version"):
            extra.append(f"Android {d['android_version']}")
        if extra:
            line += "  " + " / ".join(extra)
        print(line)
    return 0


def _collect_cases(path: Path) -> list[Path]:
    if path.is_dir():
        found = sorted(p for p in path.rglob("*.y*ml") if not p.name.startswith("_"))
        if not found:
            raise AppTestError(f"目录中没有用例文件：{path}")
        return found
    return [path]


def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    from ..report import render_report
    from ..runner import CaseParser, Runner

    if args.mock:
        settings.runtime.mock_driver = True

    params: dict[str, str] = {}
    for kv in args.param or []:
        if "=" not in kv:
            raise AppTestError(f"--param 格式应为 K=V，收到：{kv}")
        k, _, v = kv.partition("=")
        params[k.strip()] = v

    case_paths = _collect_cases(Path(args.case))
    runner = Runner(settings=settings)
    exit_code = 0
    all_ok = True

    try:
        for cp in case_paths:
            case = CaseParser(params).load(cp)
            result = runner.run_case(case)
            if not args.no_html:
                out_dir = Path(args.out) if args.out else settings.runtime.runs_dir / result.run_id
                report = render_report(result, out_dir / "report.html")
                print(f"  报告: {report}")
            if not result.passed:
                all_ok = False
                exit_code = exit_code or 1
            print(f"[{result.status.upper():7}] {case.name}  "
                  f"({result.duration_s}s, steps={len(result.steps)})")
    finally:
        runner.close()

    if not all_ok:
        print("\n存在失败用例。详情见 runs/<run_id>/report.html 与 result.json")
    return exit_code


def cmd_ai(args: argparse.Namespace, settings: Settings) -> int:
    from ..agent import AgentService
    from ..report import render_report

    if args.mock:
        settings.runtime.mock_driver = True
    if args.no_record:
        settings.runtime.record_video = False

    svc = AgentService(settings=settings)
    try:
        if args.dry_run:
            draft, plan_path = svc.plan(
                args.instruction,
                app=args.app,
                package=args.package,
                detect=not args.no_detect,
                page=args.page,
            )
            print(draft.to_yaml())
            print(f"\n用例草稿：{plan_path}")
            if svc.session and svc.session.items:
                print(
                    f"候选元素：{svc.session.dir}（{len(svc.session.items)} 个）\n"
                    f"审核页：{svc.session.review_path}"
                )
            return 0

        result = svc.run(
            args.instruction,
            app=args.app,
            package=args.package,
            detect=not args.no_detect,
            save_case=args.save_case,
            page=args.page,
        )
        out_dir = Path(args.out) if args.out else settings.runtime.runs_dir / result.run_id
        if not args.no_html:
            report = render_report(result, out_dir / "report.html")
            print(f"  报告: {report}")
        print(f"[{result.status.upper():7}] {result.case_name}  "
              f"({result.duration_s}s, steps={len(result.steps)})")
        print("运行产物：")
        for key, val in result.artifacts.items():
            if val:
                print(f"  {key}: {val}")
        return 0 if result.passed else 1
    finally:
        svc.close()


def cmd_elements(args: argparse.Namespace, settings: Settings) -> int:
    from ..agent import ElementDetector, LLMClient
    from ..driver import create_driver
    from ..vision.candidates import approve, list_sessions

    if args.elements_cmd == "detect":
        import tempfile

        if getattr(args, "mock", False):
            settings.runtime.mock_driver = True
        client = LLMClient(settings.llm)
        detector = ElementDetector(client, settings.runtime.candidates_dir)
        driver = create_driver(serial=args.serial, settings=settings)
        try:
            shot = driver.screenshot(
                Path(tempfile.gettempdir()) / "apptest_elements_detect.png"
            )
            sess = detector.detect(
                shot,
                app=args.app,
                page=args.page,
                hint=args.hint,
                max_elements=args.max,
            )
        finally:
            driver.close()

        print(f"识别到 {len(sess.items)} 个候选元素：")
        for c in sess.items:
            print(f"  - {c.name}: {c.description or '-'} "
                  f"box={list(c.box)} conf={c.confidence:.2f}")
        print(f"\n候选目录: {sess.dir}")
        print(f"审核页:   {sess.review_path}")
        print(f"入库命令: python -m apptest elements approve --app {args.app} "
              f'--session "{sess.dir}"')
        return 0

    if args.elements_cmd == "review":
        from ..vision.candidates import CandidateSession

        if args.session:
            sessions = [Path(args.session)]
        else:
            sessions = list_sessions(settings.runtime.candidates_dir, args.app)
        if not sessions:
            print("没有待审核的候选元素。先执行：python -m apptest elements detect --app <app>")
            return 1
        for s in sessions:
            try:
                sess = CandidateSession.load(s)
            except Exception as exc:
                print(f"跳过 {s}：{exc}")
                continue
            print(f"\n[{sess.app}] {sess.session_id}  共 {len(sess.items)} 个候选")
            print(f"  审核页: {sess.review_path}")
            for c in sess.items:
                print(f"  - {c.name}: {c.description or '-'} box={list(c.box)}")
        return 0

    # approve
    names = [n.strip() for n in (args.names or "").split(",") if n.strip()] or None
    merged = approve(
        settings.runtime.candidates_dir,
        args.app,
        settings.runtime.elements_dir,
        names=names,
        session=Path(args.session) if args.session else None,
        overwrite=args.overwrite,
    )
    if not merged:
        print("没有元素入库（同名已存在？可用 --overwrite）")
        return 1
    for p in merged:
        print(f"已入库: {p}")
    print(f"\n共 {len(merged)} 个元素进入 elements/{args.app}/，下次执行用例即可使用")
    return 0


def cmd_init(args: argparse.Namespace, settings: Settings) -> int:
    import shutil

    root = settings.runtime.base_dir
    targets = [
        (root / "scripts" / "gen_demo_icons.py", root / "scripts" / "gen_demo_icons.py"),
        (root / "elements" / "demo", root / "elements" / "demo"),
        (root / "demos" / "cases", root / "demos" / "cases"),
    ]
    for src, dst in targets:
        if src == dst:
            continue
        if dst.exists() and not args.force:
            print(f"已存在，跳过：{dst}（--force 覆盖）")
            continue
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
        print(f"初始化：{dst}")
    print("\n下一步：")
    print("  1. 把你的 App 图标截图放入 elements/<你的app>/")
    print("  2. 复制 demos/cases/login.yaml 改写成你的用例")
    print("  3. apptest devices && apptest run demos/cases/login.yaml")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    _load_dotenv()
    settings = None
    try:
        settings = get_settings(reload=True)
        configure_logging(
            level=settings.runtime.log_level,
            log_dir=settings.runtime.runs_dir,
        )
    except ConfigValidationError as exc:
        configure_logging(level="ERROR")
        log.error("配置错误", ctx=exc.to_dict())
        for p in exc.details.get("problems", []):
            print(f"  ✗ {p}", file=sys.stderr)
        return exc.exit_code

    try:
        if args.cmd == "devices":
            return cmd_devices(args, settings)
        if args.cmd == "run":
            return cmd_run(args, settings)
        if args.cmd == "ai":
            return cmd_ai(args, settings)
        if args.cmd == "elements":
            return cmd_elements(args, settings)
        if args.cmd == "init":
            return cmd_init(args, settings)
        if args.cmd == "version":
            print(f"AppTest v{__version__} ({STAGE})")
            return 0
    except AppTestError as exc:
        log.error("执行失败", ctx=exc.to_dict())
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
