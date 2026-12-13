"""A sequence of drawn figures written as ONE animated GIF -- the frame-sequence counterpart of ``save``.

A FRAME IS A WHOLE FIGURE, drawn by the producer on its own canvas exactly as a still is: the time
step, the shared color scale and the layout are the producer's, and this module only writes the
sequence. Each figure is written through its renderer's own :meth:`~lab_commons.viz.Figure.save`,
so the pixels are the ones a still of that frame would have, and the GIF is their concatenation.

THE RENDERER DECIDES WHETHER A FRAME EXISTS, by the path its ``save`` answers:

* ``None`` -- a renderer that draws nothing (:class:`~lab_commons.viz.NullRenderer`): no frame, so no
  file, and ``None`` back, the same answer ``save`` gives;
* a ``.png`` -- a raster frame;
* any other suffix -- a page renderer (one that writes ``.html``) has no raster frame to give, and the
  call is REFUSED by name rather than writing a GIF of nothing.

EVERY FRAME HAS FRAME 0'S PIXEL SIZE: a GIF has one canvas, and a frame of another size would be cropped
or padded silently, so it is refused by name (draw every frame on the same canvas size). GIF times a frame in
10 ms ticks: *frame_seconds* below one tick is refused, and any other time is written to the nearest tick.

The encoder is Pillow, which matplotlib (the ``viz-mpl`` extra) requires: the raster renderer is the one that can
feed it.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from lab_commons.temp import TEMP_PREFIX

if TYPE_CHECKING:
    from lab_commons.viz import Figure

__all__ = ['animate']

#: GIF's frame-time unit: one tick, 10 ms (the format stores a delay in hundredths of a second).
_TICK_SECONDS = 0.01


def animate(figures: Sequence[Figure], path: Path | str, *, frame_seconds: float) -> Path | None:
    """Write *figures*, in order, as one looping GIF at *path*, each shown for *frame_seconds*.

    Returns the path written, or ``None`` when the renderer draws nothing (no frame, no file).

    Raises:
        ValueError: no figures; a *frame_seconds* that is not a finite time of at least one 10 ms GIF tick;
            a figure whose renderer writes a page rather than a raster frame (naming the suffix it wrote);
            a frame whose pixel size differs from frame 0's (naming both sizes).

    """
    if not figures:
        msg = 'animate: no figures to write -- pass the frames in time order'
        raise ValueError(msg)
    if not (_TICK_SECONDS <= frame_seconds < float('inf')):
        msg = (
            f'animate: frame_seconds = {frame_seconds!r} is not a finite time of at least {_TICK_SECONDS} s -- '
            'GIF times a frame in 10 ms ticks, so a shorter frame would be written as 0; pass 0.01 s or more'
        )
        raise ValueError(msg)
    target = Path(path)
    with TemporaryDirectory(prefix=TEMP_PREFIX) as scratch:
        written = [figure.save(Path(scratch) / f'{index}.png') for index, figure in enumerate(figures)]
        if all(frame is None for frame in written):
            return None
        for index, frame in enumerate(written):
            if frame is None or frame.suffix.lower() != '.png':
                wrote = 'nothing' if frame is None else frame.suffix
                msg = (
                    f'animate: figure {index} writes {wrote}, not a raster frame -- draw the frames with a raster '
                    'renderer (lab_commons.viz.mpl.MplRenderer, the viz-mpl extra)'
                )
                raise ValueError(msg)
        from PIL import Image  # noqa: PLC0415 -- the viz-mpl extra's encoder, needed only once a raster frame exists

        frames = [Image.open(frame).convert('RGB') for frame in written if frame is not None]
        for index, frame in enumerate(frames[1:], start=1):
            if frame.size != frames[0].size:
                sizes = f'{frame.size[0]}x{frame.size[1]} px, frame 0 is {frames[0].size[0]}x{frames[0].size[1]} px'
                for each in frames:
                    each.close()
                msg = f'animate: figure {index} is {sizes} -- draw every frame on the same canvas size'
                raise ValueError(msg)
        target.parent.mkdir(parents=True, exist_ok=True)
        first, *rest = frames
        first.save(target, save_all=True, append_images=rest, duration=round(frame_seconds * 1000), loop=0)
        for frame in frames:
            frame.close()
    return target
