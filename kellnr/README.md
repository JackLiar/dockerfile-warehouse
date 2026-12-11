# Kellnr 离线 crates.io 缓存 + 私有 crate registry

用 [Kellnr](https://kellnr.io/) 单实例同时提供：

- crates.io 的 pull-through cache（只缓存实际用到的 crate）
- 私有 crate registry（`cargo publish` 原生支持）

面向**没有互联网的物理隔离环境**。每日在联网中转机上预热缓存，然后通过移动介质把
Kellnr 的 crates.io 缓存同步到内网。

本目录替代原来的 `meuse/` 方案。`meuse/` 目录保留作历史记录，不再维护。

---

## 设计

```text
联网中转机                                物理隔离内网
┌────────────────────────────┐            ┌────────────────────────────┐
│ kellnr-staging :18000      │            │ kellnr :8000               │
│  - 回源 crates.io           │  移动介质   │  - 只服务已缓存的 crate      │
│  - 只缓存 Cargo.lock 里的   │ ─────────► │  - 私有 crate registry      │
│    依赖                     │  每日增量   │  - 用户 / token / 私有数据   │
└────────────────────────────┘            └────────────────────────────┘
```

同步只触碰 Kellnr 的 crates.io 缓存部分：

```text
替换    cratesio_crate / cratesio_index / cratesio_meta 三张表
替换    data/cratesio/ 下的 .crate 文件
不动    user / auth_token / krate / crate_index / crate_meta
不动    data/crates/ 下的私有 crate
```

这样内网只需要**一个 Kellnr 实例、一个 SQLite、一个端口**。私有数据和 crates.io
缓存虽然在同一个 `db.sqlite` 里，但同步脚本只合并缓存表，不会覆盖私有数据。

---

## 一、内网部署

```bash
cp .env.example .env
# 编辑 .env：KELLNR_HOSTNAME、KELLNR_ADMIN_PWD、KELLNR_ADMIN_TOKEN
```

`KELLNR_HOSTNAME` 必须是客户端实际访问的 IP 或内网 DNS 名，不能写 `127.0.0.1`
（除非只在本机使用）。端口通过 `KELLNR_PORT` 修改。

启动：

```bash
docker compose up -d
```

首次启动后：

- Web UI: `http://<KELLNR_HOSTNAME>:<KELLNR_PORT>`
- 私有 registry index: `http://<KELLNR_HOSTNAME>:<KELLNR_PORT>/api/v1/crates/`
- crates.io 缓存 index: `http://<KELLNR_HOSTNAME>:<KELLNR_PORT>/api/v1/cratesio/`

匿名拉取已经通过 `KELLNR_REGISTRY__AUTH_REQUIRED=false` 打开。发布私有 crate
仍然需要 token。

### 镜像与 rustdoc

内网实例使用完整镜像：

```yaml
image: ghcr.io/kellnr/kellnr:7.5.0
```

它内置 Rust 工具链，可以自动为发布到私有 registry 的 crate 构建 rustdoc。
`KELLNR_DOCS__ENABLED=true` 时，Kellnr 会执行 crate 的 build script 和 proc macro，
因此这也意味着发布者可以在 Kellnr 主机上执行代码，安全上需要接受这个前提。

`cargo-config.toml` 会挂载到容器的 `/home/kellnr/.cargo/config.toml`，让 docs 构建
使用本机 Kellnr 缓存解析依赖，而不是直连 crates.io。离线环境下，私有 crate 的
依赖必须已经通过 `kellnr.py seed` 预热进缓存，否则 docs 构建会失败。

中转机上的 `kellnr-staging` 仍然使用 `kellnr-minimal`，它不需要构建文档。

如果 docs 构建报依赖下载失败，先确认：

1. 依赖已经在 Kellnr 的 crates.io 缓存里；
2. 容器内部能访问 `KELLNR_ORIGIN__HOSTNAME:8000`，因为 index 的 `config.json`
   会用这个地址生成下载 URL。

---

## 二、联网中转机

中转机需要能访问 crates.io，并安装 Docker、Python 3.7+、cargo。

```bash
cp .env.example .env
# 编辑 .env：STAGING_HOSTNAME、STAGING_PORT、STAGING_DATA_DIR
# 如果 staging 就在本机，STAGING_HOSTNAME 保持 127.0.0.1 即可

docker compose -f docker-compose.staging.yml up -d
```

### 预热依赖

`kellnr.py seed` 会使用独立的 `CARGO_HOME`（默认 `./.seed-cargo-home`），把所有请求指向 staging Kellnr。Kellnr 在
回源 crates.io 的同时完成缓存。

```bash
./kellnr.py seed /path/to/service-a/Cargo.toml /path/to/service-b/Cargo.toml
```

需要交叉编译时：

```bash
./kellnr.py seed \
  --target x86_64-unknown-linux-gnu \
  --target aarch64-unknown-linux-gnu \
  /path/to/service-a/Cargo.toml
```

要求每个项目都有 `Cargo.lock`，脚本使用 `cargo fetch --locked`。

staging 会周期性刷新已缓存 crate 的 index。刚发布的新版本如果没有立刻出现，等下一次
后台刷新后再执行一次 `kellnr.py seed`。

### 导出缓存包

全量导出：

```bash
./kellnr.py export /mnt/usb/kellnr-cache-full.tar.gz
```

增量导出，只包含指定时间之后**新拿到的 `.crate` 文件**对应的 crate：

```bash
./kellnr.py export --since "2026-12-10 00:00:00" \
  /mnt/usb/kellnr-cache-delta.tar.gz
```

`--since` 的语义：

- 扫描 `<STAGING_DATA_DIR>/cratesio/*.crate` 的 **mtime**，不是上游 index 的 `last_updated`。
- 对命中的 crate，导出完整的 sparse index 条目（该 crate 的所有版本）和对应的 `.crate` 文件。
- 默认只带 `mtime >= since` 的新文件；加 `--full-crate-files` 会带上该 crate 的所有已缓存文件。
- 没有新 crate 时不会生成空包，也不会停 staging。
- `--dry-run` 只预览会选中多少 crate 和文件。
- 支持的时间格式：`YYYY-MM-DD`、`YYYY-MM-DD HH:MM:SS`、
  `YYYY-MM-DDTHH:MM:SS`，可附加 `Z` 或 `+HH:MM`。
- 不带时区的 `--since` 按**本机时区**解释；要使用 UTC，加 `Z` 或 `+00:00`。
- `manifest.json` 同时记录 `since_input`（原始输入）和 `since`（UTC）。

常用命令：

```bash
# 预览
./kellnr.py export --since 2026-12-10 --dry-run

# 带时区
./kellnr.py export --since "2026-12-10T08:00:00+08:00" /mnt/usb/kellnr-cache-delta.tar.gz

# 目标是一个目录时，自动生成带时间戳的文件
./kellnr.py export --since 2026-12-10 /mnt/usb/
```

默认输出路径是 `.env` 里的 `EXPORT_DIR`，默认 `./transfer/kellnr-cache.tar.gz`。

产物：

```text
kellnr-cache.tar.gz
kellnr-cache.tar.gz.sha256
```

归档内容：

```text
kellnr-cache.tar.gz
├── manifest.json
├── db.sqlite     # 只含 cratesio_* 三张表和 seaql_migrations
└── cratesio/     # 选中的 .crate 文件
```

`db.sqlite` 不包含用户、token 或私有 crate 数据。导出时会短暂停止 staging，
完成数据库快照和文件复制后立即启动；压缩在启动之后进行，不占用停机时间。

把 `.tar.gz` 和 `.sha256` 一起拷贝到内网即可。

---

## 三、内网每日同步

```bash
./kellnr.py import /mnt/usb/kellnr-cache-delta.tar.gz
```

或先设置 `.env`：

```ini
STAGING_DIR=/mnt/usb/kellnr-cache-delta.tar.gz
```

然后：

```bash
./kellnr.py import
```

`import` 会自动读取归档里的 `manifest.json`：

- `mode=full`：整表替换三张缓存表。
- `mode=delta`：只替换归档里出现的 crate，其他 crate 保持不动。

脚本会：

1. 校验 `.sha256`（如果旁边存在）
2. 安全解压 `.tar.gz` 到临时目录
3. 校验两边 Kellnr schema 版本和表结构
4. 停止内网 Kellnr
5. 备份内网 `data/db.sqlite`
6. 增量拷贝 `cratesio/` 文件
7. 在一个 SQLite 事务里执行 full 或 delta 合并
8. 外键检查 + `PRAGMA integrity_check`
9. 启动 Kellnr，清理临时目录

失败时会自动把旧服务拉起来；数据库修改在事务中，失败会回滚。
增量包可以重复导入，结果幂等。

`check` 也可以直接校验归档：

```bash
./kellnr.py check /mnt/usb/kellnr-cache-delta.tar.gz
```

`import` / `check` 也接受解压后的目录（目录里需要有 `db.sqlite`、`cratesio/`；
有 `manifest.json` 时会按其中的 full/delta 模式处理）。

### 定时执行

确认脚本可以手动成功后，可以用 cron 或 systemd timer 每天执行。例如内网：

```cron
0 3 * * * cd /opt/kellnr && ./kellnr.py import /mnt/usb/kellnr-cache-delta.tar.gz >> /var/log/kellnr-sync.log 2>&1
```

中转机：

```cron
0 1 * * * cd /opt/kellnr && ./kellnr.py seed /srv/repos/service-a/Cargo.toml && ./kellnr.py export --since 2026-12-10 /mnt/usb/kellnr-cache-delta.tar.gz >> /var/log/kellnr-export.log 2>&1
```

上面的 `--since 2026-12-10` 只是示例。实际使用时换成上次导出时间，并建议往前多留一点
重叠区间；增量导入是幂等的，重复覆盖不会有问题。

### 验证缓存完整性

内网找一台机器，用一个空的 `CARGO_HOME` 跑一次：

```bash
export CARGO_HOME=/tmp/verify-cargo
rm -rf "$CARGO_HOME"
mkdir -p "$CARGO_HOME"

cat > "$CARGO_HOME/config.toml" <<'EOF'
[source.crates-io]
replace-with = "kellnr-cache"

[source.kellnr-cache]
registry = "sparse+http://192.168.50.10:8000/api/v1/cratesio/"
EOF

cargo fetch --locked --manifest-path /path/to/service-a/Cargo.toml
```

能成功就说明该项目的依赖已经完整进入内网缓存。

---

## 四、客户端配置

### crates.io 走 Kellnr 缓存

`~/.cargo/config.toml` 或项目里的 `.cargo/config.toml`：

```toml
[source.crates-io]
replace-with = "kellnr-cache"

[source.kellnr-cache]
registry = "sparse+http://192.168.50.10:8000/api/v1/cratesio/"
```

项目 `Cargo.toml` 不需要改。

### 私有 registry

```toml
[registries.kellnr]
index = "sparse+http://192.168.50.10:8000/api/v1/crates/"
credential-provider = ["cargo:token"]
```

匿名拉取不需要 token。发布前登录：

```bash
cargo login --registry kellnr
```

CI 里建议用环境变量：

```bash
export CARGO_REGISTRIES_KELLNR_TOKEN="..."
```

私有依赖：

```toml
[dependencies]
my-internal-lib = { version = "1.2.0", registry = "kellnr" }
```

发布：

```toml
[package]
publish = ["kellnr"]
```

```bash
cargo publish --registry kellnr
```

---

## 五、Git 依赖（例如 `gtp-rs`）

Kellnr 的 crates.io 代理只处理 **registry** 依赖：

- `crates.io` / sparse index / `.crate` 文件会进入 Kellnr 缓存
- `git = "https://..."` 依赖由 Cargo 自己通过 git 拉取，存放在 `$CARGO_HOME/git/`，**不会进入 Kellnr**

所以像 alchemy 里的：

```text
gtp-rs   = git+https://github.com/ErvinsK/gtp-rs.git
rust-dpdk = git+https://github.com/jackliar/rust-dpdk.git
```

`kellnr.py seed` 能把它们的 registry 依赖预热进 Kellnr，但 git 仓库本身不会进缓存包。
内网离线构建时需要单独处理。

### 方案 A：`cargo vendor`（推荐）

在联网中转机上，进入项目目录：

```bash
cd ~/codes/rust/alchemy
cargo vendor --locked vendor > /tmp/alchemy-vendor-config.toml
```

`vendor/` 会包含 **registry 和 git** 的所有依赖。把 `vendor/` 一起带到内网。

内网项目的 `.cargo/config.toml` 有两种用法：

**A1. 只用 vendor（最简单）**

直接使用 `/tmp/alchemy-vendor-config.toml` 里的内容，整个项目不再走 Kellnr。

**A2. registry 走 Kellnr，git 走 vendor**

保留 Kellnr 的 crates.io 替换，只把生成的 `[source."git+..."]` 段加入配置：

```toml
[source.crates-io]
replace-with = "kellnr-cache"

[source.kellnr-cache]
registry = "sparse+http://192.168.50.10:8000/api/v1/cratesio/"

# 从 /tmp/alchemy-vendor-config.toml 复制这些段
[source."git+https://github.com/ErvinsK/gtp-rs.git"]
replace-with = "vendored-sources"

[source."git+https://github.com/jackliar/rust-dpdk.git"]
replace-with = "vendored-sources"

[source.vendored-sources]
directory = "vendor"
```

这样 registry crate 仍然由 Kellnr 提供，git crate 由 `vendor/` 提供。

注意：

- `cargo vendor` 会按 `Cargo.lock` 里的精确 rev 打包；更新 git 依赖后需要重新 vendor。
- `vendor/` 可能比较大，但只在项目内使用，不影响其他项目。
- 如果 git 仓库带 submodule，确认 `cargo vendor` 是否包含所需内容；必要时改为内网 Git 镜像。

### 方案 B：内网 Git 镜像 + `[patch]`

把 `gtp-rs`、`rust-dpdk` 镜像到内网 GitLab/Gitea，然后在 alchemy 的 workspace
`Cargo.toml` 里加：

```toml
[patch."https://github.com/ErvinsK/gtp-rs.git"]
gtp-rs = { git = "http://git.internal/rust/gtp-rs.git", rev = "5f234e743832805996af706c03bdc625dfebf790" }

[patch."https://github.com/jackliar/rust-dpdk.git"]
rust-dpdk = { git = "http://git.internal/rust/rust-dpdk.git", rev = "e94108d3da84bd2251d87a4d0a859bc39fc8c2c2" }
```

这种方式不增加 vendor 目录，但需要维护内网镜像和 rev。

---

## 六、从 meuse 迁移

meuse 的 Git index 和数据库不能直接导入 Kellnr。迁移步骤：

1. 启动内网 Kellnr，确认匿名拉取和 Web UI 正常。
2. 把私有 crate 从源码重新发布到 `kellnr` registry：
   ```bash
   cargo publish --registry kellnr
   ```
   如果只有 `.crate` 文件，可以解包后进入源码目录重新发布。
3. 用 `kellnr.py seed` 在中转机预热这些私有 crate 依赖的 crates.io 包。
4. 客户端切换到 Kellnr 的 source replacement。
5. 验证 `cargo build --locked`、`cargo publish --registry kellnr`。
6. 停掉 meuse 和它的 PostgreSQL，保留备份。

公开 crate 不需要从 meuse 迁移，但仍需在中转机预热后同步进内网缓存；内网不会自动回源。

---

## 七、限制与注意事项

- **不是全量镜像**。只有通过 `kellnr.py seed` / `cargo fetch` 请求过的 crate 会进缓存。
  内网新增依赖时，需要把新的 `Cargo.lock` 放到中转机重新预热、导出、导入。
- **Kellnr 版本必须一致**。同步脚本依赖内部表结构；升级时先把 staging 和内网
  都升级到同一版本，再执行同步。脚本会校验迁移版本和表结构，不一致会拒绝执行。
- **同步时内网 Kellnr 会短暂停机**。SQLite 不适合在服务运行时替换表。
- **全量导入和增量导入语义不同**。`full` 会整表替换，内网独有但 bundle 没有的
  缓存条目会被删除；`delta` 只替换 bundle 里出现的 crate，其他 crate 保持不变。
  不要随意清空 `STAGING_DATA_DIR`。
- **`--since` 按 `.crate` 文件的 mtime 选择**，不是按上游 index 的 `last_updated`。
  第一次建议先做一次全量 baseline。增量包默认只带新文件；旧版本文件依赖目标端已有，
  需要更强保证时加 `--full-crate-files`。
- **没有新文件时不会生成空包**。脚本会打印提示并返回 0。
- **归档会自动生成 `.sha256`**。`import` / `check` 如果发现 sidecar 会自动校验。
- **crate 删除不会传播**。目标端会继续保留被删除的 crate；yank 会随完整 index 条目传播。
- **mtime 依赖本地文件系统**。如果 staging 数据用普通 `cp` 搬运，mtime 会变成复制时间，
  可能多选但不会漏；S3/GCS 后端不适用这种方式。
- **旧 crate 文件不会删除**。文件同步是增量添加，避免失败时破坏旧库。陈旧文件
  只占空间，不影响功能。
- **缓存下载计数会被 bundle 覆盖**。全量覆盖全部缓存计数，增量只覆盖选中的 crate；
  私有 crate 的计数不受影响。
- **备份文件会累积**。每次导入会在 `data/` 下生成 `db.sqlite.bak.<时间戳>`，确认同步稳定后按需清理旧的备份。
- **Git 依赖和构建时下载**。`git = "..."` 依赖、部分 `*-sys` crate 的 build
  script 下载不在 crate 镜像范围内，见第五节；build script 下载的原生库需要单独
  预置到基础镜像。
- **`cargo install` 工具**。建议在中转机预编译好二进制带进内网；如果必须内网
  安装，需要为工具维护 seed lock。
- **rustdoc 构建**。完整镜像会执行 crate 的 build script / proc macro；依赖必须
  已经在缓存里，否则离线构建失败。大型 crate 的文档构建会占用较多 CPU 和内存。
- **匿名拉取意味着内网任何人都能拉私有 crate**。这是当前配置的预期行为；如果
  后续要收紧，把 `KELLNR_REGISTRY__AUTH_REQUIRED` 改为 `true` 并分发 token。

---

## 八、文件说明

```text
kellnr/
  docker-compose.yml           # 内网单实例（完整镜像，支持 rustdoc）
  docker-compose.staging.yml   # 联网中转机缓存实例（minimal 镜像）
  cargo-config.toml            # docs 构建使用的内部 cargo 配置
  .env.example                 # 环境变量模板
  kellnr.py                    # seed / export / import / check / status
  README.md
```

```bash
./kellnr.py seed   /path/to/Cargo.toml   # 中转机：预热缓存
./kellnr.py export /mnt/usb/kellnr-cache-full.tar.gz  # 中转机：全量导出
./kellnr.py export --since 2026-12-10 /mnt/usb/kellnr-cache-delta.tar.gz  # 增量导出
./kellnr.py import /mnt/usb/kellnr-cache-delta.tar.gz # 内网：合并
./kellnr.py check  /mnt/usb/kellnr-cache-delta.tar.gz # 只校验
./kellnr.py status                        # 查看容器和缓存状态
```

`kellnr.py import` 和 `kellnr.py export` 需要：

- Docker + Docker Compose v2
- Python 3.7+
- `rsync`（推荐；没有时 Python 会退化为逐文件拷贝）

`kellnr.py seed` 需要 cargo；建议中转机安装与内网一致的 Rust 工具链。
