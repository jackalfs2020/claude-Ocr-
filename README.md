# Claude-Ocr（Folio-OCR 智谱 API 版）

基于 **智谱 GLM-OCR 云端 API** 的三栏文档 OCR 工作台，无需本地 Ollama/GPU，配置 API Key 即可使用。

- 原项目：[Folio-OCR](https://github.com/jackalfs2020/Folio-OCR)（Ollama 本地版）
- 本仓库：改造为调用 [智谱开放平台](https://open.bigmodel.cn/) 的 `layout_parsing`（GLM-OCR）接口

## 功能

- 支持 PNG、JPG、GIF、BMP、PDF（多页）
- 三栏布局：页面缩略图 | 图片预览 | OCR 结果
- 批量 OCR、编辑、导出 .md / .txt / .docx
- SQLite 持久化，多文档管理
- 全文搜索、段落重排（Reflow）

## 快速开始

### 1. 获取 API Key

1. 注册 [智谱开放平台](https://open.bigmodel.cn/)
2. 创建 API Key

### 2. 本地运行

```bash
git clone https://github.com/jackalfs2020/claude-Ocr-.git
cd claude-Ocr-

cp .env.example .env
# 编辑 .env，填入 GLM_API_KEY=你的Key

pip install -r requirements.txt
python server.py
```

浏览器打开 **http://localhost:3000**

### 3. Docker 运行

```bash
cp .env.example .env
# 编辑 .env，填入 GLM_API_KEY

docker compose up -d
```

访问 http://localhost:3000

## 配置说明

`.env` 示例：

```env
GLM_API_KEY=your_api_key_here
GLM_API_BASE=https://open.bigmodel.cn/api/paas/v4
GLM_MODEL=glm-ocr
```

- `GLM_API_KEY`：必填，智谱 API Key  
- `GLM_API_BASE`：可选，默认智谱公网地址  
- `GLM_MODEL`：可选，默认 `glm-ocr`

## 与原版对比

| 项目       | 原版（Ollama） | 本版（智谱 API）   |
|------------|----------------|--------------------|
| 部署       | Docker + Ollama + 2GB 模型 | `pip install` + `.env` |
| 硬件       | 推荐 GPU       | 无要求             |
| 离线       | 支持           | 需联网             |
| 费用       | 电费/硬件      | 按量计费（约 0.2 元/百万 Tokens） |

## License

MIT
