"""История цен в цветах «За облаками». Рисуем на отдельном Figure без глобального состояния pyplot."""

from __future__ import annotations

import io
from datetime import datetime, timezone


def render_price_chart(
    series: list[tuple[float, int]],
    median: float | None,
    title: str,
    now_price: int | None = None,
) -> bytes | None:
    """PNG для Telegram. Если данных мало или отрисовка недоступна, остаётся сводка текстом."""
    if len(series) < 2:
        return None
    try:
        import matplotlib.dates as mdates
        import matplotlib.ticker as ticker
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.font_manager import FontProperties

        from .clouds.canvas import (
            ASSETS,
            BASE,
            CREAM,
            ICE,
            INK,
            MIST,
            PEACH,
            STEEL,
            WHITE,
            Canvas,
        )
    except ImportError:
        return None

    ordered = sorted(series, key=lambda x: x[0])
    times = [datetime.fromtimestamp(ts, timezone.utc) for ts, _ in ordered]
    prices = [v for _, v in ordered]
    dates_in_title = title.rpartition(", ")
    route = dates_in_title[0] or title
    subtitle = ("История цен · " + dates_in_title[2]) if dates_in_title[1] else "История цен"
    hours = (times[-1] - times[0]).total_seconds() / 3600
    if hours < 24:
        subtitle += " · UTC"
    header = Canvas(184, "sunset")
    header.text(34, 74, route, 49, WHITE, 680, 588)
    header.text(36, 124, subtitle, 35, CREAM, 540, 554)
    fig = Figure(figsize=(9, 5.6), dpi=150, facecolor=BASE)
    canvas = FigureCanvasAgg(fig)
    fig.figimage(header.img, 0, 840 - header.img.height, origin="upper")
    ax = fig.add_axes((0.21, 0.134, 0.738, 0.478), facecolor=BASE)
    ax.set_axisbelow(True)
    font = FontProperties(fname=str(ASSETS / "GolosText.ttf"), size=15)

    def label(x: float, y: float, text: str, color: str, align: str = "left") -> None:
        fig.text(x, y, text, fontproperties=font, color=color, ha=align, va="center")

    def rub(n: float, _pos=None):
        return f"{round(n):,}".replace(",", " ") + " ₽"

    latest = now_price if now_price is not None else prices[-1]
    label(0.04, 0.608, "Сейчас " + rub(latest), CREAM)
    if median is not None:
        label(0.957, 0.608, "Обычно " + rub(median), PEACH, "right")
        ax.axhline(median, color=PEACH, linestyle=(0, (5, 5)), linewidth=1.6)
    ax.plot(times, prices, color=CREAM, linewidth=2.7, solid_capstyle="round", zorder=3)
    if len(prices) < 32:
        ax.scatter(times, prices, color=INK, s=35, edgecolors=CREAM, linewidths=1.8, zorder=4)
    ax.scatter([times[-1]], [latest], color=CREAM, s=105, zorder=5)
    ax.margins(x=0.04, y=0.21)
    ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=3, integer=True, min_n_ticks=2))
    ax.yaxis.set_major_formatter(ticker.FuncFormatter(rub))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=2, maxticks=5, tz=timezone.utc))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M" if hours < 24 else "%d.%m", tz=timezone.utc))
    ax.tick_params(axis="both", length=0, pad=9, colors=MIST)
    for tick in ax.get_xticklabels() + ax.get_yticklabels():
        tick.set_fontproperties(font)
        tick.set_fontsize(12.5)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.yaxis.grid(True, linestyle=(0, (3, 5)), color=STEEL)
    ax.axhline(y=ax.get_ylim()[0], color=ICE, linewidth=0.5)
    output = io.BytesIO()
    canvas.print_png(output)
    return output.getvalue()
