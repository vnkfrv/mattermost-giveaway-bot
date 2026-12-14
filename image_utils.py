"""
Нормализация картинки анонса (§8 TZ.md): проверка, что это действительно
JPEG/PNG/WEBP, поворот по EXIF, ресайз и перекодирование.

Размер присланного файла не ограничен (изм. 2026-10-28): результат всегда не больше
1920×1080 (вертикальная — 1080×1920) и не больше 3 МБ. Перекодирование заодно
удаляет метаданные EXIF (в том числе геолокацию с телефона). Изображение с
прозрачностью сохраняется в PNG, остальные — в JPEG.
"""

import warnings
from io import BytesIO

from PIL import Image, ImageOps

import logutil
from config import IMAGE_JPEG_QUALITY, IMAGE_MAX_BYTES, IMAGE_MAX_LONG_SIDE, IMAGE_MAX_SHORT_SIDE, log

# Защита от «декомпрессионной бомбы»: проверяем габариты ДО декодирования растра.
# JPEG декодируется сразу уменьшенным (draft), поэтому ему можно больше: так проходят
# снимки 108–200 Мп с современных телефонов. PNG/WEBP раскрываются целиком.
MAX_PIXELS = 64_000_000           # ~64 Мп для PNG/WEBP
MAX_PIXELS_JPEG = 250_000_000     # ~250 Мп для JPEG
Image.MAX_IMAGE_PIXELS = MAX_PIXELS_JPEG
# Если в 3 МБ не уложились и при низком качестве — уменьшаем шагами, но не мельче этого.
_MIN_LONG_SIDE = 480
_JPEG_QUALITIES = (IMAGE_JPEG_QUALITY, 80, 70, 60, 50)

# Формат определяем по содержимому, а не по расширению файла. MPO — тот же JPEG с
# дополнительными кадрами: так современные телефоны сохраняют HDR-снимки (карта
# яркости у iPhone, Ultra HDR у Android). Берём основной кадр, как обычный JPEG.
_JPEG_FORMATS = {"JPEG", "MPO"}
_ALLOWED_FORMATS = _JPEG_FORMATS | {"PNG", "WEBP"}


def _has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    return img.mode == "P" and "transparency" in img.info


def _fit(size: tuple[int, int]) -> tuple[int, int]:
    """Размер, вписанный в 1920×1080 (вертикальный — в 1080×1920); не увеличиваем."""
    w, h = size
    scale = min(1.0, IMAGE_MAX_LONG_SIDE / max(w, h), IMAGE_MAX_SHORT_SIDE / min(w, h))
    return max(1, round(w * scale)), max(1, round(h * scale))


def _encode(img: Image.Image, alpha: bool) -> bytes:
    """Кодирует в JPEG (или PNG при прозрачности) не больше IMAGE_MAX_BYTES: сначала
    снижаем качество JPEG, потом уменьшаем картинку шагами по 20%."""
    while True:
        if alpha:
            out = BytesIO()
            img.save(out, format="PNG", optimize=True)
            if out.tell() <= IMAGE_MAX_BYTES:
                return out.getvalue()
        else:
            for quality in _JPEG_QUALITIES:
                out = BytesIO()
                img.save(out, format="JPEG", quality=quality, optimize=True)
                if out.tell() <= IMAGE_MAX_BYTES:
                    return out.getvalue()
        w, h = img.size
        if max(w, h) <= _MIN_LONG_SIDE:
            return out.getvalue()  # мельче не ужимаем: такой файл почти наверняка < 3 МБ
        img = img.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))), Image.LANCZOS)


def normalize(data: bytes) -> tuple[bytes, str] | None:
    """Байты исходника -> (байты результата, расширение 'jpg'|'png') или None,
    если это не поддерживаемое изображение или его не удалось обработать."""
    try:
        with warnings.catch_warnings():
            # Слишком большой растр — сразу отказ (а не предупреждение в stderr).
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(BytesIO(data))
        if (img.format or "").upper() not in _ALLOWED_FORMATS:
            log.info("Картинка отклонена: формат %r не поддерживается", img.format)
            return None
        width, height = img.size
        limit = MAX_PIXELS_JPEG if img.format in _JPEG_FORMATS else MAX_PIXELS
        if width * height > limit:
            log.info("Картинка отклонена: %dx%d больше %d пикселей", width, height, limit)
            return None
        if img.format in _JPEG_FORMATS:
            # JPEG умеет декодироваться сразу в 1/2, 1/4, 1/8 размера (не меньше
            # нужного): фото 8000×6000 займёт в памяти 4000×3000 вместо полного.
            img.draft(img.mode, (IMAGE_MAX_SHORT_SIDE, IMAGE_MAX_SHORT_SIDE))
        img.load()
        img = ImageOps.exif_transpose(img)
        target = _fit(img.size)
        if target != img.size:
            img = img.resize(target, Image.LANCZOS)
        alpha = _has_alpha(img)
        result = _encode(img.convert("RGBA" if alpha else "RGB"), alpha)
        ext = "png" if alpha else "jpg"
    except Exception as e:  # noqa: BLE001 — битый/неподдерживаемый файл = просто отказ
        log.info("Не удалось обработать картинку: %s", logutil.brief(e))
        return None
    log.info("Картинка обработана: %dx%d -> %s, %d КБ -> %d КБ (%s)",
             width, height, "%dx%d" % Image.open(BytesIO(result)).size, len(data) // 1024, len(result) // 1024, ext)
    return result, ext
