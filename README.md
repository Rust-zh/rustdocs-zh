# rustdocs-zh

Rust crate 中文文档归档仓库。共享的 units、自动翻译和人工审阅数据都在这里维护，`doctor_cli` 使用补丁版 `rustdoc` 生成静态站点，并由 GitHub Actions 自动部署到 GitHub Pages。

- **在线站点**：https://sandmeyerx.github.io/rustdocs-zh/
- **仓库**：https://github.com/SandmeyerX/rustdocs-zh
- **构建工具**：[SandmeyerX/rustdoctor](https://github.com/SandmeyerX/rustdoctor)（固定提交 `063c60f34941087f82f7a224fc9673184de2b241`）
- **补丁版 rustdoc**：`rustdoc-20261228` release（Linux CI 使用 `rustdoc-x86_64-unknown-linux-gnu-20261228.tar.xz`）
- **CI Rust 工具链**：`nightly-2026-11-20`

## 当前收录

| root | 版本 | features | 依赖策略 | 收录 crate |
|---|---|---|---|---|
| `tracing` | `0.1.44` | `attributes,std` | `all` | `tracing`、`tracing_core`、`tracing_attributes`、`pin_project_lite`、`once_cell`、`proc_macro2`、`quote`、`syn`、`unicode_ident` |
| `secrecy` | `0.10.3` | 默认（空） | `all` | `secrecy`、`zeroize` |
| `serde_json` | `1.0.154` | 默认（空） | `auto` | `serde_json` |

当前共 12 个 crate、1415 个翻译单元；三个 root 的 `version_policy` 都是固定版本，不会自动跟随 crates.io 最新版。`crates/` 下的目录名和站点路径使用下划线形式（如 `tracing_core`）。

## 目录与文件职责

```text
.
├── catalog.toml                  # 发布哪些 root、feature、依赖策略、版本策略
├── crates/
│   └── <crate>/<version>/<variant>/
│       ├── units.jsonl           # 从 rustdoc 提取的原文单元
│       ├── auto.jsonl            # 自动翻译记录（按 source_hash 增量复用）
│       └── Cargo.toml            # 归档生成的 crate 配置（如存在，保留即可）
├── manual/
│   └── <crate>.jsonl             # 人工审阅覆盖记录；跨版本/variant 共享，首次 review set 时创建
├── projects/
│   └── <root>/
│       ├── manifest.json         # root 的 crate 变体、resolved features、指纹等
│       └── Cargo.lock            # 该 root 固定的依赖版本，必须提交
├── site/                         # 生成的 Pages 站点（不提交）
├── target/                       # vendor、crate cache、rustdoc 缓存（不提交）
└── .github/workflows/
    ├── validate.yml              # PR 校验（只读、无密钥）
    ├── sync-translate.yml        # 定时更新/翻译/提交/构建/部署
    └── deploy-pages.yml          # 数据变更后重建并部署 Pages
```

必须提交的维护数据：`catalog.toml`、`projects/*/manifest.json`、`projects/*/Cargo.lock`、`crates/**/units.jsonl`、`crates/**/auto.jsonl`、`manual/**/*.jsonl` 以及 `.github/workflows/`。不要提交 `target/`、`site/`、`projects/*/translations.map.json` 和 `.translate-journal.jsonl`（`.gitignore` 已覆盖）。

## 本地准备

建议在单独的目录准备固定版本的 `doctor_cli`：

```bash
git clone https://github.com/SandmeyerX/rustdoctor.git ../rustdoctor
git -C ../rustdoctor checkout 063c60f34941087f82f7a224fc9673184de2b241
cargo build --release --locked --manifest-path ../rustdoctor/Cargo.toml -p doctor_cli
export DOCTOR="$PWD/../rustdoctor/target/release/doctor_cli"   # Windows: doctor_cli.exe
```

下载并解压 `rustdoc-20261228` 对应平台的补丁版 `rustdoc`（Windows 用 `rustdoc-x86_64-pc-windows-msvc-20261228.zip`，Linux 用 `rustdoc-x86_64-unknown-linux-gnu-20261228.tar.xz`），然后指定可执行文件：

```bash
export RUSTDOCTOR_PATCHED_RUSTDOC="/path/to/patched-rustdoc/bin/rustdoc"
```

补丁版 `rustdoc` 包内自带自包含的 `rustc`、标准库和所需运行时；`archive site build` 会自动使用同目录的 `rustc` 并设置 `RUSTC_BOOTSTRAP=1`。本地建议安装并选中与 CI 一致的 `nightly-2026-11-20` 工具链。

## 常用维护命令

以下命令在归档仓库根目录执行：

```bash
# 查看翻译状态：pending=0 表示所有 active 单元都已有 ok 译文
"$DOCTOR" archive status --archive . --json

# 检查每个 root 是否能生成无冲突的翻译 map（不写入固定 map 文件）
"$DOCTOR" archive map --archive . --root tracing --out target/maps/tracing.json --strict
"$DOCTOR" archive map --archive . --root secrecy --out target/maps/secrecy.json --strict
"$DOCTOR" archive map --archive . --root serde_json --out target/maps/serde_json.json --strict

# 本地构建站点（Pages 项目站点路径为 /rustdocs-zh/）
"$DOCTOR" archive site build --archive . --out site \
  --base-path /rustdocs-zh/ \
  --rustdoc "$RUSTDOCTOR_PATCHED_RUSTDOC"

# 独立运行严格 HTML 检查；site build 内部也会执行同样的检查
"$DOCTOR" check-html --html site --base-path /rustdocs-zh/

# 本地预览
python -m http.server 8765 --directory site
# 打开 http://127.0.0.1:8765/
```

`site build` 默认只发布 `publish = true` 的 root 和当前 active 版本；可用 `--root <root>` 预览单个 root，用 `--versions all` 或 `--versions 0.1.44,0.1.43` 构建历史版本。构建失败不会覆盖已有 `site/`；HTML 校验不通过时也不会部署。

## 更新已有文档

### 升级固定版本（当前三个 root 都使用固定版本）

```bash
# 例如将 tracing 从 0.1.44 升级到新版本；该命令会同步更新 catalog.toml 的 version_policy
"$DOCTOR" archive update --archive . --crate tracing@0.1.45

# 检查新 units 数量，并补翻新增/变化的单元
"$DOCTOR" archive status --archive . --json
"$DOCTOR" archive translate --archive . \
  --backend openai \
  --endpoint "$TRANSLATION_ENDPOINT" \
  --model "$TRANSLATION_MODEL" \
  --api-key "$OPENAI_API_KEY"
```

如果只想修改 catalog 中的 feature、`no_default_features` 或依赖策略，先编辑 `catalog.toml`，再运行：

```bash
"$DOCTOR" archive sync --archive . --force   # 必要时重新生成 rustdoc units、manifest 和 Cargo.lock
"$DOCTOR" archive translate --archive . \
  --backend openai \
  --endpoint "$TRANSLATION_ENDPOINT" \
  --model "$TRANSLATION_MODEL"
"$DOCTOR" archive site build --archive . --out site --base-path /rustdocs-zh/
```

提交变化的数据文件并推送 `main` 即可触发 `deploy-pages` 重建站点。`archive translate` 默认只翻译缺失或 `source_hash` 变化的单元；需要强制重翻时加 `--force`，想限制单次模型调用数量可加 `--limit N`。

> `archive translate` 的 `--backend` 默认值是 `mock`（只用于离线冒烟测试，会给译文加前缀），**不要用它来生成正式文档**。正式翻译必须显式传 `--backend openai` 或 `--backend hy2-mt`，并按需提供 endpoint/model 和 `OPENAI_API_KEY`。

### `version_policy = "latest"` 的 root

如果希望某个 root 自动跟随最新版，把 `catalog.toml` 中对应的 `version_policy` 改为 `"latest"`。`archive update --archive .` 会对这类 root 检查并更新新版本；GitHub Actions 的 `sync-translate.yml` 每天也会执行 `archive update` 和 `archive sync`。更新后仍需运行 `archive translate` 补翻，并检查状态。

### 新增 root

```bash
"$DOCTOR" archive add <crate>[@version] --archive . \
  [--features feature1,feature2] \
  [--all-features] [--no-default-features] \
  [--deps auto|none|all|list] \
  [--publish|--no-publish]
```

然后运行 `archive translate`、`archive map --strict` 和本地 `archive site build`，确认无误后提交 `catalog.toml`、`projects/<root>/` 和对应的 `crates/` 数据。依赖策略说明：`deps = "auto"` 只收录根 crate（如本仓库的 `serde_json`），`deps = "all"` 把依赖闭包也纳入共享 store 并翻译（如 `tracing`、`secrecy`）。

## 翻译与人工审阅

- `crates/.../auto.jsonl` 是模型生成的记录；仓库中现有数据主要来自 `hy2-mt` 后端。增量更新按 `(item_id, source_hash)` 复用已有译文。
- 人工修改写入共享的 `manual/<crate>.jsonl`，同一 crate 的不同版本或 feature variant 共用；manual 记录优先于 auto。CI 的自动提交明确禁止修改 `manual/`，人工修订请直接编辑或用命令后自行提交。

```bash
# 查看需要关注的状态
"$DOCTOR" archive review list --archive . --root tracing --state stale
"$DOCTOR" archive review list --archive . --root tracing --state conflict
"$DOCTOR" archive review list --archive . --root tracing --state pending

# 写入/更新人工译文；--item 支持文档路径或 item_id
"$DOCTOR" archive review set --archive . --root tracing --crate tracing \
  --item <path-or-item_id> --translation-file translation.md --note "人工校对"

# 接受当前 auto 译文作为人工确认记录
"$DOCTOR" archive review set --archive . --root tracing --crate tracing \
  --item <path-or-item_id> --accept-auto

# 清除人工覆盖，恢复使用 auto 译文
"$DOCTOR" archive review clear --archive . --root tracing --crate tracing \
  --item <path-or-item_id>
```

`manual/` 的改动合并到 `main` 后同样会触发 `deploy-pages`。

## GitHub Actions 与 Pages

仓库已经配置 GitHub Pages 的 Source 为 **GitHub Actions**，站点地址为 https://sandmeyerx.github.io/rustdocs-zh/ 。

| Workflow | 触发 | 作用 |
|---|---|---|
| `validate.yml` | Pull Request | 只读校验：`archive status`、每个 root 的 `archive map --strict`、审核 stale/obsolete、`archive site build` + `check-html`；不读取密钥、不写数据、不保存缓存 |
| `deploy-pages.yml` | 推送到 `main`（数据路径变更）或手动 `workflow_dispatch` | 无密钥重建站点、严格 `check-html`、上传 Pages artifact 并部署；失败时保留上次成功站点 |
| `sync-translate.yml` | 每天 `03:23 UTC`、手动 `workflow_dispatch` | `generate`（update/sync，不读密钥）→ `translate`（唯一可读 `OPENAI_API_KEY` 的 job）→ `commit`（只提交白名单数据、rebase、不 force push、不改 `manual/`）→ `build-site` → `deploy` |

`sync-translate.yml` 的 `commit` 使用 `GITHUB_TOKEN` 推送，不会再触发新的 `deploy-pages`，因此同一 workflow 内继续执行 `build-site` 和 `deploy`。并发锁为 `rustdoctor-sync`，不会取消正在运行的任务。

### 配置定时翻译

将翻译服务配置为 GitHub Actions 的 **Repository Variables**（非敏感）和 **Secret**（密钥）：

```bash
gh variable set TRANSLATION_ENDPOINT --repo SandmeyerX/rustdocs-zh \
  --body "https://HOST/v1/chat/completions"
gh variable set TRANSLATION_MODEL --repo SandmeyerX/rustdocs-zh \
  --body "MODEL_NAME"
gh secret set OPENAI_API_KEY --repo SandmeyerX/rustdocs-zh

# 可选：默认 openai；也可设为 hy2-mt（此时不要求 TRANSLATION_MODEL）
gh variable set TRANSLATION_BACKEND --repo SandmeyerX/rustdocs-zh --body "openai"
# 可选：单次最多调用模型次数，默认 200
gh variable set TRANSLATION_LIMIT --repo SandmeyerX/rustdocs-zh --body "200"
```

`TRANSLATION_ENDPOINT` 必须是完整的 OpenAI 兼容 `/v1/chat/completions` 地址（`openai` 后端会发送 `model`、`messages`、`temperature`、`max_tokens`；若设置了 `OPENAI_API_KEY` 则附带 `Authorization: Bearer`）。如果未配置 `TRANSLATION_ENDPOINT` 或 `openai` 模式下缺少 `TRANSLATION_MODEL`，translate job 会明确报错中止。

需要临时跳过等待定时任务时，可以在 GitHub 仓库的 Actions 页面手动运行 `sync-translate`（`Run workflow`），或先不配置上述变量并避免启用定时任务。

### 更新工具版本与工作流

1. 在 `SandmeyerX/rustdoctor` 提交并推送新版本，创建 tag 或记录提交 SHA。
2. 同时更新三个 workflow 中的环境变量：
   - `RUSTDOCTOR_REF`：rustdoctor 的不可变 tag 或 commit SHA；当前为 `063c60f34941087f82f7a224fc9673184de2b241`。
   - `PATCHED_RUSTDOC_URL`：对应平台的补丁版 `rustdoc` release 资产地址；当前为 `rustdoc-20261228` 的 Linux xz 包。
   - 如有需要更新 `RUST_TOOLCHAIN`（三处应保持一致）。
3. 因为修改 workflow 文件本身不在 `deploy-pages.yml` 的 `paths` 过滤范围内，提交后如要立即验证，执行：

```bash
gh workflow run deploy-pages.yml --repo SandmeyerX/rustdocs-zh --ref main
gh run list --repo SandmeyerX/rustdocs-zh --limit 5
```

4. 构建失败或 HTML 严格检查失败时，`deploy-pages` 不会部署，Pages 会继续保留上一次成功版本。站点 HTML 缓存键包含 `RUSTDOCTOR_REF`，升级 rustdoctor 后会自动重建受影响的 crate HTML。

> `rustdoctor` 仓库中的 `templates/archive/` 只是新归档仓库的初始模板。复制到本仓库后，已将 `RUSTDOCTOR_REF`、`PATCHED_RUSTDOC_URL` 固定，并把 `sync-translate.yml` 的翻译步骤改为读取 Repository Variables（含 `--endpoint`）；升级工具或修改 workflow 时请直接维护本仓库的三个 workflow，并同步更新本节列出的固定项。

## 故障排查

- **`missing repository variable TRANSLATION_...`**：按上节配置 `TRANSLATION_ENDPOINT`、`TRANSLATION_MODEL` 等 Repository Variables。
- **`failed to vendor ...` / `dependency ... has no known versions`**：通常缺少或过期的 `projects/<root>/Cargo.lock`。先在本地运行 `archive update/sync` 重新生成 lock 并提交；离线环境可设置 `RUSTDOCTOR_OFFLINE=1` 和本地 crate 缓存。
- **`cargo rustdoc failed ... can't find crate for std`**：确认使用的是补丁版 `rustdoc` 及其同目录 `rustc`；CI 使用 `rustdoc-20261228` release 与 `nightly-2026-11-20`。站点构建按当前主机目标三元组生成 HTML，不要求本机安装 manifest 里记录的其他平台 target。
- **`check-html` 报错**：先在本地复现 `archive site build` 和 `check-html`，修复翻译数据或人工 manual 记录；不要在 workflow 或脚本里放宽检查。真正的死链/锚点问题由 rustdoctor 的生成后 HTML 修复阶段处理，修改该逻辑需升级 `doctor_cli` 并更新 `RUSTDOCTOR_REF`。
- **缓存异常或想彻底重建**：本地删除 `target/` 和 `site/` 后重新运行 `archive sync`、`archive site build`。CI 缓存会自动恢复/更新；`target/` 不进入 Git。
- **固定版本 root 没有自动升级**：这是预期行为。当前三个 root 的 `version_policy` 都是固定版本；升级时使用 `archive update --crate <name@new_version>`，或把 `version_policy` 改为 `"latest"` 后再运行 `archive update`。
- **手动修改数据后没有触发 Pages 部署**：确认改动是否落在 `catalog.toml`、`projects/**`、`crates/**/units.jsonl`、`crates/**/auto.jsonl`、`manual/**` 等路径下；也可以在 Actions 页面手动运行 `deploy-pages`。
