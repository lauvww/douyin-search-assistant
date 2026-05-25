# 抖音搜索与下载助手

一个面向 Windows 的抖音素材采集桌面工具。

它的目标很明确

- 输入关键词搜索抖音视频
- 可选参考视频做二次筛选
- 复用可见 Edge 会话完成登录和验证
- 按关键词与时间戳归档下载结果
- 给普通用户提供可直接操作的 GUI，而不是命令行流程

## 当前定位

这个仓库保存的是源码、打包脚本和说明文档。

不会进入仓库的内容

- 本地 `.env`
- 虚拟环境 `.venv/`
- 浏览器资料目录 `.edge_profile_auto/`
- 下载结果 `Videos/`
- 运行记录 `logs/`
- 问题工件 `artifacts/`
- 打包产物 `build/`、`dist/`
- 调试导出目录 `output/`、`调试日志/`

## 核心流程

```text
关键词 / 参考视频输入
→ 打开或复用可见 Edge
→ 用户手动完成登录、滑块或验证码
→ 采集抖音搜索结果候选
→ 黑名单过滤
→ 内容相关性排序
→ 有参考视频时做画面相似度增强
→ 下载视频并按关键词归档
```

## 入口结构

- `douyin_search_assistant.py`：桌面入口
- `douyin_search_gui.py`：GUI 主程序
- `douyin_video_pipeline.py`：采集、筛选、下载主流程
- `project_config.py`：运行路径、配置、安装与目录初始化
- `安装项目环境.cmd`：初始化本地运行环境
- `双击打开抖音搜索.cmd`：双击启动入口
- `build_exe.cmd` / `build_exe.ps1`：打包单文件 exe
- `douyin_search_assistant.spec`：打包配置
- `用户使用说明.md`：面向最终使用者的操作说明

## 本地运行

前置条件

- Windows 10/11
- Python 3.10+
- 已安装 Microsoft Edge

步骤

1. 运行 `安装项目环境.cmd`
2. 运行 `双击打开抖音搜索.cmd`
3. 或直接运行 `python douyin_search_assistant.py`

## 打包 exe

1. 先完成环境安装
2. 运行 `build_exe.cmd`
3. 打包结果输出到 `dist/`

程序支持两种运行形态

- 源码模式：默认使用项目目录内的数据目录
- exe 模式：首次启动优先安装到 `D:\抖音视频下载助手`

## 配置方式

仓库里保留的是 `.env.example`。

如果你需要预设本地参数，可以复制一份

```powershell
Copy-Item .env.example .env
```

不复制也可以运行，程序会使用内置默认值。

GUI 中保存配置后，会写回本地 `.env`。

## 运行边界

这个项目做的是“用户可见、可恢复”的采集流程，不做下面这些事情

- 不绕过登录、滑块、验证码或安全验证
- 不做完全无人值守风控绕过
- 不把主流程做成某个单独商品词的专项脚本

## 依赖安装

核心依赖已经写入 `requirements.txt`。

```text
yt-dlp
opencv-python-headless
numpy
Pillow
playwright
rapidocr-onnxruntime
```

## 补充文档

- `用户使用说明.md`
- `AGENTS.md`