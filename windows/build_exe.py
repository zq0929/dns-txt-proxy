"""跨平台打包脚本。

Windows  : python windows/build_exe.py        -> dist/DNS-TXT-Proxy-Manager.exe
macOS    : python windows/build_exe.py        -> dist/DNS-TXT-Proxy-Manager.app
Linux    : python windows/build_exe.py        -> dist/DNS-TXT-Proxy-Manager

可用环境变量控制：
    APP_NAME      产物名称（默认 DNS-TXT-Proxy-Manager）
    ONE_DIR       设为 1 时打成目录而不是单文件（macOS 上建议，启动更快）
"""
import os
import sys
import subprocess
import shutil
import tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON_ICO = os.path.join(PROJECT_ROOT, "windows", "resources", "icon.ico")
ICON_ICNS = os.path.join(PROJECT_ROOT, "windows", "resources", "icon.icns")
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
APP_NAME = os.environ.get("APP_NAME", "DNS-TXT-Proxy-Manager")
ONE_DIR = os.environ.get("ONE_DIR", "") == "1"

# 生成的图标写到构建临时目录，避免改动仓库里被跟踪的 icon.ico
BUILD_TMP = None


def _force_utf8_stdout():
    """修复：Windows 上 Python 的 stdout 默认走 ANSI 代码页（英文系统是 cp1252），
    脚本里 print 中文会直接抛 UnicodeEncodeError 中断打包。
    GitHub 的 windows-latest runner 就是这种情况。"""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc in ("utf8", "utf8mb4"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _tmp_icon_dir() -> str:
    global BUILD_TMP
    if BUILD_TMP is None:
        BUILD_TMP = tempfile.mkdtemp(prefix="dnsproxy-icon-")
    return BUILD_TMP


def ensure_icon():
    """返回当前平台可用的图标路径，没有就现生成一个"""
    if IS_MAC and os.path.exists(ICON_ICNS):
        return ICON_ICNS
    if IS_WIN and os.path.exists(ICON_ICO):
        # 仓库里的 icon.ico 只有 64x64，Windows 任务栏/资源管理器大图标会糊。
        # 若发现尺寸不足则重建一个多尺寸 ico。
        try:
            from PIL import Image
            with Image.open(ICON_ICO) as _im:
                sizes = _im.info.get('sizes') or {_im.size}
            if max(s[0] for s in sizes) >= 256:
                return ICON_ICO
        except Exception:
            return ICON_ICO
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    img = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([8, 8, 248, 248], fill='#1976D2')
    draw.ellipse([40, 40, 216, 216], fill='#1565C0')
    try:
        font = ImageFont.truetype("arial.ttf", 72)
    except Exception:
        try:
            font = ImageFont.load_default(size=72)
        except Exception:
            font = ImageFont.load_default()
    text = "DNS"
    try:
        box = draw.textbbox((0, 0), text, font=font)
        w, h = box[2] - box[0], box[3] - box[1]
        draw.text(((256 - w) / 2 - box[0], (256 - h) / 2 - box[1]),
                  text, fill='white', font=font)
    except Exception:
        draw.text((56, 90), text, fill='white')

    try:
        if IS_MAC:
            # .icns 需要多分辨率，交给 Pillow 从 256x256 生成
            if os.path.exists(ICON_ICNS):
                return ICON_ICNS
            path = os.path.join(_tmp_icon_dir(), "icon.icns")
            img.save(path, format="ICNS")
            return path
        # 注意：Pillow 用 sizes= 生成 ICO 时各尺寸都从原图缩放；
        # 原图是 256x256，所以能得到清晰的 16~256 全套。
        path = os.path.join(_tmp_icon_dir(), "icon.ico")
        img.save(path, format="ICO",
                 sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                        (64, 64), (128, 128), (256, 256)])
        return path
    except Exception:
        return None


def main():
    _force_utf8_stdout()
    print("正在安装 PyInstaller...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])

    icon_path = ensure_icon()
    main_script = os.path.join(PROJECT_ROOT, "windows", "main.py")
    core_script = os.path.join(PROJECT_ROOT, "dns-txt-proxy.py")
    config_file = os.path.join(PROJECT_ROOT, "config.conf.example")

    # 修复：--add-data 的 DEST 被当成【目录】，写 "xxx:config.conf" 会让包里
    # 出现一个名为 config.conf 的目录（里面塞 config.conf.example），
    # 于是首次运行时"把内置配置复制到可写目录"这一步永远失败。
    # 正确做法是让源文件名就叫 config.conf，并把它放到包根目录 "."。
    staging = tempfile.mkdtemp(prefix="dnsproxy-build-")
    staged_config = os.path.join(staging, "config.conf")
    if os.path.exists(config_file):
        shutil.copy2(config_file, staged_config)
    else:
        open(staged_config, "w", encoding="utf-8").write("[global]\n")

    # PyInstaller 的 --add-data 分隔符：Windows 是 ;，其它平台是 :
    sep = os.pathsep

    cmd = [
        sys.executable, "-m", "PyInstaller",
        main_script,
        "--onedir" if ONE_DIR else "--onefile",
        "--windowed",
        f"--name={APP_NAME}",
        "--add-data", f"{core_script}{sep}.",
        "--add-data", f"{staged_config}{sep}.",
        # dnspython 的 resolver 是动态加载的，必须显式声明
        "--hidden-import", "dns.resolver",
        "--hidden-import", "dns.rdatatype",
        "--hidden-import", "dns.rdtypes.ANY.TXT",
        "--collect-submodules", "dns",
        "--collect-submodules", "customtkinter",
        # 修复：pystray 的后端是运行时按平台动态 import 的，不显式带上
        # 打包后 macOS 上托盘图标会直接不可用
        "--hidden-import", "pystray._darwin",
        "--hidden-import", "pystray._win32",
        "--hidden-import", "pystray._xorg",
        "--hidden-import", "PIL._tkinter_finder",
        "--distpath", os.path.join(PROJECT_ROOT, "dist"),
        "--workpath", os.path.join(PROJECT_ROOT, "build"),
        "--specpath", PROJECT_ROOT,
        "--clean",
        "--noconfirm",
    ]
    if icon_path:
        cmd.insert(4, f"--icon={icon_path}")
    if IS_MAC:
        # macOS 上 --windowed 会产出 .app；同时保留一个可直接运行的二进制
        cmd.append("--osx-bundle-identifier=com.nary24.dnstxtproxy")

    print("正在打包...")
    print(" ".join(cmd))
    try:
        subprocess.check_call(cmd)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if BUILD_TMP:
            shutil.rmtree(BUILD_TMP, ignore_errors=True)

    if IS_MAC:
        produced = os.path.join(PROJECT_ROOT, "dist", f"{APP_NAME}.app")
    elif ONE_DIR:
        produced = os.path.join(PROJECT_ROOT, "dist", APP_NAME)
    else:
        exe = f"{APP_NAME}.exe" if IS_WIN else APP_NAME
        produced = os.path.join(PROJECT_ROOT, "dist", exe)

    print(f"\n打包完成：{produced}")
    if os.path.isdir(produced):
        print("（目录产物）")
    elif os.path.exists(produced):
        print(f"大小：{os.path.getsize(produced) / 1024 / 1024:.1f} MB")

    # 供 CI 校验产物路径
    print(f"::artifact::{produced}")


if __name__ == "__main__":
    main()
