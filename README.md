# Flask + OpenLayers：GLC_FCS10 边界内分类覆盖展示

## 功能

- 网页交互选择：
  - 多个 `.tif/.tiff`
  - 一个 QGIS `.qml`
  - 一个行政区边界 Shapefile `.zip`
- Flask 后端：
  - 解析 QML 分类颜色和标签
  - 拼接多个 TIF
  - 按 SHP 边界裁剪
  - 生成边界内实际出现类别的透明 PNG 图层
- OpenLayers 前端：
  - 加载高德瓦片底图
  - 显示边界
  - 各土地覆盖类别独立开关
  - 全显 / 全隐
  - 整体透明度调节
  - 显示预览像元数和占比

## 目录结构

```text
flask_openlayers_glc_upload/
├── app.py
├── requirements.txt
├── README.md
├── templates/
│   └── index.html
├── static/
│   ├── css/
│   │   └── style.css
│   ├── js/
│   │   └── main.js
│   └── results/
└── data/
    └── uploads/
```

## 安装

推荐使用 Conda：

```bash
conda create -n glc_webgis python=3.10 -y
conda activate glc_webgis
conda install -c conda-forge flask rasterio geopandas numpy pillow shapely pyproj affine werkzeug -y
```

或使用 pip：

```bash
pip install -r requirements.txt
```

## 启动

```bash
python app.py
```

浏览器打开：

```text
http://127.0.0.1:5000
```

## 使用

在网页中选择：

1. `TIF`：可多选  
   例如：
   - `GLC_FCS10_2023_E085N45.tif`
   - `GLC_FCS10_2023_E085N50.tif`

2. `QML`：  
   例如：
   - `GLC_FCS10_QGIS_colormap_CN.qml`

3. `边界 ZIP`：  
   ZIP 至少包含：
   - `.shp`
   - `.shx`
   - `.dbf`
   - `.prj`

然后点击“上传并生成预览”。

## 重要说明

### 1. 这是 Web 预览方案
为了避免县域 10m 数据直接在浏览器中造成过大内存压力，后端会按“最大预览边长”对数据做展示级降采样。

页面中的：
- 像元数
- 占比

均基于 Web 预览数组，适合快速梳理边界内出现哪些类别，不等同于全分辨率精确面积统计。

### 2. 高德底图显示偏移
高德瓦片采用 GCJ-02。代码默认启用了近似显示纠偏：

```python
AMAP_PREVIEW_SHIFT = True
```

该纠偏只用于网页预览层，不修改原始栅格与边界数据。

### 3. 多 TIF 坐标系
本示例要求多个 TIF 坐标系一致。GLC_FCS10 相邻瓦片通常满足该条件。

### 4. 上传大小
默认设置：

```python
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024 * 1024
```

如需调整，可在 `app.py` 中修改。


## 覆盖物名称中文化

前端图例与统计表中的覆盖物名称已统一为中文。
后端会根据 GLC_FCS10 的类别值自动映射中文名称，颜色仍然读取用户上传的 QML 文件。

例如：

- `11` → 雨养草本农田
- `20` → 灌溉农田
- `130` → 草地
- `191` → 城镇不透水面
- `210` → 水体

如果上传的数据中出现标准表之外的类别值，程序会保留 QML 原标签或显示“类别 值”。


## 选址规划格式判断

原先网页中的每类 `PNG` 覆盖图层只适合浏览器展示，不能作为后续选址规划的分析底层，因为：

- PNG 不保留土地覆盖类别编码；
- PNG 不保留标准栅格空间参考；
- 高德显示纠偏只适合网页预览，不适合空间分析。

本版本已补充“分析级成果”输出。网页勾选“同时生成分析级裁剪 GeoTIFF”后，会在结果目录生成：

- `landcover_clipped_fullres.tif`：全分辨率裁剪 GeoTIFF，保留类别编码、CRS、仿射变换；
- `boundary_wgs84.geojson`：未做高德偏移的标准边界；
- `class_statistics_fullres.csv`：全分辨率分类统计；
- `manifest.json`：分析成果清单与格式说明。

因此，本版本支持后续新增选址规划模块，例如将土地覆盖与坡度、道路、水源、生态红线等条件进行叠置筛选。


## 底图切换

本版本新增三类底图切换：

- 高德标准底图；
- ArcGIS World Topographic Map；
- ArcGIS World Imagery。

由于高德瓦片采用 GCJ-02 显示体系，而 ArcGIS 瓦片使用标准 Web Mercator 显示，
后端会为同一组分类覆盖 PNG 同时返回：

- `standard` 显示范围：用于 ArcGIS；
- `amap` 显示范围：用于高德。

边界 GeoJSON 也同时生成标准版本和高德预览版本，切换底图时前端会自动切换对应显示坐标。


## 大块裸地 / 草地候选区筛选

本版本新增了“裸地优先、组合区次之、草地备选”的候选区筛选模块。

### 候选类型

1. **一级：裸地主导候选区**
   - 直接从 `200 裸地` 识别；
   - 作为首选候选区。

2. **二级：裸地-草地组合候选区**
   - 从 `200 裸地 + 130 草地` 的联合连通区域识别；
   - 要求区域内同时存在裸地与草地；
   - 支持设置“组合区最小裸地占比”。

3. **三级：草地备选区**
   - 从 `130 草地` 识别；
   - 作为裸地不足时的备选。

### 筛选指标

后端基于全分辨率分类栅格计算：

- 面积；
- 核心宽度；
- 核心区面积；
- 最小外接旋转矩形长宽；
- 长宽比；
- 形状紧凑度；
- 矩形度；
- 裸地 / 草地占比；
- 候选区筛选分数。

候选点优先落在裸地内部的最大内切位置；若无可用裸地内部点，则取区域最大内切点。

### 效率策略

为兼顾性能与分析质量，程序采用：

- 先在栅格域进行连通域与面积初筛；
- 再对通过初筛的斑块执行距离变换；
- 仅对通过宽度与形态约束的斑块进行矢量化；
- 候选区分析像元阈值默认设置为 `120,000,000`，超过时自动跳过候选筛选，但不影响分析级 GeoTIFF 输出。

### 输出

结果目录新增：

```text
candidate_sites/
├── candidate_regions_standard.geojson
├── candidate_regions_amap.geojson
├── candidate_points_standard.geojson
├── candidate_points_amap.geojson
├── candidate_sites_summary.csv
└── candidate_sites_manifest.json
```

其中：

- `standard` 文件用于分析和下载；
- `amap` 文件用于高德底图预览；
- `summary.csv` 可用于候选区排序与筛选；
- `manifest.json` 记录筛选方法、参数和统计信息。


## 按乡镇依次处理

本版本将候选区筛选从“整县一次处理”改为“按边界要素逐个处理”。

### 推荐输入

上传的边界 ZIP 建议使用乡镇边界数据：

- 每个乡镇为一个独立面要素；
- 属性表中若存在 `乡镇`、`乡镇名`、`镇名`、`NAME` 等字段，程序会自动识别为处理单元名称；
- 若未识别到名称字段，则使用 `单元1`、`单元2` 等名称。

### 为什么这样处理

整县全分辨率栅格可能超过 2 亿像元。候选区筛选需要：

- 连通域标记；
- 距离变换；
- 宽度筛选；
- 形态评价。

若整县一次执行，内存峰值较高。按乡镇依次处理后：

- 每次只对一个乡镇窗口计算；
- 降低中间数组内存压力；
- 保留全分辨率筛选精度；
- 最终仍汇总为统一候选区 GeoJSON。

### 新增输出

```text
candidate_sites/
└── township_processing_report.csv
```

该文件记录：

- 乡镇 / 单元名称；
- 处理状态；
- 窗口像元规模；
- 候选区数量；
- 候选点数量；
- 是否被跳过及原因。


## 候选区成果保持栅格格式

本版本不再将候选区转换为 GeoJSON，而是保持分析结果为 GeoTIFF 栅格。

### 输出的候选区栅格

```text
candidate_sites/
├── candidate_priority_level.tif
├── candidate_priority_id.tif
├── candidate_bare_region_id.tif
├── candidate_combo_region_id.tif
├── candidate_grass_region_id.tif
├── candidate_points.json
├── candidate_sites_summary.csv
├── township_processing_report.csv
└── candidate_sites_manifest.json
```

### 各栅格含义

- `candidate_priority_level.tif`
  - `0`：非候选区
  - `1`：一级裸地主导候选区
  - `2`：二级裸地-草地组合候选区
  - `3`：三级草地备选区
  - 若空间重叠，优先级规则为：裸地 > 组合区 > 草地

- `candidate_priority_id.tif`
  - 在优先级规则下保留的候选区编号。

- `candidate_bare_region_id.tif`
  - 一级裸地候选区的候选区编号。

- `candidate_combo_region_id.tif`
  - 二级裸地-草地组合候选区的候选区编号。

- `candidate_grass_region_id.tif`
  - 三级草地候选区的候选区编号。

### 候选点

候选点不输出 GeoJSON，而输出：

```text
candidate_points.json
```

该文件同时提供：

- `standard`：标准坐标，用于 ArcGIS 等底图；
- `amap`：高德预览坐标，用于高德底图切换。

### 网页显示

网页中的候选区展示并非加载 GeoJSON，而是：

1. 从候选区 GeoTIFF 生成轻量透明 PNG 预览图；
2. 通过 OpenLayers 作为图像覆盖层叠加显示；
3. 候选点则直接读取 JSON 后绘制点图层。

这使得候选区分析保持栅格化，更适合后续继续进行选址约束叠加、栅格评分和多因子计算。
