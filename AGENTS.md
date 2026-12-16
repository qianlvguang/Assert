# Assert 工作约定

> 本仓库为公开仓，完整 vault/ 保持本地存储，IP 参考图通过 [asset_vault.py](scripts/asset_vault.py) 和显式来源清单交付。`vault/` 保存原图和版本，每次 `IP-Flywheel-DLC` 更新后同步入库，IP 主库与增量包维护档案和引用。

先遵循上层工作区约定。本项目负责标准参考图片采集、身份映射、文件校验与验收。

- 脚本放 `scripts/`，用 `Path(__file__).resolve().parents[1]` 定位项目根目录。
- 使用本项目 `.venv`，依赖写入 `requirements.txt`；不能借用其他项目的环境、源码或图片目录。
- 不导入相邻项目模块，不建跨项目软链接，不自动向其他项目写文件。
- 外部消费者通过显式文件包接入，图片路径相对交付资源根目录。
- `.legacy/` 只保存历史迁移归档，禁止作为运行时资源回退；原始 JSONL 和原始清单保留。
- 新体育补图构建结果写入 `output/`，新标准图写入 `assets/standard_images/`；大体积图片不自动加入版本控制。
- 修改脚本后运行 `.venv/bin/python -m py_compile scripts/*.py`；构建器改动还需运行离线 `--build-pack` 并验证输出图片引用。
- 不把完整性校验、元数据身份核对、抽样视觉检查等同于全量图片验收。
