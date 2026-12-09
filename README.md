# Predictive Tile Container

本项目把自上而下的 8 位灰度或交错 RGB 栅格写成可定位读取的无损容器。使用 Python 3.11 标准库，依赖 POSIX 文件锁和文件同步。运行命令时从仓库根目录启动。

```sh
python3 -B -m predictive_tile_container encode pixels.raw --width 257 --height 193 --mode rgb8 --output image.ptil
python3 -B -m predictive_tile_container verify image.ptil
python3 -B -m predictive_tile_container decode image.ptil --output copy.raw
python3 -B -m predictive_tile_container tile image.ptil --x 8 --y 6 --output last.raw
python3 -B -m predictive_tile_container crop image.ptil --x 190 --y 61 --width 67 --height 132 --output corner.ptil
python3 -B -m predictive_tile_container verify corner.ptil
python3 -B -m predictive_tile_container tile corner.ptil --x 2 --y 4 --output corner-last.raw
```

`crop` 从操作期间保持稳定的 PTIL v1 普通文件导出矩形裁片：`--x/--y` 是从零开始的像素左上角，`--width/--height` 为正整数且矩形必须完整落在原图内（`--x`/`--y` 不允许为负）。裁片沿用原图的灰度或交错 RGB 模式，裁片左上角成为新图的像素原点；输出是一份完整、可独立 `verify`/`decode`/`tile` 的 PTIL v1 容器，新坐标下的块网格按裁片宽高重新划分，右下角不足一整块的像素照常可读。`crop` 与 `tile` 一样只接受普通文件（`-` 不支持），并复用同一套锁、暂存、别名拒绝、互斥与原子提交流程。`cut`、`extract` 是 `crop` 的别名。

`crop` 对源文件只做局部验收：读取固定头（20 字节）、固定尾（76 字节）、完整目录和所有与矩形相交图块的完整记录；完整索引摘要必须有效，完整目录结构（分组、条目顺序、连续偏移、跨度与覆盖）必须通过，目录重叠或越界即使涉及条目不与矩形相交也会拒绝。每个相交块都按整块走 `record_header`/包结构/CRC 验证并恢复全部块像素（含矩形外像素），诊断类别与零基偏移与对该记录调用现有 `tile` 完全一致，分块大小不改变诊断。源文件的全容器摘要和不相交块的负载不在读取/验收范围内，损坏时裁片像素仍与完好原件一致。成功 stdout JSON 中 `source_verification` 明确给出源文件的局部验证范围（`verification: "index-and-intersecting-tiles"`、相交/已验块数、`read_bytes` 记账读入字节），`crop_verification: "full"` 表示待发布裁片已经过完整 `decode` 全量核验后才原子替换；读取区间是否恰好为允许范围由可执行回归用读取跟踪器逐次核对。失败时旧目标保留。单次源读取请求不超过 `Limits.chunk`（默认 64 KiB，调用方可收紧）；裁片行按不超过 `chunk` 的片段喂入编码器，展开像素的驻留最多为一个源块行带（至多 32 个裁片扫描行）加一个解码块，固定图宽与模式时不随图高累积。

`encode` 可用 `--stride` 指定含任意行尾填充的输入行长，默认 `width × channels`。原始流必须恰为 `stride × height` 字节并到达 EOF。输出像素紧密排列。`encode`、`decode`、`verify` 可以用 `-` 表示 stdin。`tile` 接受读取期间保持稳定的普通文件。成功摘要在 stdout，错误类别和适用的字节位置在 stderr。`--timeout` 可将每次操作的默认 60 秒期限收紧。

## Python 接口与资源边界

- `encode(iterable_of_chunks, writer, width, height, mode, stride=None, *, limits, end)` 接受分块可迭代对象和二进制写入器。返回紧密像素摘要及容器字节数。短写继续从实际进度开始。
- `Decoder(receiver, *, limits, end)` 的 `feed(bytes)` 接收任意边界的输入。同步 `receiver(tx, ty, width, height, raw)` 在当前块展开长度和 CRC 验证后调用，返回前不会解析下一块。回调收到的结果在 `finish()` 前为暂定。`finish()` 表示 EOF 并返回全图紧密行序摘要。失败后调用 `reset(receiver, end=...)` 开始新会话，省略回调会解除旧绑定。实例禁止重入，多个实例可独立交错使用。
- `decode(reader, writer=None, *, limits, end)` 从二进制流分块全验，可选写出行序像素。直接使用库写入器时，调用方负责在全验成功后提交。`read_tile(reader, tx, ty, *, limits, end)` 返回块字节和局部摘要。使用无缓冲文件读取器可把实际读取请求限制在头、尾、目录和目标块。
- `export_crop(reader, writer, x, y, width, height, *, limits, end)` 对普通 PTIL 文件执行上述局部验收，把矩形紧密像素编码为新的 PTIL v1 容器写入 `writer`，返回 `(encode_summary, source_report)`；`source_report` 含局部验证范围、相交块数与记账读入字节。CLI 的 `crop` 在发布前对暂存容器再做一次完整 `decode` 核对。

`Limits` 的默认限制为宽高各 4096，含填充输入 `raw` 和紧密 `expanded` 各 16 MiB，`stride` 16 KiB，`tiles` 16384，`frame` 20 MiB，`directory` 1 MiB，`payload` 9 KiB，`chunk` 64 KiB。各字段可独立收紧。输入和输出的读写越界或无进展会报错。上层可用 `end` 提供更早的 `time.monotonic()` 绝对期限。库在有界工作单元之间检查期限，调用方提供的阻塞读写或回调由调用方监督。验证程序使用进程硬期限、强杀和回收覆盖阻塞路径。

编码和全验的行缓冲最多 `32 × width × channels` 字节，编码另保留一行以内的有效像素或填充临时件。目录由维度构造，默认几何上限下最多 `128 × 12 + 16384 × 16 = 263680` 字节。全验的目录交接可能短时同时持有原始缓冲与不可变副本。位置表最多 16384 个二元组，每项含两个 Python 整数，另有列表槽位，实际堆占用随解释器而异。块像素最多 3072 字节，包负载最多 9216 字节，编解码持有少量当前块的残差、负载和像素副本。分块 I/O 不超过 `chunk`。接收器或写入器自行持有的结果由调用方管理。

## 发布与重跑

输出父目录须受调用方控制，并使用支持原子替换和文件及目录 `fsync` 的本地文件系统。`.ptil-v1-` 前缀保留给每目标的锁文件和私有暂存目录。锁文件保持稳定身份，多个合作进程在同一锁上竞争，忙时立即失败。符号链接、非普通目标和输入文件别名会被拒绝。持锁后回收同目标、私有且符合工具命名和类型的暂存文件，从头重新处理。重跑时使用相同的输出文件名拼写。

编码回读暂存容器，执行完整解码并核对像素摘要。解码和局部读取先完成各自验证，再分块回读暂存像素核对长度及摘要。随后同步暂存文件、原子替换并同步父目录。替换前失败保留旧字节。`commit-unconfirmed` 表示替换已执行而父目录同步失败。此时可用 `verify` 核对容器摘要，或将原始像素输出的长度和 SHA-256 与预期核对，再决定是否重跑。实际 SIGKILL 测试覆盖同步暂存完成、替换之前的进程中断。断电后的持久性取决于文件系统和存储设备的同步语义。

## 离线验证

```sh
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/ptil-report
python3 -B tools/verify_crop.py --report-dir /tmp/ptil-crop-report
```

`tools/verify_crop.py` 先运行全部单元测试（含 `tests/test_crop.py` 的损坏变体、单像素裁片、短读与发布前 SIGKILL 重跑），再按种子 314159 的混合负载（每进程两张平坦灰度、两张渐变 RGB、两张随机 RGB，原图 257×193，统一从 (190,61) 裁 67×132 到右下边缘）在两个独立 fork 进程中执行预热一轮、实测三轮（每轮全新工作目录），用读取跟踪器核对每次导出的读入字节与实际读取范围（单次最多 48,447 字节，随机 RGB 恰为 48,447），并逐字节核对裁片像素、裁片全量验证和新块坐标（含右下角 3×4 残块）的 `tile` 读取。末行输出 `systems-crop-v1` JSON。

验证脚本在内存中编译 Python 源文件，运行完整测试和四轮双进程负载，并在末行输出 `systems-baseline-v1` JSON。完整测试及工作进程 stdout/stderr、退出状态、输入摘要和各轮值均写入 JSON。指定外部证据目录可另存报告及 SHA-256。标准报告末行也可由执行器直接持久捕获。运行工作区均在临时目录。执行机上的 RSS 由控制器使用 `wait4` 回收每个工作 PID 时取得。报告标明实际执行环境，目标 Runner 的绝对性能需在该环境单独测量。

第三方实现所需布局见 [FORMAT.md](FORMAT.md)。
