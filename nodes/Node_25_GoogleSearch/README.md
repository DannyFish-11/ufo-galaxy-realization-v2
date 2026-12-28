# Node_25_GoogleSearch

Google 搜索集成节点，配了 Google 密钥走 Custom Search API,没配走不用密钥的共用搜索(core/web_search.py)。

## 端口
8026

## 环境变量
- `GOOGLE_API_KEY`: Google Custom Search API Key（可选）
- `GOOGLE_CSE_ID`: Custom Search Engine ID（可选）

## API
- `GET /health` - 健康检查
- `GET /status` - 节点状态
- `POST /search` - Google 搜索
- `POST /search/images` - 图片搜索（需要 API Key）
