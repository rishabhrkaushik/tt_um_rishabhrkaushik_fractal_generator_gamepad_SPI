#!/usr/bin/env python3
"""Show the Mandelbrot frames recorded by test_stream.py, one at a time.

    python test/test_stream/view_frames.py [mandelbrot_frames.npz]
    python test/test_stream/view_frames.py --save [DIR]   # PNGs, no window
    python test/test_stream/view_frames.py --save -n 6    # frame_6.png, ...

Space shows the next frame (wrapping to the first after the last); q closes.
--save writes frame_1.png, frame_2.png, ... (default: next to the .npz file)
without opening a window, for when no working display is available; open them
in the editor. -n N starts the numbering at frame_N.png instead.
Each pixel is the uo_out value the RTL produced: the escape iteration, or 0 for
points that never escape (drawn black).
"""

import argparse
import os

import matplotlib
import numpy as np
from matplotlib.colors import (BoundaryNorm, LinearSegmentedColormap,
                               ListedColormap)

# Escape iterations of files that do not record it (the chip's value).
DEFAULT_MAX_ITERATION = 16

# Single-hue blue ramp, dark to light: points that escape at once are dark and
# points near the set boundary are light. Interior points (0) are black.
BLUE_RAMP = ["#0d366b", "#104281", "#184f95", "#1c5cab", "#256abf", "#2a78d6",
             "#3987e5", "#5598e7", "#6da7ec", "#86b6ef", "#9ec5f4", "#b7d3f6",
             "#cde2fb"]


def make_colormap(max_iteration):
    """Colour for each uo_out value 0..max_iteration."""
    # Interpolated, so every iteration count gets its own shade.
    ramp = LinearSegmentedColormap.from_list("blue", BLUE_RAMP)
    colours = ["#000000"] + [ramp(i / max(max_iteration - 1, 1))
                             for i in range(max_iteration)]
    cmap = ListedColormap(colours)
    norm = BoundaryNorm(np.arange(-0.5, max_iteration + 1.5), cmap.N)
    return cmap, norm


def main():
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "mandelbrot_frames.npz")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", nargs="?", default=default)
    parser.add_argument("--save", nargs="?", const="", metavar="DIR",
                        help="write one PNG per frame instead of showing a "
                             "window (default DIR: next to the .npz file)")
    parser.add_argument("-n", type=int, default=1, metavar="N",
                        help="with --save, name the first PNG frame_N.png "
                             "(default 1)")
    args = parser.parse_args()
    if args.save is not None:
        matplotlib.use("Agg")  # No display needed.
    import matplotlib.pyplot as plt  # After the backend is chosen.

    data = np.load(args.file)
    frames, centres = data["frames"], data["centres"]
    count, height, width = frames.shape
    # Older files hold one step for all frames and no labels.
    steps = (data["steps"] if "steps" in data
             else np.full(count, float(data["step"])))
    labels = data["labels"] if "labels" in data else [""] * count
    # Escape iterations of each frame; older files hold one value or none.
    if "max_iterations" in data:
        max_iterations = [int(n) for n in data["max_iterations"]]
    elif "max_iteration" in data:
        max_iterations = [int(data["max_iteration"])] * count
    else:
        max_iterations = [DEFAULT_MAX_ITERATION] * count

    def extent(index):
        """Complex-plane bounds of a frame, matching the RTL scan.

        Pixel (row, col) is at cx + (col - width/2) * step and
        cy + (row - height/2) * step; each pixel is drawn centred on it.
        """
        cx, cy = centres[index]
        step = steps[index]
        x0 = cx - (width // 2 + 0.5) * step
        y0 = cy - (height // 2 + 0.5) * step
        return [x0, x0 + width * step, y0, y0 + height * step]

    def colour_ticks(max_iteration):
        """0 (inside), then quarters up to max_iteration, plus 1 when it does
        not crowd "inside" (0, 1, 4, 8, 12, 16 for 16 iterations)."""
        ticks = {0} | {round(max_iteration * k / 4) for k in range(1, 5)}
        if max_iteration <= 16:
            ticks.add(1)
        return sorted(ticks)

    cmap, norm = make_colormap(max_iterations[0])
    fig, ax = plt.subplots(figsize=(10, 6.6))
    fig.canvas.manager.set_window_title("Mandelbrot RTL frames")
    window = getattr(fig.canvas.manager, "window", None)
    if hasattr(window, "wm_geometry"):
        # Tk: open near the top-left of the primary monitor. On a multi-monitor
        # WSLg desktop the default placement can land on another monitor where
        # the window cannot be focused.
        window.wm_geometry("+100+100")
    # Row 0 is the lowest imaginary value, so the origin is at the bottom.
    image = ax.imshow(frames[0], cmap=cmap, norm=norm, origin="lower",
                      extent=extent(0), interpolation="nearest")
    ax.set_xlabel("Re(c)")
    ax.set_ylabel("Im(c)")
    bar = fig.colorbar(image, ax=ax, shrink=0.8)
    bar.set_label("Escape iteration (uo_out)")
    # Key hint for the window only; saved PNGs leave it out.
    fig.text(0.5, 0.01, "Space: next frame    q: quit", ha="center",
             color="#666666", visible=args.save is None)

    current = [0]

    def show(index):
        current[0] = index
        image.set_data(frames[index])
        image.set_extent(extent(index))
        # The colour scale follows this frame's escape iterations.
        cmap, norm = make_colormap(max_iterations[index])
        image.set_cmap(cmap)
        image.set_norm(norm)
        bar.update_normal(image)
        ticks = colour_ticks(max_iterations[index])
        bar.set_ticks(ticks, labels=["inside"] + [str(t) for t in ticks[1:]])
        bar.minorticks_off()
        cx, cy = centres[index]
        escaped = np.count_nonzero(frames[index])
        label = f" ({labels[index]})" if labels[index] else ""
        ax.set_title(f"Frame {index + 1} of {count}{label}    centre "
                     f"{cx:+.4f} {cy:+.4f}i    step {steps[index]:.6f}\n"
                     f"{escaped} of {width * height} escape within "
                     f"{max_iterations[index]} iterations")
        fig.canvas.draw_idle()

    def on_key(event):
        if event.key == " ":
            show((current[0] + 1) % count)

    if args.save is not None:
        out_dir = args.save or os.path.dirname(os.path.abspath(args.file))
        os.makedirs(out_dir, exist_ok=True)
        for index in range(count):
            show(index)
            path = os.path.join(out_dir, f"frame_{index + args.n}.png")
            fig.savefig(path, dpi=100)
            print(path)
        return

    fig.canvas.mpl_connect("key_press_event", on_key)
    show(0)
    plt.show()


if __name__ == "__main__":
    main()
