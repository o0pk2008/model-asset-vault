# AI 接入说明

外部 AI 可以用它手上的图片，在资产库里找到对应的 3D 模型并下载；有制作权限的 AI 还可以领取待制作任务，把做好的模型交回平台。平台本身不运行 AI：平台提供搜索结果和带编号的拼图，对比和挑选由调用方的 AI 完成，所以调用方的 AI 必须能看图。

## 开通

管理员在后台「AI 接入」新建密钥，并选择权限：

- **只读**：查看和下载所有项目空间的已完成模型。
- **模型制作**：另外可以领取待制作任务、上传高清处理图和 GLB、标记完成或报告失败。不能新建、编辑或删除其他资产，也不能改资产的名称、说明等信息。

密钥只显示一次，数据库只保存它的哈希值。删除密钥后立即失效，它领取中的任务也会立即释放。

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

## 模型制作（需要模型制作权限）

待制作任务就是状态为「待制作」、还没有 GLB 的资产，任务 ID 就是资产 ID。只有模型制作密钥能看到下面的工具。

| 工具 | 作用 |
| --- | --- |
| `list_pending_tasks` | 待制作任务列表，最早创建的在前，每页 24 个。默认不含别的 AI 正在做的和已标记为无法制作的 |
| `get_task_detail` | 原始参考照片（图片和原图链接）、资产 ID、名称和制作要求 |
| `claim_task` | 领取任务，2 小时内别的 AI 不能领取；再次调用可续期，过期后别人可以领取 |
| `upload_enhanced_image` | 获取高清处理图的上传表单（png / jpg / webp） |
| `upload_glb` | 获取 GLB 的上传表单 |
| `complete_task` | 把已上传的 GLB（必须）和高清处理图（可选）存入资产，状态变为「已完成」 |
| `report_task_error` | 记录失败原因并释放任务。`retryable=false` 表示无法制作，默认不再出现在列表中 |

流程：`list_pending_tasks` → `get_task_detail` → `claim_task` → 制作 → `upload_enhanced_image` / `upload_glb` 拿到上传表单并上传文件 → `complete_task`。做不出来就 `report_task_error`。

- 文件不经过 MCP 传输：上传工具返回一个已签名的表单（1 小时内有效），用 `multipart/form-data` 按顺序提交全部字段，文件放最后。返回结果里附有现成的 curl 命令。
- 上传后资产不会马上改变，调用 `complete_task` 时才保存。同一类文件重新上传会替换上一次的。
- 完成后资产的制作方式记为 AI，制作人为密钥名称，`ai_tool` 记录所用的工具。高清处理图显示在资产详情里。
- 资产列表的状态下方会显示「AI 制作中」「AI 制作失败，可重试」或「AI 无法制作」，鼠标悬停可看原因。
- 有人在网页上先上传了 GLB，AI 再提交会被拒绝。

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

模型制作接口（需要模型制作权限）：

| 接口 | 作用 |
| --- | --- |
| `GET /api/ai/tasks?project_id=&page=1&include_claimed=1&include_failed=1` | 待制作任务列表 |
| `GET /api/ai/tasks/{id}` | 任务详情 |
| `POST /api/ai/tasks/{id}/claim` | 领取或续期 |
| `POST /api/ai/tasks/{id}/uploads` `{"kind": "glb" 或 "enhanced", "filename": "..."}` | 上传表单 |
| `POST /api/ai/tasks/{id}/complete` `{"ai_tool": "..."}` | 完成 |
| `POST /api/ai/tasks/{id}/error` `{"reason": "...", "retryable": true}` | 报告失败 |

## 搜索规则

- 多个词用空格分开，匹配任意一个词就会返回，匹配的词越多越靠前。
- 搜索名称、编号、分类、标签和说明。英文词会按后台「术语翻译」对应到中文标签。
- 没有标签的模型只能靠浏览找到，给模型补全标签能明显减少 AI 要看的图片数量。
