#!/usr/bin/env bash
set -euo pipefail

display=:99
vnc_port=5901
web_port=6080
pids=()

cleanup() {
  trap - EXIT INT TERM
  for pid in "${pids[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -e /tmp/.X99-lock || -S /tmp/.X11-unix/X99 ]]; then
  echo "Display $display is already in use; stop its owner before starting the desktop." >&2
  exit 1
fi

export DISPLAY="$display"
unset WAYLAND_DISPLAY
export GDK_BACKEND=x11
export LIBGL_ALWAYS_SOFTWARE=1
export WGPU_BACKEND=gl
Xvfb "$display" -screen 0 "${SCREEN_SIZE:-1920x1080}x24" -nolisten tcp -ac &
pids+=("$!")

ready=false
for ((i = 0; i < 50; i++)); do
  if xdpyinfo -display "$display" >/dev/null 2>&1; then
    ready=true
    break
  fi
  if ! kill -0 "${pids[0]}" 2>/dev/null; then
    echo "Xvfb failed to start." >&2
    exit 1
  fi
  sleep 0.1
done
if [[ "$ready" != true ]]; then
  echo "Timed out waiting for Xvfb." >&2
  exit 1
fi

openbox &
pids+=("$!")
xterm -title "Waveform desktop" -maximized -fa Monospace -fs 12 \
  -xrm 'XTerm*selectToClipboard: true' \
  -xrm 'XTerm*VT100.translations: #override\n Ctrl Shift <Key>C: copy-selection(CLIPBOARD)\n Ctrl Shift <Key>V: insert-selection(CLIPBOARD)' &
pids+=("$!")
x11vnc -display "$display" -localhost -rfbport "$vnc_port" -forever -shared -nopw &
pids+=("$!")
websockify --web /usr/share/novnc "127.0.0.1:$web_port" "127.0.0.1:$vnc_port" &
pids+=("$!")

ready=false
for ((i = 0; i < 50; i++)); do
  if (echo >"/dev/tcp/127.0.0.1/$web_port") 2>/dev/null &&
     (echo >"/dev/tcp/127.0.0.1/$vnc_port") 2>/dev/null; then
    ready=true
    break
  fi
  for pid in "${pids[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "A desktop component failed to start." >&2
      exit 1
    fi
  done
  sleep 0.1
done
if [[ "$ready" != true ]]; then
  echo "Timed out waiting for the desktop network services." >&2
  exit 1
fi

echo "Waveform desktop: open forwarded port $web_port in VS Code, then /vnc.html?autoconnect=true&resize=scale"
echo "In the desktop terminal, run gtkwave test/tb.fst or surfer test/tb.fst."
echo "Press Ctrl+C here to stop the desktop."
if wait -n "${pids[0]}" "${pids[1]}" "${pids[3]}" "${pids[4]}"; then
  echo "A desktop component exited; shutting down." >&2
else
  echo "A desktop component failed; shutting down." >&2
fi
exit 1
