# OCR 工作台（智谱 GLM-OCR 云端 API 版）

基于 **智谱 GLM-OCR 云端 API** 的三栏文档 OCR 工作台，无需本地 GPU，配置 API Key 即可使用。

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
cp .env.example .env
# 编辑 .env，填入 GLM_API_KEY=你的Key

pip install -r requirements.txt
python server.py
```

浏览器打开 **http://localhost:3000**

### 3. Docker 运行

```bash
cp .env.example .env
docker compose up -d
```

### 4. Zeabur 部署

1. 打开 [Zeabur](https://zeabur.com)，用 GitHub 登录
2. 新建项目 → 从 GitHub 导入
3. 在服务环境变量中添加 `GLM_API_KEY`
4. 部署完成后开启公网访问

## 配置

`.env` 示例：

```env
GLM_API_KEY=your_api_key_here
GLM_API_BASE=https://open.bigmodel.cn/api/paas/v4
GLM_MODEL=glm-ocr
```

## License

MIT
