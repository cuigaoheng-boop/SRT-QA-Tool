# SRT QA Tool — 字幕质检工具

对 SRT 字幕做拼写、语法、与剧本对照、与音频对照的全自动质检，输出 PDF + CSV 报告供编辑/校对老师在 Premiere 里逐条处理。

---

## 🆕 桌面 App 版（最推荐 · 给不会编程的同事）

> **零代码、零终端、双击即用。** 自动管理项目、缓存和报告。

### Mac：打包 `.dmg`

```bash
./build_dmg.sh        # 约 2 分钟
```

产物：`dist/SRT-QA-Tool-1.0.dmg`（拷到最外层发给同事）。

### Windows：打包 `.zip`（必须在 Windows 电脑上跑）

```bat
双击我·Windows打包.bat
```

产物：`SRT-QA-Tool-1.0-Windows.zip` → 解压后双击 `SRT-QA-Tool.exe`。

> 不能在 Mac 上打出 Windows 版（PyInstaller 不支持交叉编译）。

### 同事拿到安装包后：

**Mac（.dmg）**
1. 拖到「应用程序」
2. **首次打开**：右键 → 打开 → 仍要打开
3. **首次运行会下载 Whisper 模型**（约 500 MB），之后秒开

**Windows（.zip）**
1. 解压到任意文件夹
2. 双击 `SRT-QA-Tool.exe`（若 SmartScreen 拦，点「更多信息 → 仍要运行」）
3. 首次同样会下载 Whisper 模型

### 界面分 4 块（顶部 Tab 切换）：

| Tab | 用途 |
|---|---|
| **项目库** | 列出历史项目卡片，点「运行」重跑、「打开 PDF」看报告 |
| **新建项目** | 拖入 SRT / PDF / WAV 三个文件 → 填项目名 → 点「开始质检」 |
| **缓存** | 看每个 Whisper 转写缓存的大小，选中删除 |
| **设置** | 改默认 Whisper 模型 / 语言 / 帧率 / 启用项 |

所有项目档案、报告、缓存都存在：
```
~/Library/Application Support/SRT-QA-Tool/
├── projects/         # 项目 .qaproj
├── reports/          # PDF + CSV
└── .whisper_cache/   # Whisper 转写缓存
```

### 开发模式启动（不打包，调代码用）

```bash
./run_gui.sh
```

---

## 给同事的「起手三步」（终端版，仍然可用）

### 第一步：装环境（一次性，10 分钟）

```bash
git clone <repo-url> SRT_QA_Tool
cd SRT_QA_Tool

# 创建虚拟环境
python3 -m venv venv
source venv/bin/activate     # macOS/Linux
# venv\Scripts\activate      # Windows

# 装依赖
pip install -r requirements.txt
```

### 第二步：跑第一集（首次约 5 分钟，含 Whisper 模型下载 + 转写）

**不要复制源文件！** 直接传服务器路径即可，工具只读不写。

```bash
python script_qa.py \
    "/Volumes/服务器/项目/SUB/EP01-20.srt" \
    "/Volumes/服务器/项目/剧本.pdf" \
    --audio "/Volumes/服务器/项目/MASTER/EP01-20.wav" \
    --csv  reports/ep01-20.csv \
    --pdf  reports/ep01-20.pdf \
    --project-name "项目名·EP01-20" \
    --save-project projects/ep01-20.qaproj   # ← 把这次配置存档
```

跑完会得到：
- `reports/ep01-20.pdf` — 客户/老师看的可分享报告
- `reports/ep01-20.csv` — Pr 里按时间码定位用
- `projects/ep01-20.qaproj` — 800 字节的项目档案，记录所有路径/参数

### 第三步：下次秒载（用项目档案）

```bash
python script_qa.py --project projects/ep01-20.qaproj
```

源文件路径/输出位置/所有参数都自动加载，10 秒命中 Whisper 缓存直接跑。

---

## 磁盘占用

工具的工作区**只存元数据**，不复制媒体文件：

| 目录 | 内容 | 大小 |
|---|---|---:|
| `reports/` | PDF + CSV 报告 | ~1 MB / 集 |
| `projects/` | `.qaproj.json` 项目档案 | ~1 KB / 集 |
| `.whisper_cache/` | Whisper 转写结果（JSON） | ~150 KB / 集 |
| `source_files/` | 仅保留小文件（如剧本 PDF）| 可空 |

**100 集 × 1 年 ≈ 150 MB 工作区**。所有 GB 级的 WAV/MP4 都留在服务器盘。

### 缓存管理

```bash
python script_qa.py --cache-info             # 看缓存占多少
python script_qa.py --cache-cleanup --days 90 --force  # 删 90 天前的缓存
python script_qa.py --cache-cleanup --force          # 全删
```

Whisper 缓存用「音频内容指纹」作 key（size + 前 64KB md5），所以**同一段音频换路径/换名字都能命中缓存**，不会因为服务器盘换盘符就重新转写。

---

## 输出报告读法

### PDF 首页：优先修正清单（按问题类型分组）

字幕老师按类别批量做：
- **F 类·相邻字幕断句残留** — 删前一条尾巴
- **A 类·与剧本字符级不符** — 核对剧本撇号/冠词
- **B 类·拼写错误** — 直接按建议替换
- **C 类·语法错误** — 看建议
- **D 类·标点 / 大小写**
- **漏字幕** — 补译

ASR 衍生的（字幕错听 / 三方不符 / 时间码偏移）在后面环节，因为 Whisper 不 100% 准确，需戴耳机复核。

### CSV：Pr 工作面板

按 `Pr_In` 列时间码定位 Premiere 时间线，列含：
- `Type` / `Severity` — 问题分类 + 严重度
- `SRT_#` — SRT 序号
- `SRT_Text` / `Audio_Actual` / `Script_Text` — 三方对照
- `Note` — 具体修改建议
- `Frame_Shift` — 时间码需后/前移多少帧

---

## CLI 参数

```bash
# 必填
python script_qa.py SRT PDF [--audio WAV]
# 或
python script_qa.py --project FOO.qaproj

# 推荐组合（默认即开）
--rms --proofread --style claude --whisper-prompt

# 输出
--csv reports/x.csv
--pdf reports/x.pdf
--project-name "项目名"

# 进阶
--model {tiny|base|small|medium|large-v3}    # 提交客户报告前可用 medium 重跑
--no-whisper-prompt                            # 关闭剧本人名提示词
--no-rms / --no-proofread                      # 关掉某项
--extra-words "Lucca,Nero,Cassandra"           # 加专有名词到白名单
--fps 24                                       # 视频帧率（默认 23.976）

# 缓存
--cache-info                                   # 列缓存
--cache-cleanup [--days N] [--force]           # 清缓存
```

---

## 项目档案（.qaproj.json）

每个 SRT/PDF/音频组合存一个 ~800 字节的 JSON，包括：
- 三个源文件的绝对路径
- ASR 配置（模型/语言/prompt）
- 检查项开关（RMS/proofread）
- 输出路径
- 创建时间

未来封装 UI 时，这个文件就是「项目库」的天然数据源：双击 `.qaproj` 即可打开重跑。

---

## 已知限制

1. **macOS 服务器盘需挂载**：跑之前确保 `/Volumes/...` 能访问
2. **Whisper 首次需下载模型**：~500 MB（small），后续秒载
3. **PDF 剧本解析**：依赖 PDF 是文本可选的，扫描件需先 OCR
4. **运行速度**：32 分钟音频，small 模型 CPU ~1.5 分钟（M1/M2 Mac）
