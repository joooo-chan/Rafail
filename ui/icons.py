"""Минимальный набор иконок оверлея — отрисованы QPainter, без шрифтов и эмодзи.

Дизайн «Владыка Мудрости» (Raphael, Tensura): тонкие геометричные линейные
значки (кристалл, диалог, смена провайдера, настройки) с единым штрихом и
скруглением — спокойно, без икон-«слопа». Цвет задаётся при отрисовке.
"""
from __future__ import annotations

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

STROKE = 1.6


def _pix(size: int) -> tuple[QPixmap, QPainter]:
    pm = QPixmap(int(size), int(size))
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    return pm, p


def _stroke(p: QPainter, color: str) -> None:
    pen = QPen(QColor(color))
    pen.setWidthF(STROKE)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)


def _dot(p: QPainter, color: str) -> None:
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))


def crystal(size: int, color: str) -> QIcon:
    """Сигил Рафаила — ромб-кристалл с горизонтальной гранью."""
    pm, p = _pix(size)
    _stroke(p, color)
    m = size * 0.16
    cx = size / 2
    path = QPainterPath(QPointF(cx, m))
    path.lineTo(size - m, cx)
    path.lineTo(cx, size - m)
    path.lineTo(m, cx)
    path.closeSubpath()
    p.drawPath(path)
    p.drawLine(QPointF(m + size * 0.06, cx), QPointF(size - m - size * 0.06, cx))
    p.end()
    return QIcon(pm)


def chat(size: int, color: str) -> QIcon:
    """Диалог — скруглённый пузырь с хвостиком и тремя точками."""
    pm, p = _pix(size)
    _stroke(p, color)
    m = size * 0.16
    r = size * 0.14
    body = QRectF(m, m, size - 2 * m, (size - 2 * m) * 0.70)
    p.drawRoundedRect(body, r, r)
    tail = QPainterPath(QPointF(m + size * 0.13, body.bottom() - size * 0.02))
    tail.lineTo(m + size * 0.13, body.bottom() + size * 0.17)
    tail.lineTo(m + size * 0.30, body.bottom() - size * 0.02)
    p.drawPath(tail)
    dot = size * 0.06
    cy = body.center().y()
    _dot(p, color)
    for xf in (0.32, 0.50, 0.68):
        p.drawEllipse(QPointF(body.left() + body.width() * xf, cy), dot, dot)
    p.end()
    return QIcon(pm)


def swap(size: int, color: str) -> QIcon:
    """Смена провайдера — две встречные стрелки."""
    pm, p = _pix(size)
    _stroke(p, color)
    m = size * 0.16
    aw = size * 0.13
    # верхняя стрелка → влево
    p.drawLine(QPointF(size - m, size * 0.33), QPointF(m, size * 0.33))
    p.drawLine(QPointF(m, size * 0.33), QPointF(m + aw, size * 0.33 - aw))
    p.drawLine(QPointF(m, size * 0.33), QPointF(m + aw, size * 0.33 + aw))
    # нижняя стрелка → вправо
    p.drawLine(QPointF(m, size * 0.67), QPointF(size - m, size * 0.67))
    p.drawLine(QPointF(size - m, size * 0.67), QPointF(size - m - aw, size * 0.67 - aw))
    p.drawLine(QPointF(size - m, size * 0.67), QPointF(size - m - aw, size * 0.67 + aw))
    p.end()
    return QIcon(pm)


def sliders(size: int, color: str) -> QIcon:
    """Настройки — три ползунка с ручками на разных позициях."""
    pm, p = _pix(size)
    knob = size * 0.08
    m = size * 0.14
    for yf, kf in ((0.30, 0.42), (0.50, 0.66), (0.70, 0.30)):
        y = size * yf
        _stroke(p, color)
        p.drawLine(QPointF(m, y), QPointF(size - m, y))
        _dot(p, color)
        p.drawEllipse(QPointF(m + (size - 2 * m) * kf, y), knob, knob)
    p.end()
    return QIcon(pm)


_DRAWERS = {
    "crystal": crystal,
    "chat": chat,
    "swap": swap,
    "sliders": sliders,
}


def make(name: str, color: str, size: int = 18) -> QIcon:
    """Иконка по имени ('crystal'|'chat'|'swap'|'sliders')."""
    return _DRAWERS[name](size, color)
