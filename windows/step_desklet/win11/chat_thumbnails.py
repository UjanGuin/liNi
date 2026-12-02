"""Render small raster thumbnails for local chat attachments."""

import base64
from functools import lru_cache

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, QSize, Qt
from PyQt6.QtGui import QImage, QImageReader, QPainter, QPainterPath

from step_desklet.core.chat_files import attachment_database
from step_desklet.core.document_extract import MAX_IMAGE_PIXELS

THUMBNAIL_SIZE = 94
_RASTER_FORMATS = {b"bmp", b"jpg", b"jpeg", b"png", b"webp"}


@lru_cache(maxsize=192)
def attachment_thumbnail(database, file_id, digest):
    with attachment_database(database) as db:
        row = db.execute("SELECT content FROM attachment_files WHERE id=? AND digest=?", (file_id, digest)).fetchone()
    if row is None:
        return ""
    data = QBuffer()
    data.setData(row[0])
    data.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(data)
    reader.setDecideFormatFromContent(True)
    if bytes(reader.format()) not in _RASTER_FORMATS:
        return ""
    size = reader.size()
    if not size.isValid() or not 0 < size.width() * size.height() <= MAX_IMAGE_PIXELS:
        return ""
    reader.setAutoTransform(True)
    side = 2 * THUMBNAIL_SIZE
    largest = max(size.width(), size.height())
    smallest = min(size.width(), size.height())
    if smallest > side and largest * side / smallest <= 1024:
        reader.setScaledSize(size.scaled(QSize(side, side), Qt.AspectRatioMode.KeepAspectRatioByExpanding))
    image = reader.read()
    if image.isNull():
        return ""
    # Crop to the middle before scaling, including for very tall or wide images.
    edge = min(image.width(), image.height())
    image = image.copy((image.width() - edge) // 2, (image.height() - edge) // 2, edge, edge)
    image = image.scaled(side, side, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    rounded = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    rounded.fill(Qt.GlobalColor.transparent)
    with QPainter(rounded) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, side, side), 23, 23)
        painter.setClipPath(clip)
        painter.drawImage(0, 0, image)
    encoded = QByteArray()
    output = QBuffer(encoded)
    output.open(QIODevice.OpenModeFlag.WriteOnly)
    if rounded.save(output, "PNG"):
        return base64.b64encode(bytes(encoded)).decode("ascii")
    return ""
