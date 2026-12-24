# 图片记忆直接写入

安装 `.[multimodal,embed]`，预先创建导入目录和持久 KV 数据目录，下载本地 CLIP 权重并固定 revision。
统一配置见 config_multimodal.yml，图片 OCR 与视觉查询共用同一图片流水线。
配置 MEDIA_IMPORT_ROOT、MEDIA_DATA_ROOT、IMAGE_MODEL/BASE_URL/API_KEY、
EMBEDDER_MODEL/BASE_URL/API_KEY、IMAGE_CLIP_PATH/REVISION；其余模态模型参数见 YAML 注释。
图片始终使用单图 KV 版本真源；原始 Excel 不由此流水线解析，不要把密钥写入文档或命令输出。

```python
from jiuwen_memory.api import Modality

units = api.add(image_uri, scope, Modality.IMAGE, security=security)
unit, = units
original = api.media_resources.image.original(unit.source_ref, scope,
    media_revision=unit.system_metadata["media_revision"], security=security)
```

等待原生列表，不创建摄入任务。保存同一路径的新图后重新 add，ID 保持、revision 更新；
同摘要重试不调用模型。system_metadata.expected_revision 可用于显式版本前提，冲突先回读。
跨 Scope 导入、本机路径权限、模型输出预算和存储容量错误直接传播，不盲目重试。
原始 .xlsx/.xls 选择 DOCUMENT 且需要专用解析器，截图选择 IMAGE。

```powershell
python -m scripts.validate_image_document --config examples/config_multimodal.yml
pytest tests/unit/common/test_image_normalizer.py tests/unit/storage/test_media_revisions.py -m unit --durations=20
pytest tests/integration/ingest/test_image_revision_pipeline.py --durations=20
```

验证脚本只校验配置和必要环境变量；真实写入通过显式 `--image` 开启，使用本机可信 SDK
认证，不输出原图、完整正文或密钥。具名参数与迁移决策见 [图片记忆设计](../docs/features/construction/F05-construction-spec-multimodal-design.md#图片记忆接入)。
