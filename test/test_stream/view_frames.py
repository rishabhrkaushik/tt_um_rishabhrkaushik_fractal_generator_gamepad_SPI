#!/usr/bin/env python3
"""Show the Mandelbrot frames recorded by test_stream.py, one at a time.

    python test/test_stream/view_frames.py [mandelbrot_frames.npz]

Space shows the next frame (wrapping to the first after the last); q closes.
Each pixel is the uo_out value the RTL produced: the escape iteration, or 0 for
points that never escape (drawn black).
"""

import argparse
import os

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import BoundaryNorm, ListedColormap

MAX_ITERATION = 16

# Single-hue blue ramp, dark to light: points that escape at once are dark and
# points near the set boundary are light. Interior points (0) are black.
BLUE_RAMP = ["#0d366b", "#104281", "#184f95", "#1c5cab", "#256abf", "#2a78d6",
             "#3987e5", "#5598e7", "#6da7ec", "#86b6ef", "#9ec5f4", "#b7d3f6",
             "#cde2fb"]


def make_colormap():
    """Colour for each uo_out value 0..MAX_ITERATION."""
    ramp = ListedColormap(BLUE_RAMP).resampled(MAX_ITERATION)
    colours = ["#000000"] + [ramp(i) for i in range(MAX_ITERATION)]
    cmap = ListedColormap(colours)
    norm = BoundaryNorm(np.arange(-0.5, MAX_ITERATION + 1.5), cmap.N)
    return cmap, norm


def main():
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "mandelbrot_frames.npz")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", nargs="?", default=default)
    args = parser.parse_args()

    data = np.load(args.file)
    frames, centres, step = data["frames"], data["centres"], float(data["step"])
    count, height, width = frames.shape

    def extent(index):
        """Complex-plane bounds of a frame, matching the RTL scan.

        Pixel (row, col) is at cx + (col - width/2) * step and
        cy + (row - height/2) * step; each pixel is drawn centred on it.
        """
        cx, cy = centres[index]
        x0 = cx - (width // 2 + 0.5) * step
        y0 = cy - (height // 2 + 0.5) * step
        return [x0, x0 + width * step, y0, y0 + height * step]

    cmap, norm = make_colormap()
    fig, ax = plt.subplots(figsize=(10, 6.6))
    fig.canvas.manager.set_window_title("Mandelbrot RTL frames")
    # Row 0 is the lowest imaginary value, so the origin is at the bottom.
    image = ax.imshow(frames[0], cmap=cmap, norm=norm, origin="lower",
                      extent=extent(0), interpolation="nearest")
    ax.set_xlabel("Re(c)")
    ax.set_ylabel("Im(c)")
    bar = fig.colorbar(image, ax=ax, ticks=[0, 1, 4, 8, 12, 16], shrink=0.8)
    bar.ax.set_yticklabels(["inside", "1", "4", "8", "12", "16"])
    bar.set_label("Escape iteration (uo_out)")
    fig.text(0.5, 0.01, "Space: next frame    q: quit", ha="center",
             color="#666666")

    current = [0]

    def show(index):
        current[0] = index
        image.set_data(frames[index])
        image.set_extent(extent(index))
        cx, cy = centres[index]
        escaped = np.count_nonzero(frames[index])
        ax.set_title(f"Frame {index + 1} of {count}    centre {cx:+.4f} "
                     f"{cy:+.4f}i    {escaped} of {width * height} escape")
        fig.canvas.draw_idle()

    def on_key(event):
        if event.key == " ":
            show((current[0] + 1) % count)

    fig.canvas.mpl_connect("key_press_event", on_key)
    show(0)
    plt.show()


if __name__ == "__main__":
    main()
