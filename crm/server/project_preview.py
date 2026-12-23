"""Создание локальной копии для просмотра, оригинал всегда сохраняется отдельно."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


class PreviewError(ValueError):
    pass


def preview(name, data):
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise PreviewError("Файл не содержит заголовок PDF")
        return data, "application/pdf"
    if suffix not in (".dwg", ".dxf", ".doc", ".docx", ".xlsx"):
        raise PreviewError("Этот формат доступен как исходный файл для инженерной программы.")
    with tempfile.TemporaryDirectory(prefix="crm-preview-") as work:
        root = Path(work)
        source = root / ("drawing" + suffix)
        source.write_bytes(data)

        def run(command):
            try:
                subprocess.run(command, cwd=root, timeout=90, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=True)
            except FileNotFoundError:
                raise PreviewError(f"Для просмотра на сервере требуется {Path(command[0]).name}") from None
            except (subprocess.SubprocessError, OSError):
                raise PreviewError("Не удалось построить предпросмотр. Проверьте формат и целостность файла.") from None

        if suffix == ".dwg":
            run([os.environ.get("CRM_DWG2DXF", "dwg2dxf"), "-o", "drawing.dxf", source.name])
            source = root / "drawing.dxf"
        if suffix in (".dwg", ".dxf"):
            run([os.environ.get("CRM_CAD_PYTHON", sys.executable),
                 str(Path(__file__).resolve()), str(source)])
            result, mime = root / "drawing.svg", "image/svg+xml"
        else:
            run(["libreoffice", "-env:UserInstallation=" + (root / "profile").as_uri(),
                 "--headless", "--convert-to", "pdf", "--outdir", str(root), str(source)])
            result, mime = root / "drawing.pdf", "application/pdf"
        if not result.is_file() or not 0 < result.stat().st_size <= 64 * 1024 * 1024:
            raise PreviewError("Просмотр пуст или превышает 64 МиБ. Исходный файл доступен для скачивания.")
        return result.read_bytes(), mime


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 << 20, 64 << 20))
    import ezdxf
    from ezdxf.addons.drawing import Frontend, RenderContext, layout, svg
    from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy, ColorPolicy

    source = Path(sys.argv[1])
    doc = ezdxf.readfile(source)
    target = svg.SVGBackend()
    config = Configuration(background_policy=BackgroundPolicy.WHITE, color_policy=ColorPolicy.COLOR)
    Frontend(RenderContext(doc), target, config=config).draw_layout(doc.modelspace())
    source.with_suffix(".svg").write_text(target.get_string(layout.Page(0, 0, max_width=420, max_height=420)), encoding="utf-8")
