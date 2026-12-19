import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MAIN_SCRIPT = BASE_DIR / "main.py"
INDEX_HTML = BASE_DIR / "index.html"
ICON_PATH = BASE_DIR / "ai_presentation.ico"
DIST_DIR = BASE_DIR / "dist"
BUILD_DIR = BASE_DIR / "build"

APP_NAME = "AI Presentation"
APP_VERSION = "1.0.0.0"
COMPANY_NAME = "NULLER Studio Software"
DESCRIPTION = "AI Presentation — Генератор презентаций PowerPoint на базе ИИ"


def ensure_package(import_name: str, pip_name: str) -> None:
    """Проверяет наличие пакета и при необходимости устанавливает его через pip."""
    try:
        __import__(import_name)
    except ImportError:
        print(f"[INFO] Установка зависимости: {pip_name}...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", pip_name])


def generate_app_icon(output_ico: Path) -> None:
    """
    Генерирует многоразмерную Windows-иконку (.ico) в фирменном стиле AI Presentation:
    тёмно-обсидиановая подложка, белая четырёхконечная звезда и неоново-синий крест X.
    """
    from PIL import Image, ImageDraw, ImageFilter

    size = 512
    supersample = 2
    s = size * supersample

    canvas = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # 1. Закруглённая тёмная подложка (стиль Windows 11)
    margin = int(s * 0.05)
    radius = int(s * 0.22)
    draw.rounded_rectangle(
        [margin, margin, s - margin, s - margin],
        radius=radius,
        fill=(6, 10, 20, 255),
        outline=(45, 115, 235, 190),
        width=int(s * 0.014),
    )

    # 2. Мягкое неоново-синее свечение по центру
    glow_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    c = s / 2.0
    r_glow = s * 0.34
    glow_draw.ellipse(
        [c - r_glow, c - r_glow, c + r_glow, c + r_glow],
        fill=(37, 99, 235, 115),
    )
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=int(s * 0.08)))
    canvas = Image.alpha_composite(canvas, glow_layer)

    # 3. Маска четырёхконечной звезды (аналог геометрии Gemini / AI Presentation)
    star_mask = Image.new("L", (s, s), 0)
    star_draw = ImageDraw.Draw(star_mask)

    star_points = []
    steps = 360
    r_outer = s * 0.39
    exponent = 2.65
    for i in range(steps):
        theta = (2.0 * math.pi * i) / steps
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)
        x = c + r_outer * math.copysign(abs(cos_t) ** exponent, cos_t)
        y = c + r_outer * math.copysign(abs(sin_t) ** exponent, sin_t)
        star_points.append((x, y))

    star_draw.polygon(star_points, fill=255)

    # 4. Белая заливка звезды + неоново-синий крест X внутри звезды
    star_art = Image.new("RGBA", (s, s), (244, 248, 255, 255))

    def eval_quad_bezier(p0, p1, p2, num=80):
        pts = []
        for idx in range(num + 1):
            t = idx / num
            inv = 1.0 - t
            bx = inv * inv * p0[0] + 2 * inv * t * p1[0] + t * t * p2[0]
            by = inv * inv * p0[1] + 2 * inv * t * p1[1] + t * t * p2[1]
            pts.append((bx, by))
        return pts

    arc1 = eval_quad_bezier((s * 0.22, s * 0.22), (s * 0.50, s * 0.66), (s * 0.78, s * 0.22))
    arc2 = eval_quad_bezier((s * 0.22, s * 0.78), (s * 0.50, s * 0.34), (s * 0.78, s * 0.78))

    arc_glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    arc_glow_draw = ImageDraw.Draw(arc_glow)
    arc_glow_draw.line(arc1, fill=(56, 189, 248, 220), width=int(s * 0.075), joint="curve")
    arc_glow_draw.line(arc2, fill=(56, 189, 248, 220), width=int(s * 0.075), joint="curve")
    arc_glow = arc_glow.filter(ImageFilter.GaussianBlur(radius=int(s * 0.025)))
    star_art = Image.alpha_composite(star_art, arc_glow)

    art_draw = ImageDraw.Draw(star_art)
    art_draw.line(arc1, fill=(37, 99, 235, 255), width=int(s * 0.052), joint="curve")
    art_draw.line(arc2, fill=(37, 99, 235, 255), width=int(s * 0.052), joint="curve")
    art_draw.line(arc1, fill=(96, 165, 250, 255), width=int(s * 0.022), joint="curve")
    art_draw.line(arc2, fill=(96, 165, 250, 255), width=int(s * 0.022), joint="curve")

    star_art.putalpha(star_mask)
    final_hi = Image.alpha_composite(canvas, star_art)
    final_icon = final_hi.resize((size, size), Image.Resampling.LANCZOS)

    icon_sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    final_icon.save(output_ico, format="ICO", sizes=icon_sizes)
    print(f"[OK] Иконка приложения создана: {output_ico}")


def create_windows_version_file(temp_dir: Path) -> Path:
    """Создаёт файл ресурсов версии Windows для свойств .exe (Название, Автор, Описание)."""
    ver_parts = [int(x) for x in APP_VERSION.split(".")]
    while len(ver_parts) < 4:
        ver_parts.append(0)
    ver_tuple = tuple(ver_parts[:4])

    version_content = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={ver_tuple},
    prodvers={ver_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
      StringTable(
        u'041904B0',
        [StringStruct(u'CompanyName', u'{COMPANY_NAME}'),
        StringStruct(u'FileDescription', u'{DESCRIPTION}'),
        StringStruct(u'FileVersion', u'{APP_VERSION}'),
        StringStruct(u'InternalName', u'{APP_NAME}'),
        StringStruct(u'LegalCopyright', u'© 2026 {COMPANY_NAME}'),
        StringStruct(u'OriginalFilename', u'{APP_NAME}.exe'),
        StringStruct(u'ProductName', u'{APP_NAME}'),
        StringStruct(u'ProductVersion', u'{APP_VERSION}')])
      ]),
    VarFileInfo([VarStruct(u'Translation', [1049, 1200])])
  ]
)
"""
    ver_file = temp_dir / "version_info.txt"
    ver_file.write_text(version_content, encoding="utf-8")
    return ver_file


def build_executable() -> None:
    if not MAIN_SCRIPT.exists():
        print(f"[ERROR] Не найден главный файл: {MAIN_SCRIPT}")
        sys.exit(1)

    if not INDEX_HTML.exists():
        print(f"[ERROR] Не найден файл интерфейса: {INDEX_HTML}")
        sys.exit(1)

    ensure_package("PIL", "Pillow")
    ensure_package("webview", "pywebview")
    ensure_package("PyInstaller", "pyinstaller")

    generate_app_icon(ICON_PATH)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        version_file = create_windows_version_file(tmp_path)

        sep = ";" if os.name == "nt" else ":"
        add_data_arg = f"{INDEX_HTML}{sep}."

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile",
            "--windowed",
            f"--name={APP_NAME}",
            f"--icon={ICON_PATH}",
            f"--add-data={add_data_arg}",
            "--collect-all=playwright",
            "--collect-all=webview",
            "--hidden-import=uvicorn.logging",
            "--hidden-import=uvicorn.loops",
            "--hidden-import=uvicorn.loops.auto",
            "--hidden-import=uvicorn.protocols",
            "--hidden-import=uvicorn.protocols.http",
            "--hidden-import=uvicorn.protocols.http.auto",
            "--hidden-import=uvicorn.lifespan",
            "--hidden-import=uvicorn.lifespan.on",
        ]

        if os.name == "nt":
            cmd.append(f"--version-file={version_file}")

        cmd.append(str(MAIN_SCRIPT))

        print(f"[INFO] Запуск сборки '{APP_NAME}.exe'...")
        subprocess.check_call(cmd, cwd=str(BASE_DIR))

    exe_path = DIST_DIR / f"{APP_NAME}.exe"
    if exe_path.exists():
        final_exe = BASE_DIR / f"{APP_NAME}.exe"
        shutil.copy2(exe_path, final_exe)
        print(f"\n[SUCCESS] Готово! Исполняемый файл создан:\n  -> {final_exe}")
    else:
        print("[ERROR] Сборка завершилась, но файл .exe не найден в папке dist.")


if __name__ == "__main__":
    build_executable()
