"""生成内置图标库的示例图标。

目的：让新人在没有自己 App 截图的情况下也能立刻跑通一次完整流程，
理解「图标库 → 用例 → 执行 → 报告」的数据流。

注意：这些是占位图标，接入真实 App 时请用真机截图替换（尺寸建议 60~160px，
带少量周围留白，能提高匹配稳定性）。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parents[1] / "elements" / "demo"


def _canvas(size: tuple[int, int] = (120, 120)) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    return img, ImageDraw.Draw(img)


def icon_login() -> Image.Image:
    """登录按钮：蓝色圆角矩形 + 白色箭头。"""
    img, d = _canvas((300, 96))
    d.rounded_rectangle([0, 0, 299, 95], radius=18, fill=(38, 110, 241, 255))
    d.polygon([(126, 26), (176, 48), (126, 70)], fill=(255, 255, 255, 255))
    d.rectangle([100, 44, 130, 52], fill=(255, 255, 255, 255))
    return img


def icon_username() -> Image.Image:
    """用户名输入框左侧的人形图标。"""
    img, d = _canvas()
    d.ellipse([34, 12, 86, 64], fill=(120, 132, 148, 255))
    d.pieslice([18, 66, 102, 150], 180, 360, fill=(120, 132, 148, 255))
    return img


def icon_password() -> Image.Image:
    """密码输入框左侧的锁图标。"""
    img, d = _canvas()
    d.arc([36, 14, 84, 62], 180, 360, fill=(120, 132, 148, 255), width=8)
    d.rounded_rectangle([28, 48, 92, 106], radius=10, fill=(120, 132, 148, 255))
    d.ellipse([54, 66, 66, 78], fill=(255, 255, 255, 255))
    d.rectangle([57, 74, 63, 92], fill=(255, 255, 255, 255))
    return img


def icon_search() -> Image.Image:
    """搜索放大镜，用于首页搜索入口。"""
    img, d = _canvas()
    d.ellipse([22, 18, 82, 78], outline=(70, 78, 92, 255), width=9)
    d.line([78, 74, 104, 100], fill=(70, 78, 92, 255), width=12)
    return img


def icon_tab_home() -> Image.Image:
    """底部 Tab：首页。"""
    img, d = _canvas()
    d.polygon([(60, 18), (104, 58), (16, 58)], fill=(255, 122, 69, 255))
    d.rectangle([28, 56, 92, 100], fill=(255, 122, 69, 255))
    d.rectangle([50, 70, 70, 100], fill=(255, 255, 255, 255))
    return img


def icon_tab_mine() -> Image.Image:
    """底部 Tab：我的。"""
    img, d = _canvas()
    d.ellipse([40, 14, 80, 54], fill=(255, 122, 69, 255))
    d.pieslice([20, 58, 100, 138], 180, 360, fill=(255, 122, 69, 255))
    return img


def icon_back() -> Image.Image:
    """左上角返回。"""
    img, d = _canvas()
    d.line([(58, 24), (26, 60), (58, 96)], fill=(40, 44, 52, 255), width=11)
    return img


def icon_avatar() -> Image.Image:
    """首页头像入口，用于断言登录成功。"""
    img, d = _canvas()
    d.ellipse([0, 0, 119, 119], fill=(255, 196, 61, 255))
    d.ellipse([38, 22, 82, 66], fill=(255, 255, 255, 255))
    d.pieslice([20, 64, 100, 144], 180, 360, fill=(255, 255, 255, 255))
    return img


ICONS = {
    "login_btn": icon_login,
    "username_icon": icon_username,
    "password_icon": icon_password,
    "search_icon": icon_search,
    "tab_home": icon_tab_home,
    "tab_mine": icon_tab_mine,
    "back_icon": icon_back,
    "home_avatar": icon_avatar,
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in ICONS.items():
        p = OUT / f"{name}.png"
        fn().save(p)
        print(f"generated {p}")
    print(f"\n共生成 {len(ICONS)} 个图标 -> {OUT}")


if __name__ == "__main__":
    main()
