FROM ubuntu:26.04

# 华为云镜像加速 Ubuntu apt（26.04 使用 deb822 格式的 ubuntu.sources）
RUN sed -i -e 's@//archive.ubuntu.com@//mirrors.huaweicloud.com@g' \
           -e 's@//security.ubuntu.com@//mirrors.huaweicloud.com@g' \
           /etc/apt/sources.list.d/ubuntu.sources

# 默认安装 GitHub 上最新 xmake；可用 --build-arg XMAKE_VERSION=v3.1.3 固定版本
ARG XMAKE_VERSION=latest

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    XMAKE_ROOT=y

# C/C++ 工具链、构建系统、静态分析/调试工具与常用 CLI
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      build-essential gcc g++ make cmake ninja-build pkg-config \
      autoconf automake libtool libtool-bin bison flex patch \
      clang clang-format clang-tidy clangd lld lldb llvm \
      libc++-dev libc++abi-dev \
      gdb valgrind strace ltrace ccache mold \
      doxygen graphviz gcovr lcov \
      git git-lfs openssh-client curl wget ca-certificates gnupg \
      unzip zip xz-utils tar \
      vim hx fish tmux tree jq less file man-db htop procps sudo \
      python3 python3-pip python3-setuptools python3-wheel \
      libreadline-dev && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# 安装最新 xmake（官方 .run 是源码包：解包后编译安装到 /usr/local）
RUN set -eux; \
    version="${XMAKE_VERSION}"; \
    if [ "$version" = "latest" ]; then \
      version="$(git ls-remote --tags --refs https://github.com/xmake-io/xmake.git \
        | sed 's#.*refs/tags/##' | sort -V | tail -n1)"; \
    fi; \
    curl -fsSL --retry 3 --retry-all-errors \
      "https://github.com/xmake-io/xmake/releases/download/${version}/xmake-${version}.gz.run" \
      -o /tmp/xmake.run; \
    mkdir -p /tmp/xmake-src; \
    sh /tmp/xmake.run --noexec --quiet --target /tmp/xmake-src; \
    cd /tmp/xmake-src; \
    ./configure; \
    make -j"$(nproc)"; \
    make install PREFIX=/usr/local; \
    cd /; \
    rm -rf /tmp/xmake-src /tmp/xmake.run; \
    xmake --version

WORKDIR /workspace

CMD ["/bin/bash"]
