# 在 ModelScope AMD Notebook 训练股票排序 Transformer

这是离线实验入口，不连接云数据库，不会覆盖线上模型。以下本机命令在 StockAnalysisSystem/python-services/stock-analysis-app 执行，每行独立。使用项目原来可运行的 Python（3.11/3.12，含 PyArrow、SQLAlchemy、MySQL 驱动、TA-Lib 等）。不要把 .env、数据库备份、日志、账户、Git 仓库上传。仅在有权将行情用于该环境时上传到自己的私有工作区。

## 1. 本地导出与打包

先用下列命令生成代码包，以及可选的 20 股小样本。正式全市场用第三条，不加 --limit。输出必须是新路径。

~~~powershell
python -m cloud_training.pack ../../.runtime/ms-code.zip
python scripts/export_training_parquet.py --out ../../.runtime/ms-small --limit 20
python scripts/export_training_parquet.py --out ../../.runtime/market
~~~

本机 .env 和 TRAINING_CALENDAR_FILE 沿用原配置；需要时加 --calendar 指向项目的 SSE 日历 JSON。按 READY 的 stock_features_v2 构建和源数据校验，不自动采集或改库。全量建议避开夜间切换；若版本改变或校验失败，核对来源后改新输出目录重试。只有生成 manifest.json 才代表完成。保存控制台的两个 SHA256。代码包不含数据。上传时可将整个 market 目录压缩成 zip，也可分批上传其内的全部文件，小样本上传时同样命名为 market。切换数据用另一套工作目录。

## 2. 进入魔搭

选择带 PyTorch 的 AMD ROCm Notebook，在控制台确认挂载目录、配额、剩余时长及单次运行限制。以下以挂载目录内新建的 stock 目录为当前目录。上传 ms-code.zip 和 market/，不要放在公开数据集。终端执行：

~~~bash
sha256sum ms-code.zip market/manifest.json
python -m zipfile -e ms-code.zip .
python -c "import sys,torch; print(sys.version,torch.__version__,torch.version.hip,torch.cuda.is_available()); assert torch.version.hip and torch.cuda.is_available(); print(torch.cuda.get_device_properties(0))"
python -m pip install -r cloud_training/requirements.txt
python -m pip check
df -h .
~~~

核对本地摘要；Python 3.11/3.12、PyTorch 2.6+。切勿装 CUDA 版 torch 或覆盖 ROCm 镜像。若 TA-Lib 无 wheel，换支持的 Python 镜像；LightGBM 需要系统 libgomp。确认实际个人配额能放下数据、特征缓存和断点，不单看 df。目录结构应是 stock/{analysis,cloud_training,config,data_processor,market}。可直接打开 cloud_training/modelscope.ipynb 按顺序执行，或按下节用终端，二选一。

## 3. 首步测速、正式运行与中断

~~~bash
export OMP_NUM_THREADS=12 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
python -u -m cloud_training.train_transformer --data market --out run01 --workers 8 --epochs 50 --stop-after 1
python -u -m cloud_training.train_transformer --data market --out run01 --workers 8 --epochs 50 --resume
~~~

首条训练会完成整池特征、一次三任务探针和训练期最大截面的一个真实更新。确认 stocks、precision、peak_GiB、耗时后再恢复；首次编译会影响速度，观察后续每 50 步的耗时再估算。默认自动试 BF16，损失和评估用 FP32。若算子不支持，换新输出目录用 --precision fp32，后续保持相同参数。内存紧张先降低 --workers；不会自动缩池。显存不足时停止检查，不拆截面。CPU 冒烟需显式 --device cpu，仅建议小样本。没有实际 GPU 时默认报错。

按开市日顺序 80%/10%/10% 分段，可用 --val-start YYYY-MM-DD --test-start YYYY-MM-DD 指定。未复权，使用每股 60 条有效观测，目标是后第 5 条和第 1 条开盘价之比减一（停牌会延后，并非固定自然日）。训练和验证剔除目标跨界样本；仅训练段拟合 scaler 和探针。每个交易日至少 10 只有资格股票。沿用项目 158+39 名称而不是硬编码特征数；传统特征单独保留，不拼入 Transformer。按日 RankIC 选最佳，8 轮无改善早停。独立测试仅评估最佳权重，Top5 均值不是扣费回测收益。

## 4. 断点及下载

首步、每 600 秒到达的下一个训练更新、每轮验证结束后保存。可改 --save-seconds 300。准备、探针和验证阶段不做批内存档。中断后从最新已完成更新继续，未保存的步骤重做。不要并发写同一目录。latest.pt 和 previous.pt 是带校验头的专用恢复包，包含优化器、调度器、最佳权重、轮次、当前排列、位置和随机数状态，不能直接当权重加载。恢复时复用原始代码、数据、Python 环境、设备类型、训练参数和目录；若最新损坏，另建目录，把备份复制并命名为 latest.pt 再 --resume。不可混用新数据。若尚无首个断点则使用新目录首跑。GPU 上不承诺逐位复现。

在 Jupyter 文件浏览器右键 Download 断点；也可运行 Notebook 最后单元生成带时间戳的下载包。结束后必须下载整个 inference 目录，含 best.pt、best_scaler.pkl、best_preprocessing.json（映射和列顺序）、probe_selection.json、coverage.json、report.json、reference.npz 和 checksums.json。终端打包示例（在已完成且有两份断点时）：

~~~bash
python -m pip freeze > run01/environment.txt
python -m zipfile -c results.zip run01/latest.pt run01/previous.pt run01/inference run01/environment.txt
sha256sum results.zip
~~~

下载并比对摘要。终端 zip 解压后断点和 inference 在同一层，Notebook zip 会多一层 run01。保留本地代码包和 market 原件。panel.parquet、panel.json 是可重建缓存，丢失两者可重算。把 /tmp、本地盘、未声明持久的目录、安装的软件、内存和内核会话都当作随时可能丢失；即使挂载盘也不要依赖额度用完、释放或销毁后保留。停止前、长时间离开前、权益到期前及时另存下载并核验。关闭网页不等于停止计费，确认控制台已停止实例。

## 5. 本地重载

在独立目录解压同一份代码包，使用本机 CPU 或 GPU PyTorch 和相同依赖，模型文件仅使用本人可信产物。不要加载外来 pickle。将解压出的 inference 目录放到代码根目录：

~~~powershell
python -m cloud_training.evaluate inference
~~~

应显示 CPU reload OK 及报告。此步骤核验文件摘要、权重和固定标准化样本分数，不访问 MySQL，也不把权重注册或发布到工作台。线上导入和审批是独立流程。

参考：[PyTorch HIP](https://docs.pytorch.org/docs/main/notes/hip.html)、[魔搭 AMD 工作区使用实例](https://www.modelscope.cn/posts/437254)；具体持久目录及配额以自己实例的控制台为准。
