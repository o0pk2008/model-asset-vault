# AI 接入说明

外部 AI 可以用它手上的图片，在资产库里找到对应的 3D 模型并下载。平台本身不运行 AI：平台提供搜索结果和带编号的拼图，对比和挑选由调用方的 AI 完成，所以调用方的 AI 必须能看图。

## 开通

管理员在后台「AI 接入」新建密钥。密钥只显示一次，数据库只保存它的哈希值。密钥可以查看和下载所有项目空间的已完成模型，不能新增、修改或删除。删除密钥后立即失效。

## MCP

- 地址：`https://model-asset-vault.vercel.app/api/mcp`（Streamable HTTP）
- 认证：请求头 `Authorization: Bearer <密钥>`

```json
{
  "mcpServers": {
    "polymodel-vault": {
      "type": "http",
      "url": "https://model-asset-vault.vercel.app/api/mcp",
      "headers": { "Authorization": "Bearer <密钥>" }
    }
  }
}
```

| 工具 | 作用 |
| --- | --- |
| `get_library` | 标签、分类、项目空间和各自的模型数量 |
| `search_models` | 按词搜索，返回模型信息和一张拼图；拼图里每个模型标有 ID，每页 24 个；不填词则浏览全部 |
| `view_models` | 放大查看最多 6 个候选模型的参考照片和成品截图 |
| `get_download_link` | 获取 GLB 临时下载链接，默认优化版，没有优化版时返回原版 |

典型流程：看目标图片 → `get_library` 了解有哪些标签 → `search_models` 缩小范围 → `view_models` 对比候选 → `get_download_link` 下载。连接后这套步骤会自动告诉 AI。

## HTTP 接口

与 MCP 功能相同，认证方式相同。OpenAPI 说明：`/api/ai/openapi.json`（无需密钥）。

| 接口 | 返回 |
| --- | --- |
| `GET /api/ai/library` | 标签、分类、项目空间 |
| `GET /api/ai/models?query=沙发 双人&project_id=&page=1` | 模型列表（JSON，含图片链接） |
| `GET /api/ai/models/sheet?...` | 同一搜索条件的拼图（JPEG） |
| `GET /api/ai/models/{id}` | 单个模型信息 |
| `GET /api/ai/models/{id}/image` | 参考照片和成品截图并排（JPEG） |
| `GET /api/ai/models/{id}/download?version=optimized` | 下载链接；加 `redirect=1` 直接跳转到文件 |

## 搜索规则

- 多个词用空格分开，匹配任意一个词就会返回，匹配的词越多越靠前。
- 搜索名称、编号、分类、标签和说明。英文词会按后台「术语翻译」对应到中文标签。
- 没有标签的模型只能靠浏览找到，给模型补全标签能明显减少 AI 要看的图片数量。
