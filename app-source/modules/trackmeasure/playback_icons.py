"""Phantom-style playback artwork shared by Cine workspaces."""
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap, QPolygonF


def create_playback_icon(kind, size=24):
    """Draw crisp PCC-style transport symbols without relying on OS icons."""
    # Draw at Retina resolution so icon edges stay sharp on scaled desktops.
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor('#ffffff'))

    def triangle(center_x, direction, width=7, height=12):
        half_h = height / 2
        if direction == 'left':
            points = [
                QPointF(center_x - width / 2, size / 2),
                QPointF(center_x + width / 2, size / 2 - half_h),
                QPointF(center_x + width / 2, size / 2 + half_h),
            ]
        else:
            points = [
                QPointF(center_x + width / 2, size / 2),
                QPointF(center_x - width / 2, size / 2 - half_h),
                QPointF(center_x - width / 2, size / 2 + half_h),
            ]
        painter.drawPolygon(QPolygonF(points))

    if kind in ('first', 'last'):
        backward = kind == 'first'
        painter.drawRoundedRect(QRectF(2 if backward else 19, 5, 3, 14), 1, 1)
        triangle(10 if backward else 8, 'left' if backward else 'right', 6, 12)
        triangle(16 if backward else 14, 'left' if backward else 'right', 6, 12)
    elif kind == 'reverse':
        triangle(size / 2, 'left', 10, 14)
    elif kind == 'pause':
        painter.drawRoundedRect(QRectF(6, 5, 4, 14), 1, 1)
        painter.drawRoundedRect(QRectF(14, 5, 4, 14), 1, 1)
    elif kind == 'forward':
        triangle(size / 2, 'right', 10, 14)
    elif kind == 'fast_reverse':
        triangle(9, 'left', 7, 12)
        triangle(15, 'left', 7, 12)
    elif kind == 'previous_frame':
        painter.drawRoundedRect(QRectF(5, 5, 3, 14), 1, 1)
        triangle(14, 'left', 9, 12)
    elif kind == 'next_frame':
        triangle(10, 'right', 9, 12)
        painter.drawRoundedRect(QRectF(16, 5, 3, 14), 1, 1)
    elif kind == 'fast_forward':
        triangle(9, 'right', 7, 12)
        triangle(15, 'right', 7, 12)

    painter.end()
    return QIcon(pixmap)
