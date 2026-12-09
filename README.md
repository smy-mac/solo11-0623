# Predictive Tile Container

本项目把自上而下的 8 位灰度、16 位无符号小端灰度或交错 RGB 栅格写成可定位读取的无损容器。使用 Python 3.11 标准库，依赖 POSIX 文件锁和文件同步。运行命令时从仓库根目录启动。

```sh
python3 -B -m predictive_tile_container encode pixels.raw --width 257 --height 193 --mode rgb8 --output image.ptil
python3 -B -m predictive_tile_container encode camera16.raw --width 257 --height 193 --mode gray16 --output camera16.ptil
python3 -B -m predictive_tile_container verify image.ptil
python3 -B -m predictive_tile_container decode image.ptil --output copy.raw
python3 -B -m predictive_tile_container tile image.ptil --x 8 --y 6 --output last.raw
```

`gray16` 的原始样本为小端序、每样本 2 字节，扫描行从上到下、行内从左到右；默认行步幅为 `width × 2`。`encode` 可用 `--stride` 指定含任意行尾填充的输入行长（按字节计，可以为奇数，但不得短于有效像素行），填充字节与输入切分方式都不影响容器字节。原始流必须恰为 `stride × height` 字节并到达 EOF，编码在确认整图 EOF 后才发布。输出像素紧密排列、不带填充，两个样本字节逐字节保留。`encode`、`decode`、`verify` 可以用 `-` 表示 stdin。`tile` 接受读取期间保持稳定的普通文件，块边长 32，右缘和下缘只返回实际存在的样本；成功摘要的 `mode` 为 `gray8`、`gray16` 或 `rgb8`，并含 `read_bytes`（本次局部读取经读取器返回的字节总数，元数据与重复读取计入）。成功摘要在 stdout，错误类别和适用的字节位置在 stderr。`--timeout` 可将每次操作的默认 60 秒期限收紧。

## Python 接口与资源边界

- `encode(iterable_of_chunks, writer, width, height, mode, stride=None, *, limits, end)` 接受分块可迭代对象和二进制写入器，`mode` 为 `'gray8'`、`'gray16'` 或 `'rgb8'`。返回紧密像素摘要及容器字节数。短写继续从实际进度开始。gray16 块在模式 0–4 的交错小端字节流候选之外，另评估记录模式 5（低/高字节平面分别编码），取最短负载、平局取较小模式号；gray8/rgb8 的选择与字节输出不变。
- `Decoder(receiver, *, limits, end)` 的 `feed(bytes)` 接收任意边界的输入（包括恰好切在同一 16 位样本两个字节之间）。同步 `receiver(tx, ty, width, height, raw)` 在当前块展开长度和 CRC 验证后调用，返回前不会解析下一块；验证失败的块不会交付。回调收到的结果在 `finish()` 前为暂定。`finish()` 表示 EOF 并返回全图紧密行序摘要。失败后调用 `reset(receiver, end=...)` 开始新会话，省略回调会解除旧绑定。实例禁止重入，多个实例可独立交错使用。
- `decode(reader, writer=None, *, limits, end)` 从二进制流分块全验，可选写出行序像素。直接使用库写入器时，调用方负责在全验成功后提交。`read_tile(reader, tx, ty, *, limits, end)` 返回块字节和局部摘要（含 `mode`、`verification='index-and-tile'` 与 `read_bytes`）。使用无缓冲文件读取器可把实际读取请求限制在头、尾、目录和目标块；257×193 gray16 固定负载下最大单次读取为 3253 字节（≤ 5 KiB）。

`Limits` 的默认限制为宽高各 4096，含填充输入 `raw` 和紧密 `expanded` 各 16 MiB，`stride` 16 KiB，`tiles` 16384，`frame` 20 MiB，`directory` 1 MiB，`payload` 9 KiB，`chunk` 64 KiB。各字段可独立收紧。输入和输出的读写越界或无进展会报错。上层可用 `end` 提供更早的 `time.monotonic()` 绝对期限。库在有界工作单元之间检查期限，调用方提供的阻塞读写或回调由调用方监督。验证程序使用进程硬期限、强杀和回收覆盖阻塞路径。

编码和全验的行缓冲最多 `32 × width × 每像素字节数` 字节（gray16 为 `64 × width`，RGB8 为 `96 × width`），编码另保留一行以内的有效像素或填充临时件。目录由维度构造，默认几何上限下最多 `128 × 12 + 16384 × 16 = 263680` 字节。全验的目录交接可能短时同时持有原始缓冲与不可变副本。位置表最多 16384 个二元组，每项含两个 Python 整数，另有列表槽位，实际堆占用随解释器而异。块像素最多 3072 字节（RGB8 32×32；gray16 为 2048），包负载最多 9216 字节，编解码持有少量当前块的残差、负载和像素副本；gray16 模式 5 另持有两个不超过 `w*h` 字节的平面副本。分块 I/O 不超过 `chunk`。接收器或写入器自行持有的结果由调用方管理。输入额度 `raw` 按含填充的输入字节计，展开额度 `expanded` 按紧密像素字节计（gray16 每样本 2 字节）；超限声明在读取对应负载或分配对应缓冲之前拒绝。

## 发布与重跑

输出父目录须受调用方控制，并使用支持原子替换和文件及目录 `fsync` 的本地文件系统。`.ptil-v1-` 前缀保留给每目标的锁文件和私有暂存目录。锁文件保持稳定身份，多个合作进程在同一锁上竞争，忙时立即失败。符号链接、非普通目标和输入文件别名会被拒绝。持锁后回收同目标、私有且符合工具命名和类型的暂存文件，从头重新处理。重跑时使用相同的输出文件名拼写。

编码回读暂存容器，执行完整解码并核对像素摘要。解码和局部读取先完成各自验证，再分块回读暂存像素核对长度及摘要。随后同步暂存文件、原子替换并同步父目录。替换前失败保留旧字节。`commit-unconfirmed` 表示替换已执行而父目录同步失败。此时可用 `verify` 核对容器摘要，或将原始像素输出的长度和 SHA-256 与预期核对，再决定是否重跑。实际 SIGKILL 测试覆盖同步暂存完成、替换之前的进程中断。断电后的持久性取决于文件系统和存储设备的同步语义。

## 离线验证

```sh
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/ptil-report
```

验证脚本在内存中编译 Python 源文件，运行完整测试和四轮双进程负载，并在末行输出 `systems-baseline-v1` JSON。完整测试及工作进程 stdout/stderr、退出状态、输入摘要和各轮值均写入 JSON。指定外部证据目录可另存报告及 SHA-256。标准报告末行也可由执行器直接持久捕获。运行工作区均在临时目录。执行机上的 RSS 由控制器使用 `wait4` 回收每个工作 PID 时取得。报告标明实际执行环境，目标 Runner 的绝对性能需在该环境单独测量。

### Gray16 容量与局部读取回归

```sh
python3 -B -m unittest discover -s tests        # 含 tests/test_gray16.py 的 20 个用例
python3 -B tools/verify_gray16.py --report-dir /tmp/ptil-gray16-report
```

`tools/verify_gray16.py` 先运行完整 unittest 门，然后每轮使用独立工作目录，拉起种子 `314159` 与 `314259` 的两个工作进程；每个进程对 257×193 的三类图（结构化高字节+斜坡低字节、结构化高字节+随机低字节、全随机 16 位样本；每种随机图都以该进程种子新建 `random.Random` 并按扫描行调用 `randrange`）经 CLI 完成发布、全量解码和两次定点读取（左上 32×32 整块 `(0,0)`、右下 1×1 单样本块 `(8,6)`）。预热一轮后测量三轮，控制器用独立再生的原始像素核对全部解码与图块结果，并以实测最大值判定：三类容器分别 ≤ 18000、57000、104000 字节，单次局部读取 `read_bytes` ≤ 5120。末行输出 `systems-gray16-v1` JSON，报告写入 `gray16-report.json` 与 `.sha256`。在 2 CPU / 2048 MiB cgroup 环境的实测最大值为容器 15509 / 53945 / 101461 字节、读取 3253 / 1207 字节。奇数步幅、单字节分块、校验值正确的畸形输入和发布前 SIGKILL 中断重跑由 `tests/test_gray16.py` 覆盖。

第三方实现所需布局见 [FORMAT.md](FORMAT.md)。
