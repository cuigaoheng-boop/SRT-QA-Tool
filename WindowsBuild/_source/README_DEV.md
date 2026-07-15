# SRT 字幕质检工具 — 开发者文档

> 给"未来的我 / 接手维护的同事"看的速查清单。
> 终端用户的安装步骤见 `scripts/INSTALL.txt`。

## ⭐ 最简单的用法：双击 `双击我·开发控制台.command`

最外层有个 `双击我·开发控制台.command` 文件，**双击即可弹出菜单**：

1. **预览改动效果** — 改完代码直接跑，不用打包，30 秒看到效果
2. **重新打包 DMG** — 改完代码出新版 DMG 自动替换最外层旧包
3. **重建 Python 环境** — venv 坏了/丢了用这个
4. **打开源代码文件夹** — 直接跳到 `_source/`

第一次双击时如果 `venv/` 不存在，会自动建好并装依赖（约 3-8 分钟，需联网）。

下面是各种命令的手动操作方式（不用看也能维护）。

## 目录结构

```
SRT_QA_Tool/
├── SRT-QA-Tool-1.0.dmg              ← 给同事的 Mac 安装包
├── SRT-QA-Tool-1.0-Windows.zip      ← 给同事的 Windows 安装包（在 Win 上打出来）
├── 双击我·开发控制台.command         ← Mac 开发入口
├── 双击我·Windows打包.bat           ← Windows 打包入口（必须在 Win 上跑）
└── _source/                          ← 整个工程源代码（你现在看的）
    │
    ├── 主程序模块（7 个 .py）
    │   ├── qa_gui.py             # PySide6 GUI 主入口
    │   ├── script_qa.py          # 三方对比主控（SRT/PDF/音频）+ CLI
    │   ├── audio_qa.py           # Whisper 转写 + 缓存 + 时间轴检测
    │   ├── audio_rms.py          # 非 ASR 的 RMS 能量分析（交叉验证）
    │   ├── text_qa.py            # 文本层规则检查（专有名词、断句等）
    │   ├── text_proofread.py     # 拼写 / 语法 / 标点 / 字符级 diff
    │   └── pdf_report.py         # PDF 报告生成（reportlab）
    │
    ├── 工程配置
    │   ├── requirements.txt      # Python 依赖
    │   ├── srt-qa-tool.spec      # PyInstaller 打包配置（mac / Win 共用）
    │   └── README.md             # 旧的用户向 README
    │
    ├── 打包 / 运行脚本
    │   ├── build_dmg.sh          # ⭐ Mac 一键打包 .app + 签名 + 出 DMG
    │   ├── build_windows.bat     # ⭐ Windows 一键打包 .exe + zip
    │   └── run_gui.sh            # 本地 dev 运行（不打包）
    │
    ├── assets/                   # 应用图标资源
    │   ├── app_icon.icns         # macOS 图标
    │   ├── app_icon.ico          # Windows 图标
    │   ├── app_icon.iconset/     # 多尺寸 PNG
    │   ├── app_icon_1024.png     # 1024x1024 主图
    │   └── app_icon_src.png      # 原始素材
    │
    ├── scripts/
    │   ├── INSTALL.txt           # ⭐ Mac DMG 里的安装说明
    │   ├── INSTALL_WINDOWS.txt   # ⭐ Windows zip 里的安装说明
    │   ├── entitlements.plist    # Hardened Runtime 授权（codesign 用）
    │   └── make_icon.py          # 从 PNG 生成 .icns 的小脚本
    │
    └── venv/                     # Python 虚拟环境（≈ 1.9 GB；别签入 git）
```

## Windows 版怎么出

> **重要**：PyInstaller **不能**在 Mac 上交叉编译出 Windows `.exe`。
> 必须把整个 `SRT_QA_Tool` 文件夹拷到一台 Windows 电脑上打包。

1. Windows 上安装 [Python 3.11 或 3.12](https://www.python.org/downloads/windows/)，勾选 **Add python.exe to PATH**
2. 把本文件夹拷过去（U 盘 / 网盘都行）
3. 双击最外层 **`双击我·Windows打包.bat`**
4. 等它装依赖 + 打包（首次约 10–20 分钟，需联网）
5. 完成后最外层会出现 **`SRT-QA-Tool-1.0-Windows.zip`**
6. 把 zip 发给 Windows 同事 → 解压 → 双击 `SRT-QA-Tool.exe`

用户数据落在：`%APPDATA%\SRT-QA-Tool\`

## 常用命令

```bash
cd _source

# 本地 dev 运行（改完代码立刻看效果）
./run_gui.sh

# 一键重新打包出 DMG（产物在 dist/SRT-QA-Tool-1.0.dmg）
./build_dmg.sh
# 完事后把 dist/SRT-QA-Tool-1.0.dmg 复制到顶层覆盖旧的安装包

# 仅跑 CLI（终端模式）
source venv/bin/activate
python script_qa.py path/to.srt path/to.pdf --audio path/to.wav --pdf out.pdf

# 查看 Whisper 缓存
python script_qa.py --cache-info

# 清 Whisper 缓存
python script_qa.py --cache-cleanup
```

## 用户运行时数据落在哪？

不是 `_source/` 里！应用启动后用各系统标准路径：

**macOS**
```
~/Library/Application Support/SRT-QA-Tool/
├── projects/              # 每次跑的 .qaproj 档案
├── reports/               # CSV + PDF 报告
├── .whisper_cache/        # Whisper 转写结果缓存（按音频指纹 key）
├── settings.json          # 默认设置（model / language / fps / 复选项）
└── reports/*.error.log    # 失败的项目独立日志
```

**Windows**
```
%APPDATA%\SRT-QA-Tool\     （通常是 C:\Users\<用户名>\AppData\Roaming\SRT-QA-Tool\）
├── projects\
├── reports\
├── .whisper_cache\
└── settings.json
```

## 打包流程做了哪些防 Gatekeeper 处理

| 防御点 | 实现位置 | 解决什么 |
|---|---|---|
| `xattr -cr` 去隔离 | `build_dmg.sh` | 防"已损坏"红字 |
| `codesign --deep --force --sign -` Ad-hoc 签名 | `build_dmg.sh` | 防"已损坏" |
| `--options runtime` Hardened Runtime | `build_dmg.sh` | 接近正式签名 |
| `entitlements.plist` 授权 | `scripts/entitlements.plist` | 允许 JIT / 未签名内存 / 文件读写 / 网络 |
| `NS***UsageDescription` 隐私描述 5 条 | `srt-qa-tool.spec` 里的 `info_plist` | macOS 14+ 访问外部卷/桌面/文档/下载/网络盘必填 |
| 签名后再签 DMG | `build_dmg.sh` | DMG 本身也带签名 |

> 想完全消掉"右键打开"那一步 → 需要 Apple Developer 账号（$99/年）+ `notarytool` 公证。

## 关键 Python 依赖（坑过的）

| 库 | 注意 |
|---|---|
| `faster-whisper` 1.2.1+ | 提供 `BatchedInferencePipeline`（未来加速可启用） |
| `ctranslate2` | faster-whisper 的引擎，跟着自动装 |
| `PySide6` | UI 框架，注意打包时 spec 里要 exclude 用不上的子模块 |
| `reportlab` | PDF 报告，中文字体走系统 PingFang |
| `pdfplumber` | 剧本 PDF 解析 |
| `pyspellchecker` | 拼写检查，字典是 .gz |
| `librosa` / `soundfile` | RMS 分析读 WAV |
| `imageio-ffmpeg` | 自带 ffmpeg 二进制，不依赖 brew |

## 改完代码 → 出新版 DMG 的标准流程

```bash
cd _source
# 1. 改完代码后本地 dev 测一遍
./run_gui.sh

# 2. 测好了打包
./build_dmg.sh

# 3. 用新 DMG 覆盖顶层
cp dist/SRT-QA-Tool-1.0.dmg ../SRT-QA-Tool-1.0.dmg

# 4. 可选：清打包临时文件
rm -rf build dist
```

## 版本号在哪改

- `srt-qa-tool.spec` 里的 `CFBundleVersion` / `CFBundleShortVersionString`
- `build_dmg.sh` 里的 `VERSION="1.0"`
