# Subtitle Scout

Subtitle Scout 是一个本地字幕补全工具：从“我这个季目录缺字幕”开始，到“每一集旁边都有一份同名 `.chs.ass`”结束。

它的原则是：确定性脚本做文件操作，LLM 只在命名混乱时做兜底判断。用户自己配置 LLM，项目不内置任何 key。

## 快速开始

```bash
cd /Users/cheemtain/Documents/Projects/subtitle-scout
cp .env.example .env

# 只检查一季目录是否一集一字幕
python -m subtitle_scout verify "/Users/cheemtain/Documents/光鸭云盘/Season 04"

# 搜 SubHD
python -m subtitle_scout subhd-search "进击的巨人 第四季"

# 下载 SubHD 字幕条目，sid 是 /a/<sid> 里的 id
python -m subtitle_scout subhd-download qTUlN3 --out .subtitle-scout/downloads

# 把字幕包应用到某一季目录，先 dry-run
python -m subtitle_scout apply "/path/to/Season 04" .subtitle-scout/downloads/S04_Part1.7z --dry-run
```

## 一条龙流程

`complete` 会扫描目录、搜索 SubHD、下载候选、解压、匹配、复制重命名并校验：

```bash
python -m subtitle_scout complete \
  "/Users/cheemtain/Documents/光鸭云盘/Season 04" \
  --query "进击的巨人 第四季" \
  --dry-run
```

确认报告没问题后去掉 `--dry-run`。

## LLM 配置

复制 `.env.example` 为 `.env`，填写：

```env
SUBTITLE_SCOUT_LLM_BASE_URL=https://api.openai.com/v1
SUBTITLE_SCOUT_LLM_MODEL=gpt-4.1-mini
SUBTITLE_SCOUT_LLM_API_KEY=你的 key
```

也可以用 DeepSeek、通义、Ollama 等 OpenAI-compatible 服务。未配置时工具仍可运行，只是不会让 LLM 帮忙判断模糊匹配。

## 工作方式

1. 扫描视频文件：`.mkv/.mp4/.m4v/.avi`。
2. 提取集号：优先识别 `[01]`、`S04E01`、`E01` 这类模式。
3. 下载字幕包：SubHD 的页面下载 API。
4. 解压字幕：调用系统 `bsdtar`，不强制安装 Python 解压库。
5. 匹配字幕：按字幕文件名里的集号/总集号推断。
6. 复制字幕：生成 `视频同名.chs.ass`，默认不覆盖已有字幕。
7. 校验结果：每个视频是否有一份同名字幕。

## 注意

- 这个工具只处理字幕，不查找或下载视频片源。
- 默认不会覆盖已有字幕，除非显式加 `--overwrite`。
- `complete` 遇到低置信度候选时会优先停下来报告；配置了 LLM 才会尝试自动判断。

