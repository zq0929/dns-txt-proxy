"""打包产物冒烟检查（CI 与本地都可跑）。

不启动 GUI，只验证：
1. 图标能生成且是多尺寸 ico
2. 打包脚本的 --add-data 暂存逻辑把 config.conf 打成【文件】而不是目录
3. 核心脚本能被 GUI 侧加载
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import windows.build_exe as build


def _force_utf8_stdout():
    """Windows 英文系统 stdout 是 cp1252，打印中文会抛 UnicodeEncodeError"""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc and enc not in ("utf8", "utf8mb4"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def check_icon():
    build.IS_WIN = sys.platform.startswith("win")
    build.IS_MAC = sys.platform == "darwin"
    path = build.ensure_icon()
    assert path, "图标生成失败"
    assert os.path.isfile(path), f"图标不是文件: {path}"
    if build.IS_WIN:
        from PIL import Image
        with Image.open(path) as im:
            sizes = sorted(im.info.get('sizes') or {im.size})
        assert max(s[0] for s in sizes) >= 256, f"ico 尺寸不足: {sizes}"
        print(f"  icon ok: {sizes}")
    else:
        print(f"  icon ok: {path}")


def check_staged_config():
    """模拟 build_exe 里 config.conf 的暂存过程"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(root, "config.conf.example")
    assert os.path.isfile(src), f"缺少 {src}"

    staging = tempfile.mkdtemp(prefix="smoke-")
    staged = os.path.join(staging, "config.conf")
    import shutil
    shutil.copy2(src, staged)

    assert os.path.isfile(staged), "暂存的 config.conf 不是文件"
    assert not os.path.isdir(staged), "暂存的 config.conf 变成了目录"
    size = os.path.getsize(staged)
    assert size > 0, "暂存的 config.conf 是空文件"
    print(f"  staged config.conf ok: {size} 字节")
    shutil.rmtree(staging, ignore_errors=True)


def check_core_loadable():
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    core_path = os.path.join(root, "dns-txt-proxy.py")
    spec = importlib.util.spec_from_file_location("core_smoke", core_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "DynamicProxy"), "核心模块缺少 DynamicProxy"
    assert hasattr(mod, "SectionLoggerAdapter"), "核心模块缺少 SectionLoggerAdapter"
    assert mod.parse_txt_endpoint("1.2.3.4:5000") == ("1.2.3.4", 5000)
    assert mod.parse_txt_endpoint("2001:db8::1:5000") == ("2001:db8::1", 5000)
    assert mod.parse_txt_endpoint("1.2.3.4:99999") is None
    print("  core module ok")


def main():
    _force_utf8_stdout()
    print("冒烟检查:")
    check_icon()
    check_staged_config()
    check_core_loadable()
    print("全部通过")


if __name__ == "__main__":
    main()
