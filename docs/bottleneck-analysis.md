# Goldbach 中心化 Lean CI/CD 编译与验证性能深度诊断及底层优化方案

> **诊断时间**：2026-12-02  
> **诊断对象**：Goldbach 主 CI 服务器（`114.55.113.128`，`/opt/goldbach-ci`）  
> **目标前提**：维持中心化提交测评模式，在**不增加大量硬件资源**的前提下，从 Lean 4 编译、内核重放、缓存调度与沙箱底层解决性能瓶颈。

---

## 1. 核心结论（Executive Summary）

线上硬件配置非常充足，**当前慢的根本原因并非算力或内存不足**，而是 **5 个底层机制叠加放大** 导致的性能损耗：

* **硬件基线**：64 核 `Intel(R) Xeon(R) 6982P-C`（32C/64T，最高 3.9 GHz，L3 504 MiB）、247 GiB 内存、1 TB NVMe 盘。现场采样时系统 `load average` 仅 `1.89`，空闲可用内存高达 `209 GiB`。
* **两类典型慢现象**：
  1. **普通证明（~200–400 行）**：真正的 `lean` 编译只需 **~1.4s**，但整条验证链路要跑 **16–25s+**，其中 **~85% 的时间消耗在重复冷启动、全量加载 `Mathlib` 与 gVisor 沙箱税**。
  2. **重型计算证明（6,000–19,000 行，含数百至近两千个 `decide`）**：单次内核重放飙升至 **550s–1201s（9–20 分钟）**，频繁触发 20 分钟超时或 16 GiB 内存 OOM，并因缓存锁冲突引发多任务回退全量重放的**算力雪崩**。
* **综合优化空间**：不增加服务器，按本文 P0 → P2 路线图落地后，**普通证明端到端耗时可压至 3–5 秒（提速 4x–6x）**，**重型证明验证与内核重放可提速 4x–10x**，并发 OOM 与缓存惊群基本消除。

---

## 2. 线上观测数据与微基准实测

### 2.1 过去 48 小时运行统计（`journalctl` + `deliveries.db`）

| 观测指标 | 线上真实数据 | 异常信号说明 |
|---|---:|---|
| 48h `Kernel replay` 耗时分布（50 条计时记录） | `min 15.7s` / `p50 27.4s` / **`mean 232.8s`** / **`p90 903.7s`** / **`max 1201.1s`** | 极端双峰，P90 直接达 15 分钟，逼近 20 分钟超时墙 |
| `Lean dep cache` 命中 / 未命中 | `615 hits` / `38 misses` | `.olean` 编译缓存命中率高（94%），但拷贝机制破坏了 Page Cache |
| `Kernel import unavailable`（回退全量重放） | **82 次**（同期仅 50 次成功复用） | **62% 的校验放弃了内核增量缓存**，且 `Certify failures = 0`（全是抢锁失败） |
| 最近 500 个 authoritative 任务路径分布 | `bundle:slow` **425 (85%)** / `bundle:fast` **73 (15%)** | 绝大多数流量未走快车道 |
| 最近 300 条 `desk_outbox` 裁决结果 | `ACCEPTED 123` / `REJECTED 132` / **`ERROR 45 (15%)`** | 存在大量内存超限（`16g`）、超时及编译异常 |
| 缓存目录最大产物规模 | `.olean` **384 MiB** / `.kernel` **282 MiB** / `.kproof` **101 MiB** | 巨型单文件产物放大了拷贝、反序列化与内核重放成本 |

### 2.2 真实模块 `runsc` vs 原生 `runc` 只读微基准

测试模块：`Conjectures/Cuts/Task60b4802d623182d7be4c85ec.lean`（361 行，18 KB，无 `Conjectures.*` 外部依赖，仅依赖 Mathlib）：

| 测试阶段 | 当前 `runsc` (gVisor) | 原生 `runc` | gVisor 减速倍数 |
|---|---:|---:|---:|
| `lake env printenv LEAN_PATH`（每次校验均调用） | 0.95s | 0.95s | 固定冗余 |
| `lean` 编译 (`--threads=6`) | **2.49s** | **1.42s** | **1.75x 慢** |
| `lean` 编译 (`--threads=1`) | — | 1.97s | — |
| `checklemma --serve-kproof` 冷启至 `READY` | **6.48s** | **2.80s** | **2.31x 慢** |
| `checklemma --certify-import`（单文件内核重放） | **10.74s** | **5.62s** | **1.91x 慢** |
| `checklemma --export-kproof` | **1.54s** | **0.58s** | **2.66x 慢** |

### 2.3 Top 慢任务源码特征画像

| 模块 | 行数 / 大小 | 关键 Tactic 数量 | 实测单次 Kernel Replay |
|---|---:|---|---:|
| `Task232952fabeb802b211232005` | 18,958 行 / 2.09 MB | `decide=1938`, `omega=395`, `simp=209` | **1201.1s** |
| `Taskd919199b287c202e8fb43263` | 14,205 行 / 1.69 MB | `decide=621`, `omega=925`, `norm_num=458` | **936.9s** |
| `Task4337f091086810f4d8f40295` | 14,415 行 / 1.94 MB | 大量 `decide` / `omega` / `field_simp` | **903.7s / 680.8s / 551.8s** |
| `Task37c554ff148b52930367d702` | 5,877 行 / 1.12 MB | `decide=483`, `omega=372`, `simp=236` | **794.3s** |
| `Task5a10b8e4b80a2d6024199469` | 14,495 行 / 1.90 MB | 大量 `interval_cases <;> decide` | **657.7s** |
| `Task905e59908c9f54d37df87e29` | 8,546 行 / 1.65 MB | `decide=989`, `omega=773`, `simp=339` | 16 次缓存不可用热点 |
| `Task1a84cf0e5a18f577266c9f75` | 11,437 行 / 1.95 MB | `decide=517`, `omega=556`, `simp=383` | 19 次缓存不可用热点 |

### 2.4 当前单次 Stage-2 验证链路瓶颈图

```mermaid
flowchart LR
    A["1. lake env printenv<br/>0.95s 每次重跑"] --> B["2. PinnedInputs SHA256<br/>无 inode 缓存 + 物理拷贝 384MB .olean"]
    B --> C["3. runsc 容器 #1: lean 编译<br/>gVisor 1.75x 减速<br/>内核已算一遍 decide"]
    C --> D["4. kernel_replay_cache<br/>LOCK_NB 抢锁失败 -> 62% 放弃缓存"]
    D --> E["5. runsc 容器 #2: checklemma 校验<br/>全量 Mathlib(loadExts=true) + 3次 import<br/>单核 Kernel.replay 重算 10~20 分钟"]
    E --> F["6. runsc 容器 #3: export-kproof<br/>再次冷启容器重读 384MB .olean"]
```

---

## 3. 五大底层根因深度剖析

### 根因 1：单核 `Kernel.Environment.replay` 重算巨型 `decide` 文件（长尾 10–20 分钟主因）
* **代码位置**：`/opt/goldbach-ci/proof-bases/current/lean/CheckLemma.lean`（`verifyLoaded` / `checkedDelta` 调用 `Kernel.Environment.replay`）
* **机制问题**：
  1. **严重核数浪费**：容器虽配了 `--cpus 6`（GRH 配了 `--cpus 16`），但 Lean 4.36.0 的 `Kernel.Environment.replay` 是**单线程顺序遍历 `consts`**。当文件含上千个 `decide` 归约证明时，只跑满 1 个核，其余 5–15 核完全闲置。
  2. **内核双倍计算**：`lean` 编译 `.olean` 时内核已经对这上千个 `decide` 归约过一遍；紧接着 `checklemma` 进 `runsc` 又用单核把同一个 `.olean` 里的所有常量重新归约一遍，还要叠加 gVisor 约 `1.8x–2x` 的性能税。

### 根因 2：`kernel_replay_cache.py` 非阻塞抢锁引发 62% 惊群回退（并发雪崩放大器）
* **代码位置**：`/opt/goldbach-ci/controller/kernel_replay_cache.py` 第 603–610 行（`_get_record`）
* **代码逻辑**：
  ```python
  fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
  ```
* **机制问题**：当任意热点重型依赖（如 `Task1a84...`、`Task905e...`、`Task37c5...`）进入 10–13 分钟的 `--certify-import` 时，**持锁期间所有依赖它的并发任务尝试获取 `LOCK_NB` 全部立刻失败，打印 `Kernel import unavailable, using full replay`**。于是这些并发任务放弃缓存、同时启动多个容器各自从头全量重放整条依赖链，形成典型惊群雪崩（48h 触发 **82 次**）。

### 根因 3：`CheckLemma.lean` 每次冷启全量加载 `Mathlib (loadExts := true)`（普通任务 85% 固定税）
* **代码位置**：`/opt/goldbach-ci/proof-bases/current/lean/CheckLemma.lean` 第 908–941 行（`loadStmtContext`）及第 1111 行（`run`）
* **机制问题**：
  1. **过度加载**：每次进程启动无条件执行 `importModules #[Mathlib, ResearchSupport.Defs] (loadExts := true)`，把 6000+ 个 Mathlib 模块及其全部 elaborator 扩展状态（`simp` 索引、`DiscrTree`、typeclass 缓存）全部反序列化进内存。**哪怕是根本不解析 `statement.txt` 的 `--certify-import` / `--certify-grh` / `--certify-kproof-deps` 模式也在白交这笔启动税！**
  2. **三次重复 `importModules`**：`loadStmtContext` 加载全量 `Mathlib + Defs` 后，第 934 行又调一次 `importModules defsBaseImports` 并重放 `defsConsts`，随后 `run` 第 1111 行第三次调 `importModules #[mod]`。
  3. **多容器反复冷启**：一次 `verify()` 连续启动 3–4 个独立 `runsc` 容器（`lean` → `--certify-import` → `--check-with-imports` → `--export-kproof`），加上每次同步执行 `lake env printenv LEAN_PATH`（**0.95s**）。

### 根因 4：无 `/dev/kvm` 的 ECS 上运行 gVisor `runsc` (`systrap` + `lisafs`)（全局 1.75x–2.66x 减速）
* **系统现状**：
  * `/dev/kvm` 不存在（ECS 无嵌套虚拟化），`/etc/docker/daemon.json` 未配置任何 `runtimeArgs`。
  * `runsc`（`release-20261123.1`）运行在纯软件拦截的 **`systrap` + `lisafs` Gofer** 模式。
  * 现场 `ps aux` 观测到单个 `[gvisor_sentry]` 占 **8.9 GiB RSS**，伴生的 `runsc-sandbox`（gofer 文件代理进程）单进程即占 **62.2% CPU 与 2.7 GiB RSS**。
* **机制问题**：Lean 4 和 `checklemma` 是**海量 `.olean` 文件 `open/stat/mmap` + 高频 page fault + 密集小对象内存操作**负载，恰好命中 gVisor `systrap + lisafs` 最慢路径，实测带来 **1.75x–2.66x** 的全局纯沙箱开销。

### 根因 5：缓存物理拷贝破坏 Page Cache、常驻 Worker 串行且频繁自杀
1. **破坏跨容器 Page Cache 共享（`lean_dep_cache.py` 第 500 行）**：命中缓存时用 `shutil.copyfile(stored, artifact)` 将 **200–384 MiB** 的只读 `.olean` 完整拷贝到 `/tmp`，生成全新 inode。多个并发容器 `mmap` 各自副本时无法共享 Linux Page Cache，导致物理内存与 tmpfs 暴涨并诱发 16 GiB OOM。
2. **`KProofWorker` 单例锁 + 16 MiB 阈值频繁自杀（`verify_proof.py` 第 48/810 行，`site_runner.py` 第 38 行）**：
   * 64 核主机上 `site_runner.py` 只有 **1 个带全局 `self._lock` 的 `KProofWorker` 单例**，所有 Stage-1 请求串行排队。
   * `KPROOF_LARGE_RECYCLE_BYTES = 16 MiB`，但线上重型 `.kproof` 普遍为 **21–26 MiB**，导致几乎每次验完即 kill 重启容器（反复交 6.48s 冷启税）。
   * `/opt/goldbach-ci/elastic-pool/kernel.py` 中每次请求新建 `WarmKProofWorker` 并在 `finally` 中立刻 `worker.close()`，使常驻预热完全失效。
3. **无缓存的大文件哈希计算**：`PinnedInputs.read` 每次任务重算 `base-imports.txt` 全部 `.olean` 的 SHA256（未像 `installation_digest` 那样按 `(dev, ino, size, mtime)` 做 `lru_cache`）；`_valid_record` 每次命中缓存都对高达 282 MiB 的 `.kernel` 重算全文件 SHA256（实测单次 0.214s）。

---

## 4. 零硬件增量的底层优化路线图

### P0：低风险立竿见影（1–2 天内落地，预计普通任务提速 2x–3x、消灭惊群雪崩）

1. **修复 `kernel_replay_cache.py` 的 `LOCK_NB` 惊群回退（Single-Flight）**
   * 将 `_get_record` 的非阻塞抢锁改为**有界阻塞等待**（或独立的依赖认证单飞队列 Single-Flight），当热点模块正在被另一个任务认证时，后来者等待共享其 `.kernel` 产出，而不是直接放弃缓存各自全量重算 10 分钟。
   * 对等待期间不占用重型容器资源的请求，避免白占 `SLOW_FORMAL_SLOTS` 里的计算核。
2. **消除 384 MiB `.olean` 物理拷贝，恢复跨容器 Page Cache 共享**
   * `/var/cache/goldbach-lean-deps/*.olean` 本身已是 `0o444` 只读内容寻址文件。
   * **改动**：避免 `shutil.copyfile` 到 `/tmp`；改为在同文件系统下使用只读硬链接 `os.link`，或直接以 `--mount type=bind,source=<cached_olean>,target=/project/.lake/build/lib/lean/Conjectures/.../X.olean,readonly` 挂入容器，确保所有并发容器共享**同一 inode 与内核 Page Cache**。
3. **缓存 `LEAN_PATH` 与只读文件的 inode SHA256**
   * 在进程内按 `(project.resolve(), lakefile_stat)` 缓存 `LEAN_PATH`（立省 **0.95s / 次**）。
   * 为 `PinnedInputs.read` 补齐 `(st_dev, st_ino, st_size, st_mtime_ns)` 维度的 `lru_cache`。
   * 对 controller 私有目录（`0700`）下原子替换落盘的不可变 `.kernel` 文件，改用 `(st_dev, st_ino, st_size, st_mtime_ns)` 校验或按需抽检，省去每次全文件重算 282 MiB SHA256。
4. **修复 `KProofWorker` 频繁重启与单例串行**
   * 将 `KPROOF_LARGE_RECYCLE_BYTES` 从 `16 MiB` 提升至 `64–128 MiB`（或结合容器实际 RSS 阈值回收而非按输入文件大小一刀切）。
   * 将 `site_runner.py` 中的单实例 `KProofWorker` 改为 **4–8 个常驻 Worker 的连接池**，解除 Stage-1 串行瓶颈。
   * 修复 `/opt/goldbach-ci/elastic-pool/kernel.py` 中 `WarmKProofWorker` 用完即销毁的问题，使其真正跨任务复用。

---

### P1：Lean 与 `CheckLemma.lean` 底层重构（1 周内落地，普通任务压至 < 5s，重型任务提速 4x–6x）

5. **裁剪 `CheckLemma.lean` 启动加载路径，并合并容器调用**
   * **`--certify-*` 模式彻底绕过 `loadStmtContext`**：`--certify-import`、`--certify-grh`、`--certify-kproof-deps` 均不解析 `statement.txt`，无需 `importModules #[Mathlib] (loadExts := true)`。改为仅按目标模块实际依赖的 pinned modules 执行 `importModules ... (loadExts := false)`，单次冷启可从 **6.5s–10.7s 压至 ~1s**。
   * **合并 `verify` 与 `--export-kproof`**：在同一次 `checklemma` 进程中，验证通过后顺手输出 `.kproof` 到 `/output`，直接砍掉第 3 个冷启容器和一次完整的 384 MiB `.olean` 重新加载。
   * **Stage-2 常驻化（`--serve-verify`）**：复用 `--serve-kproof` 的常驻 `stmtEnv` 模式，在校验前通过只读共享目录注入目标 `.olean` 与 `.kernel`，彻底把 6.5s 的 `Mathlib + Defs` 冷启固定税摊薄到零。
6. **在 `CheckLemma.lean` 中实现 DAG 拓扑分层并行 `Kernel.replay`（攻克 10–20 分钟长尾的关键）**
   * **原理**：Lean 4 的 `Kernel.Environment` 是持久化数据结构。在 `Task2329...` 这类含上千个 `decide` 定理的文件中，大量叶定理之间**互相独立**，依赖 DAG 宽度极大。
   * **实现思路**：
     1. 对待校验的 `consts` 构建常量引用 DAG，按拓扑层级分层（或按连通分量/独立定理切分）。
     2. 对于同一层级的 `theorem` 声明（仅依赖此前已通过校验的 `baseEnv`），使用 `Task.spawn` 在 `--cpus 6` 上**并行执行 `baseEnv.addDeclCore`** 做类型与证明体归约校验。
     3. 全部并行任务通过后，通过 `addCertified` 将校验通过的常量合并进 `baseEnv` 进入下一层（`defn`/`induct` 等影响全局环境的声明仍按拓扑序处理）。
   * **预期效果**：对含 500–1900 个 `decide` 的巨型文件，6 核可获得 **4x–5x 加速**（例如 `680s → ~140s`，`1201s → ~260s`），基本消灭 20 分钟超时。
7. **源头治理巨型 `decide` 与单文件膨胀**
   * 在前置 guard / 文档规范中对单文件体积、裸 `decide` 数量/归约成本设置预警或软上限，引导作者/Agent 将 15,000+ 行巨型计算文件拆分为多个可独立缓存和并行校验的子模块，或用更轻量的反射/代数证明替代高开销内核归约。

---

### P2：沙箱层红利（零硬件成本，全局再提速 1.8x–2.5x）

8. **优化或分级替换无 KVM 下的 gVisor `runsc`**
   * **方案 A（继续使用 gVisor，最小架构变更）**：在 `/etc/docker/daemon.json` 中为 `runsc` 启用 **`--directfs=true`**（`runsc release-20261123.1` 原生支持），让 sentry 直接访问挂载点文件描述符、绕过 `lisafs` Gofer IPC，大幅削减 `runsc-sandbox` 进程 62% CPU 和 2.7 GiB 内存的代理开销，实测收益后决定是否全量开启。
   * **方案 B（按信任边界分级隔离，收益最大）**：
     * **高危环节（`lean` 编译不可信源码，可执行自定义 tactic/macro）**：继续保留强沙箱（`runsc --directfs=true`）。
     * **可信二进制环节（`checklemma` 内核校验器）**：`checklemma` 是平台自行编译的可信二进制（尤其 `--serve-kproof` 解析的是无指针安全 DAG 格式，不执行用户 tactic/IO）。将其迁至 **原生 `runc` + 严苛 `seccomp-bpf` 白名单 + User Namespace + `--read-only` + `--network none` + `cgroup v2`**，即可在零硬件成本下让所有内核校验**直接提速 1.9x–2.7x**。

---

### P3：中长期架构演进（提升吞吐与 `bundle:fast` 覆盖率）

9. **排查并提升 `bundle:fast` 占比**
   * 当前 85% 提交落入 `bundle:slow`。建议检查客户端上传/打包侧为何未能携带 `.kproof`，提升 Stage-1 Fast-Track 命中率，提前在毫秒–秒级拦截掉目前占 44% 的 `REJECTED` 无效提交，避免无效提交消耗昂贵的 Stage-2 干净室编译资源。
10. **冷热分离的 `lean` 编译线程策略**
    * 普通小文件（如实测 361 行模块：`--threads=6` 为 1.42s，`--threads=1` 为 1.97s，仅差 0.55s）在高并发下可将单容器核数限制在 `2–4` 核，把 64 核机器的**任务级并发槽位**从当前的 `MAX_SLOW_FORMAL_CHECKS=9` 提升至 `16–24`，在不增加单任务延迟的前提下直接倍增系统总吞吐。

---

## 5. 优化收益与核心指标预期对比

| 场景 / 指标 | 当前基线（实测） | 完成 P0 后 | 完成 P0 + P1 + P2 后 |
|---|---:|---:|---:|
| 普通 360 行证明（Stage-2 端到端） | ~16–20s | ~9–12s | **~2.5–4s（提速 5x+）** |
| `checklemma --certify-import` 冷启固定税 | 6.5–10.7s | 5.5–9.5s | **~0.8–1.5s** |
| 重型 `decide` 证明内核重放（P90–Max） | 904–1201s | 消除 82 次惊群重复算 | **~100–220s（提速 5x–8x）** |
| 热点依赖缓存回退全量重放率 | **62% (82/132)** | **< 5%** | **< 2%** |
| 并发容器内存效率（384 MiB `.olean`） | 物理拷贝，每容器独立 RSS | 共享 inode Page Cache | 共享 Page Cache + 常驻池 |

---

## 6. 附录：排查涉及的关键线上路径

* **主控与验证核心**：
  * `/opt/goldbach-ci/controller/verify_proof.py`
  * `/opt/goldbach-ci/controller/formal_proof.py`
  * `/opt/goldbach-ci/controller/site_runner.py`
  * `/opt/goldbach-ci/controller/lean_dep_cache.py`
  * `/opt/goldbach-ci/controller/kernel_replay_cache.py`
  * `/opt/goldbach-ci/controller/jenkins_dispatch.py`
* **弹性池与影子校验**：
  * `/opt/goldbach-ci/elastic-pool/kernel.py`
  * `/opt/goldbach-ci/elastic-pool/elastic_pool_audit.py`
  * `/opt/goldbach-ci/kproof-shadow/kproof_sidecar_service.py`
* **Lean 内核校验器源码**：
  * `/opt/goldbach-ci/proof-bases/current/lean/CheckLemma.lean`
  * `/opt/goldbach-ci/proof-bases/current/lean/lakefile.toml`
* **容器运行时与数据**：
  * `/etc/docker/daemon.json`（`runsc release-20261123.1`）
  * `/var/cache/goldbach-lean-deps`（26 GiB，含 `kernel-v1`）
  * `/var/lib/goldbach-ci-webhook/deliveries.db`
