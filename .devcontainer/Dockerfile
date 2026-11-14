ARG VARIANT=ubuntu-24.04
FROM mcr.microsoft.com/vscode/devcontainers/base:${VARIANT}

ENV DEBIAN_FRONTEND=noninteractive
ENV PDK_ROOT=/home/vscode/ttsetup/pdk
ENV PDK=sky130A

RUN apt update
RUN apt install -y iverilog gtkwave python3 python3-pip python3-venv python3-tk python-is-python3 libcairo2 verilator libpng-dev libqhull-dev \
    xvfb x11vnc novnc websockify openbox xterm x11-utils libgl1-mesa-dri mesa-vulkan-drivers libxkbcommon-x11-0 unzip

# Native Surfer runs in the container's virtual desktop, independently of VS Code WebGL.
RUN test "$(uname -m)" = x86_64 && \
    curl -fsSL 'https://gitlab.com/api/v4/projects/42073614/packages/generic/surfer/v0.7.0/surfer_linux_v0.7.0.zip' -o /tmp/surfer.zip && \
    echo 'bfaa83a4b73e50ca3a4fd19d515b3beef34e781fa55765865bbcce696a183a4d  /tmp/surfer.zip' | sha256sum -c - && \
    unzip -p /tmp/surfer.zip surfer > /usr/local/bin/surfer && \
    chmod 755 /usr/local/bin/surfer && rm /tmp/surfer.zip

# Clone tt-support-tools
RUN mkdir -p /ttsetup
RUN git clone https://github.com/TinyTapeout/tt-support-tools /ttsetup/tt-support-tools

COPY test/requirements.txt /ttsetup/test_requirements.txt
COPY .devcontainer/copy_tt_support_tools.sh /ttsetup

RUN python -m venv /ttsetup/venv
RUN /ttsetup/venv/bin/pip install -r /ttsetup/test_requirements.txt -r /ttsetup/tt-support-tools/requirements.txt

# Install verible (for formatting)
RUN umask 022 && \
    curl -L https://github.com/chipsalliance/verible/releases/download/v0.0-4023-gc1271a00/verible-v0.0-4023-gc1271a00-linux-static-x86_64.tar.gz | \
    tar zxf - -C /usr/local --strip-components=1 && \
    chmod 755 /usr/local/bin

# Install LibreLane
RUN /ttsetup/venv/bin/pip install librelane==3.0.14
