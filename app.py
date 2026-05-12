from __future__ import annotations

import csv
import json
import math
import uuid
import zipfile
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import rasterio
from affine import Affine
from flask import Flask, jsonify, render_template, request, url_for
from PIL import Image
from pyproj import CRS, Geod, Transformer
from rasterio.features import geometry_mask, shapes
from rasterio.merge import merge
from rasterio.warp import Resampling, calculate_default_transform, reproject, transform_bounds
from scipy import ndimage
from shapely.geometry import Point, shape as shapely_shape
from shapely.ops import transform as shapely_transform, unary_union
from werkzeug.utils import secure_filename


# ============================================================
# 基础配置
# ============================================================

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_ROOT = BASE_DIR / "data" / "uploads"
RESULT_ROOT = BASE_DIR / "static" / "results"

UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
RESULT_ROOT.mkdir(parents=True, exist_ok=True)

# TIF 可能较大，默认允许 16GB。可按你的本机条件调整。
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024 * 1024

# 无效值。GLC_FCS10 的类别值为正数，使用负值作为内部无效值。
NODATA_CLASS = -999999

# 为了在高德瓦片上看起来更接近对齐，默认启用近似 GCJ-02 显示纠偏。
# 这只是 Web 预览层面的近似处理，不改变原始数据。
AMAP_PREVIEW_SHIFT = True

ALLOWED_TIF = {".tif", ".tiff"}
ALLOWED_QML = {".qml", ".xml"}
ALLOWED_ZIP = {".zip"}

# 分析级裁剪 GeoTIFF 的安全阈值。
# 选址规划需要保留类别编码与地理参考，因此使用 GeoTIFF；
# 但若边界过大，全分辨率数组会占用较多内存。
MAX_ANALYSIS_PIXELS = 350_000_000

# 候选区识别需要连通域标记与距离变换，内存消耗高于单纯写出 GeoTIFF。
# 本版本按乡镇 / 边界要素逐个处理，因此该阈值不再限制整个县域，
# 而是限制“单个乡镇处理窗口”的像元规模。超过阈值的单元会单独跳过并记录。
MAX_CANDIDATE_UNIT_PIXELS = 120_000_000

# GLC_FCS10 中本模块重点关注的类别编码
BARE_CLASS_ID = 200
GRASS_CLASS_ID = 130


# GLC_FCS10 标准类别中文名称。颜色仍从用户上传的 QML 读取。
GLC_FCS10_LABEL_ZH = {
    11: "雨养草本农田",
    12: "乔木或灌木覆盖的雨养农田",
    20: "灌溉农田",
    51: "郁闭常绿阔叶林",
    52: "稀疏常绿阔叶林",
    61: "郁闭落叶阔叶林",
    62: "稀疏落叶阔叶林",
    71: "郁闭常绿针叶林",
    72: "稀疏常绿针叶林",
    81: "郁闭落叶针叶林",
    82: "稀疏落叶针叶林",
    91: "郁闭混交林",
    92: "稀疏混交林",
    121: "常绿灌丛",
    122: "落叶灌丛",
    130: "草地",
    140: "地衣和苔藓",
    150: "稀疏植被",
    181: "沼泽",
    182: "草本沼泽",
    183: "湖泊/河流滩地",
    184: "盐碱地",
    185: "红树林",
    186: "盐沼",
    187: "潮滩",
    191: "城镇不透水面",
    192: "乡村不透水面",
    200: "裸地",
    210: "水体",
    220: "永久冰雪",
}


# ============================================================
# 文件辅助
# ============================================================

def check_suffix(filename: str, allowed: set[str]) -> bool:
    return Path(filename).suffix.lower() in allowed


def safe_extract_zip(zip_path: Path, extract_dir: Path) -> None:
    """安全解压 ZIP，防止路径穿越。"""
    extract_dir.mkdir(parents=True, exist_ok=True)
    root = extract_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (extract_dir / member.filename).resolve()
            if not str(target).startswith(str(root)):
                raise ValueError("边界 ZIP 含非法路径，已拒绝解压。")
        zf.extractall(extract_dir)


def find_first_shp(folder: Path) -> Path:
    """
    寻找真正的 SHP 文件，并忽略 macOS ZIP 中常见的 __MACOSX/._xxx.shp 元数据文件。
    """
    shp_files: list[Path] = []

    for shp_path in folder.rglob("*.shp"):
        if "__MACOSX" in shp_path.parts:
            continue
        if shp_path.name.startswith("._"):
            continue
        shp_files.append(shp_path)

    shp_files = sorted(shp_files)

    if not shp_files:
        raise ValueError(
            "边界 ZIP 中未找到有效的 .shp 文件。"
            "请确认 ZIP 中包含 .shp、.shx、.dbf、.prj。"
        )

    return shp_files[0]


def parse_int_list(text: str | None, default: list[int] | None = None) -> list[int]:
    if default is None:
        default = [0]

    if text is None or text.strip() == "":
        return default

    values: list[int] = []
    for item in text.replace("，", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            values.append(int(float(item)))
        except ValueError as exc:
            raise ValueError(f"忽略值 {item!r} 不是合法数字。") from exc
    return values


def parse_positive_int(text: str | None, default: int, low: int, high: int) -> int:
    if text is None or text.strip() == "":
        return default
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError("最大预览边长必须是整数。") from exc
    return max(low, min(high, value))


def parse_float_field(
    text: str | None,
    default: float,
    low: float,
    high: float,
    label: str,
) -> float:
    if text is None or text.strip() == "":
        return float(default)
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} 必须是数字。") from exc
    if value < low or value > high:
        raise ValueError(f"{label} 需位于 {low} 至 {high} 之间。")
    return float(value)


# ============================================================
# QML 分类样式解析
# ============================================================

def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    s = hex_color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return (140, 140, 140)
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return (140, 140, 140)


def normalize_hex_color(value: str | None) -> str:
    if not value:
        return "#8C8C8C"
    rgb = hex_to_rgb(value)
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def parse_qml_palette(qml_path: Path) -> dict[int, dict[str, Any]]:
    """
    从 QGIS QML 中读取 paletted raster 的 paletteEntry。
    支持类似：
        <paletteEntry alpha="255" color="#f8abfd" label="..." value="11"/>
    """
    import xml.etree.ElementTree as ET

    try:
        tree = ET.parse(qml_path)
    except ET.ParseError as exc:
        raise ValueError("QML 文件 XML 解析失败。") from exc

    categories: dict[int, dict[str, Any]] = {}

    for elem in tree.getroot().iter():
        if elem.tag.split("}")[-1] != "paletteEntry":
            continue

        raw_value = elem.attrib.get("value")
        if raw_value is None:
            continue

        try:
            class_id = int(float(raw_value))
        except ValueError:
            continue

        color_hex = normalize_hex_color(elem.attrib.get("color"))
        color_rgb = hex_to_rgb(color_hex)

        try:
            alpha = int(float(elem.attrib.get("alpha", "255")))
        except ValueError:
            alpha = 255

        alpha = max(0, min(255, alpha))
        # 展示名称统一优先使用 GLC_FCS10 标准中文名称；
        # 未知类别再退回 QML 自带名称。
        label = GLC_FCS10_LABEL_ZH.get(
            class_id,
            elem.attrib.get("label") or f"类别 {class_id}",
        )

        categories[class_id] = {
            "class_id": class_id,
            "label": label,
            "color": color_hex,
            "color_rgb": color_rgb,
            "alpha": alpha,
            "unknown": False,
        }

    if not categories:
        raise ValueError("QML 中未找到 paletteEntry。请上传栅格分类样式 QML。")

    return categories


def make_unknown_category(class_id: int) -> dict[str, Any]:
    return {
        "class_id": int(class_id),
        "label": f"未在 QML 中定义的类别 {class_id}",
        "color": "#7F7F7F",
        "color_rgb": (127, 127, 127),
        "alpha": 220,
        "unknown": True,
    }


# ============================================================
# 高德底图近似显示纠偏
# ============================================================

def transform_lat(x: float, y: float) -> float:
    ret = (
        -100.0
        + 2.0 * x
        + 3.0 * y
        + 0.2 * y * y
        + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi)
         + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0 / 3.0
    )
    ret += (
        (20.0 * math.sin(y * math.pi)
         + 40.0 * math.sin(y / 3.0 * math.pi))
        * 2.0 / 3.0
    )
    ret += (
        (160.0 * math.sin(y / 12.0 * math.pi)
         + 320.0 * math.sin(y * math.pi / 30.0))
        * 2.0 / 3.0
    )
    return ret


def transform_lon(x: float, y: float) -> float:
    ret = (
        300.0
        + x
        + 2.0 * y
        + 0.1 * x * x
        + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi)
         + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0 / 3.0
    )
    ret += (
        (20.0 * math.sin(x * math.pi)
         + 40.0 * math.sin(x / 3.0 * math.pi))
        * 2.0 / 3.0
    )
    ret += (
        (150.0 * math.sin(x / 12.0 * math.pi)
         + 300.0 * math.sin(x / 30.0 * math.pi))
        * 2.0 / 3.0
    )
    return ret


def out_of_china(lon: float, lat: float) -> bool:
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    if out_of_china(lon, lat):
        return lon, lat

    a = 6378245.0
    ee = 0.00669342162296594323

    d_lat = transform_lat(lon - 105.0, lat - 35.0)
    d_lon = transform_lon(lon - 105.0, lat - 35.0)

    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - ee * magic * magic
    sqrt_magic = math.sqrt(magic)

    d_lat = (d_lat * 180.0) / (
        (a * (1 - ee)) / (magic * sqrt_magic) * math.pi
    )
    d_lon = (d_lon * 180.0) / (
        a / sqrt_magic * math.cos(rad_lat) * math.pi
    )

    return lon + d_lon, lat + d_lat


def lonlat_to_webmercator(lon: float, lat: float) -> tuple[float, float]:
    origin_shift = 20037508.342789244
    x = lon * origin_shift / 180.0

    lat = max(min(lat, 89.5), -89.5)
    y = math.log(math.tan((90.0 + lat) * math.pi / 360.0)) / (
        math.pi / 180.0
    )
    y = y * origin_shift / 180.0

    return x, y


def amap_correct_extent_from_3857(extent_3857: list[float]) -> list[float]:
    """
    近似将 WGS84 WebMercator extent 平移到高德底图显示位置。
    """
    left, bottom, right, top = extent_3857

    lon_min, lat_min, lon_max, lat_max = transform_bounds(
        "EPSG:3857",
        "EPSG:4326",
        left,
        bottom,
        right,
        top,
        densify_pts=21,
    )

    sample_points: list[tuple[float, float]] = []

    for i in range(9):
        t = i / 8
        lon = lon_min + (lon_max - lon_min) * t
        sample_points.append((lon, lat_min))
        sample_points.append((lon, lat_max))

    for i in range(9):
        t = i / 8
        lat = lat_min + (lat_max - lat_min) * t
        sample_points.append((lon_min, lat))
        sample_points.append((lon_max, lat))

    mercator_points: list[tuple[float, float]] = []

    for lon, lat in sample_points:
        gcj_lon, gcj_lat = wgs84_to_gcj02(lon, lat)
        mx, my = lonlat_to_webmercator(gcj_lon, gcj_lat)
        mercator_points.append((mx, my))

    xs = [p[0] for p in mercator_points]
    ys = [p[1] for p in mercator_points]

    return [min(xs), min(ys), max(xs), max(ys)]


def shift_boundary_to_gcj02(boundary_wgs84: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """
    将 EPSG:4326 行政边界坐标近似转到 GCJ-02，仅用于高德底图预览。
    """
    shifted = boundary_wgs84.copy()

    def shift_xy(x, y, z=None):
        if np.isscalar(x):
            lon, lat = wgs84_to_gcj02(float(x), float(y))
            return lon, lat

        xs: list[float] = []
        ys: list[float] = []
        for lon0, lat0 in zip(x, y):
            lon, lat = wgs84_to_gcj02(float(lon0), float(lat0))
            xs.append(lon)
            ys.append(lat)
        return xs, ys

    shifted["geometry"] = shifted.geometry.apply(
        lambda geom: shapely_transform(shift_xy, geom) if geom is not None else geom
    )
    return shifted


# ============================================================
# 栅格裁剪、预览重投影、PNG 图层生成
# ============================================================

def load_boundary(boundary_zip: Path, extract_dir: Path) -> gpd.GeoDataFrame:
    safe_extract_zip(boundary_zip, extract_dir)
    shp_path = find_first_shp(extract_dir)

    boundary = gpd.read_file(shp_path)
    if boundary.empty:
        raise ValueError("边界 SHP 为空。")
    if boundary.crs is None:
        raise ValueError("边界 SHP 缺少坐标系，请补充 .prj 或先定义投影。")

    boundary = boundary[boundary.geometry.notna()].copy()
    if boundary.empty:
        raise ValueError("边界 SHP 不含有效几何。")

    boundary["geometry"] = boundary.geometry.buffer(0)
    boundary = boundary[~boundary.geometry.is_empty].copy()

    if boundary.empty:
        raise ValueError("边界几何无效，修复后仍为空。")

    return boundary


def preview_mosaic_and_clip(
    tif_paths: list[Path],
    boundary: gpd.GeoDataFrame,
    max_preview_size: int,
    ignore_values: list[int],
) -> tuple[np.ndarray, Affine, Any, gpd.GeoDataFrame, float]:
    """
    将多个 TIF 在行政边界包络内拼接、按边界裁剪，并限制处理数组最大边长。
    该函数以 Web 展示为目标，不生成全分辨率大数组。
    """
    datasets = []
    try:
        for tif_path in tif_paths:
            ds = rasterio.open(tif_path)
            if ds.crs is None:
                raise ValueError(f"{tif_path.name} 缺少坐标系。")
            if ds.count < 1:
                raise ValueError(f"{tif_path.name} 没有可读波段。")
            datasets.append(ds)

        target_crs = datasets[0].crs
        for ds in datasets[1:]:
            if ds.crs != target_crs:
                raise ValueError(
                    "本示例要求多个 TIF 坐标系一致。请先统一投影后再上传。"
                )

        boundary_raster_crs = boundary.to_crs(target_crs)
        left, bottom, right, top = boundary_raster_crs.total_bounds

        if not np.all(np.isfinite([left, bottom, right, top])):
            raise ValueError("边界范围无效。")

        # 根据第一张 TIF 的分辨率估算 native 大小，再决定预览降采样比例。
        xres = abs(float(datasets[0].res[0]))
        yres = abs(float(datasets[0].res[1]))
        if xres <= 0 or yres <= 0:
            raise ValueError("TIF 分辨率异常。")

        native_width = max(1, int(math.ceil((right - left) / xres)))
        native_height = max(1, int(math.ceil((top - bottom) / yres)))

        scale = max(
            native_width / max_preview_size,
            native_height / max_preview_size,
            1.0,
        )

        target_res = (xres * scale, yres * scale)

        mosaic, out_transform = merge(
            datasets,
            bounds=(left, bottom, right, top),
            indexes=1,
            nodata=NODATA_CLASS,
            dtype="int32",
            res=target_res,
            resampling=Resampling.nearest,
        )

        land_class = mosaic[0].astype(np.int32, copy=False)

        geoms = [geom.__geo_interface__ for geom in boundary_raster_crs.geometry]
        inside = geometry_mask(
            geoms,
            transform=out_transform,
            invert=True,
            out_shape=land_class.shape,
        )

        land_class[~inside] = NODATA_CLASS

        for value in ignore_values:
            land_class[land_class == int(value)] = NODATA_CLASS

        return land_class, out_transform, target_crs, boundary_raster_crs, scale

    finally:
        for ds in datasets:
            ds.close()


def reproject_preview_to_3857(
    land_class: np.ndarray,
    src_transform: Affine,
    src_crs: Any,
    max_preview_size: int,
) -> tuple[np.ndarray, Affine]:
    src_height, src_width = land_class.shape
    left, bottom, right, top = rasterio.transform.array_bounds(
        src_height, src_width, src_transform
    )

    dst_transform, dst_width, dst_height = calculate_default_transform(
        src_crs,
        "EPSG:3857",
        src_width,
        src_height,
        left,
        bottom,
        right,
        top,
    )

    scale = max(dst_width / max_preview_size, dst_height / max_preview_size, 1.0)
    if scale > 1:
        dst_width = max(1, int(dst_width / scale))
        dst_height = max(1, int(dst_height / scale))
        dst_transform = dst_transform * Affine.scale(scale, scale)

    dst = np.full((dst_height, dst_width), NODATA_CLASS, dtype=np.int32)

    reproject(
        source=land_class,
        destination=dst,
        src_transform=src_transform,
        src_crs=src_crs,
        src_nodata=NODATA_CLASS,
        dst_transform=dst_transform,
        dst_crs="EPSG:3857",
        dst_nodata=NODATA_CLASS,
        resampling=Resampling.nearest,
    )

    return dst, dst_transform


def present_class_values(array: np.ndarray) -> list[int]:
    values = np.unique(array)
    out = [int(v) for v in values if int(v) != NODATA_CLASS]
    return sorted(out)


def compute_preview_stats(
    land_class: np.ndarray,
    categories: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    valid = land_class != NODATA_CLASS
    total = int(np.count_nonzero(valid))
    stats: dict[int, dict[str, Any]] = {}

    if total == 0:
        return stats

    values, counts = np.unique(land_class[valid], return_counts=True)
    for value, count in zip(values, counts):
        class_id = int(value)
        category = categories[class_id]
        pixel_count = int(count)
        stats[class_id] = {
            "class_id": class_id,
            "label": category["label"],
            "color": category["color"],
            "pixel_count": pixel_count,
            "ratio": round(pixel_count / total * 100.0, 4),
        }

    return stats



def estimate_native_grid_size(
    datasets: list[rasterio.io.DatasetReader],
    boundary_raster_crs: gpd.GeoDataFrame,
) -> tuple[int, int, int]:
    left, bottom, right, top = boundary_raster_crs.total_bounds
    xres = abs(float(datasets[0].res[0]))
    yres = abs(float(datasets[0].res[1]))

    width = max(1, int(math.ceil((right - left) / xres)))
    height = max(1, int(math.ceil((top - bottom) / yres)))
    return width, height, width * height



def _geodata_union_centroid(gdf: gpd.GeoDataFrame):
    try:
        union_geom = gdf.geometry.union_all()
    except AttributeError:
        union_geom = gdf.geometry.unary_union
    return union_geom.centroid


def choose_local_metric_crs(boundary: gpd.GeoDataFrame) -> CRS:
    """
    为局部面积、周长与最小外接矩形计算选择 UTM 投影。
    """
    boundary_wgs84 = boundary.to_crs("EPSG:4326")
    centroid = _geodata_union_centroid(boundary_wgs84)
    lon = float(centroid.x)
    lat = float(centroid.y)

    if not np.isfinite(lon) or not np.isfinite(lat):
        return CRS.from_epsg(3857)

    zone = int((lon + 180.0) // 6.0) + 1
    zone = max(1, min(60, zone))
    epsg = 32600 + zone if lat >= 0 else 32700 + zone
    return CRS.from_epsg(epsg)


def pixel_metric_resolution(
    raster_transform: Affine,
    raster_crs: Any,
    boundary: gpd.GeoDataFrame,
) -> tuple[float, float]:
    """
    返回近似像元宽度与高度，单位：米。
    - 投影坐标且单位可转为米时，直接使用像元分辨率；
    - 经纬度坐标时，在研究区中心采用大地线距离估算。
    """
    crs_obj = CRS.from_user_input(raster_crs)
    xres = abs(float(raster_transform.a))
    yres = abs(float(raster_transform.e))

    if crs_obj.is_projected:
        factor_x = 1.0
        factor_y = 1.0
        try:
            if crs_obj.axis_info:
                factor_x = float(crs_obj.axis_info[0].unit_conversion_factor or 1.0)
                factor_y = float(
                    crs_obj.axis_info[min(1, len(crs_obj.axis_info) - 1)].unit_conversion_factor
                    or factor_x
                )
        except Exception:
            factor_x = 1.0
            factor_y = 1.0
        return max(xres * factor_x, 1e-6), max(yres * factor_y, 1e-6)

    boundary_src = boundary.to_crs(raster_crs)
    centroid = _geodata_union_centroid(boundary_src)
    cx = float(centroid.x)
    cy = float(centroid.y)

    to_wgs84 = Transformer.from_crs(raster_crs, "EPSG:4326", always_xy=True)
    lon0, lat0 = to_wgs84.transform(cx, cy)
    lon_x, lat_x = to_wgs84.transform(cx + xres, cy)
    lon_y, lat_y = to_wgs84.transform(cx, cy + yres)

    geod = Geod(ellps="WGS84")
    _, _, width_m = geod.inv(lon0, lat0, lon_x, lat_x)
    _, _, height_m = geod.inv(lon0, lat0, lon_y, lat_y)

    return max(abs(float(width_m)), 1e-6), max(abs(float(height_m)), 1e-6)


def project_geometry(geom, src_crs: Any, dst_crs: Any):
    transformer = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
    return shapely_transform(transformer.transform, geom)


def component_polygon_geometry(
    component_mask: np.ndarray,
    component_transform: Affine,
):
    polygons = []
    array_u8 = component_mask.astype(np.uint8, copy=False)

    for geom_dict, value in shapes(
        array_u8,
        mask=component_mask,
        transform=component_transform,
        connectivity=8,
    ):
        if int(value) != 1:
            continue
        geom = shapely_shape(geom_dict)
        if not geom.is_empty:
            polygons.append(geom)

    if not polygons:
        return None

    merged = unary_union(polygons)
    if merged.is_empty:
        return None
    return merged


def rotated_rectangle_metrics(metric_geom) -> dict[str, float]:
    area_m2 = float(metric_geom.area)
    perimeter_m = float(metric_geom.length)

    rectangle = metric_geom.minimum_rotated_rectangle
    rect_area_m2 = float(rectangle.area)
    coords = list(rectangle.exterior.coords) if hasattr(rectangle, "exterior") else []

    side_lengths: list[float] = []
    for i in range(max(0, len(coords) - 1)):
        x1, y1 = coords[i]
        x2, y2 = coords[i + 1]
        side_lengths.append(float(math.hypot(x2 - x1, y2 - y1)))

    positive_sides = [value for value in side_lengths if value > 1e-9]
    if positive_sides:
        rectangle_width_m = min(positive_sides)
        rectangle_length_m = max(positive_sides)
    else:
        rectangle_width_m = 0.0
        rectangle_length_m = 0.0

    aspect_ratio = (
        rectangle_length_m / rectangle_width_m
        if rectangle_width_m > 1e-9
        else float("inf")
    )
    rectangularity = area_m2 / rect_area_m2 if rect_area_m2 > 1e-9 else 0.0
    compactness = (
        4.0 * math.pi * area_m2 / (perimeter_m ** 2)
        if perimeter_m > 1e-9
        else 0.0
    )

    return {
        "area_m2": area_m2,
        "area_ha": area_m2 / 10000.0,
        "perimeter_m": perimeter_m,
        "rectangle_width_m": rectangle_width_m,
        "rectangle_length_m": rectangle_length_m,
        "aspect_ratio": aspect_ratio,
        "rectangularity": rectangularity,
        "compactness": compactness,
    }


def candidate_screen_score(
    type_code: str,
    area_ha: float,
    core_width_m: float,
    compactness: float,
    rectangularity: float,
    aspect_ratio: float,
    bare_ratio: float,
) -> float:
    priority = {"bare": 300.0, "combo": 200.0, "grass": 100.0}.get(type_code, 0.0)
    score = priority
    score += min(area_ha, 500.0) * 0.20
    score += min(core_width_m, 1500.0) * 0.05
    score += max(0.0, min(compactness, 1.0)) * 25.0
    score += max(0.0, min(rectangularity, 1.0)) * 20.0
    score += max(0.0, min(bare_ratio, 1.0)) * 30.0
    score -= max(0.0, aspect_ratio - 1.0) * 4.0
    return round(float(score), 4)



def _safe_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def detect_unit_name_field(gdf: gpd.GeoDataFrame) -> str | None:
    """
    尝试识别乡镇名称字段。若未识别，则使用要素序号作为处理单元名称。
    """
    preferred = [
        "乡镇", "乡镇名", "镇名", "镇乡", "NAME", "name", "Name",
        "TOWN", "town", "Town", "乡", "镇", "街道", "XZQMC", "xzqmc",
    ]
    columns = [str(col) for col in gdf.columns if str(col) != "geometry"]

    for field in preferred:
        if field in columns:
            return field

    # 次优：字段名中含有 name / 名称 / 镇 / 乡
    for field in columns:
        lower = field.lower()
        if ("name" in lower) or ("名称" in field) or ("镇" in field) or ("乡" in field):
            return field

    return None


def unit_records_from_boundary(
    boundary_raster_crs: gpd.GeoDataFrame,
) -> list[dict[str, Any]]:
    """
    将边界 SHP 中的每个面要素视为一个处理单元。
    - 若上传的是乡镇边界，则按乡镇逐个处理；
    - 若上传的是单一县界，则退化为单元 1。
    """
    unit_name_field = detect_unit_name_field(boundary_raster_crs)
    units: list[dict[str, Any]] = []

    for order, (_, row) in enumerate(boundary_raster_crs.iterrows(), start=1):
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue

        raw_name = row.get(unit_name_field) if unit_name_field else None
        unit_name = _safe_text(raw_name, default=f"单元{order}")

        units.append(
            {
                "unit_id": order,
                "unit_name": unit_name,
                "geometry": geom,
            }
        )

    if not units:
        raise ValueError("边界数据中未找到可用的乡镇 / 处理单元几何。")

    return units


def array_window_for_geometry(
    geom,
    raster_transform: Affine,
    full_shape: tuple[int, int],
    pad_pixels: int = 2,
) -> tuple[slice, slice] | None:
    """
    根据几何范围计算其在 land_class 数组中的裁剪窗口。
    """
    height, width = full_shape
    minx, miny, maxx, maxy = geom.bounds

    inv = ~raster_transform
    col_a, row_a = inv * (minx, maxy)
    col_b, row_b = inv * (maxx, miny)

    col_min = max(0, int(math.floor(min(col_a, col_b))) - pad_pixels)
    col_max = min(width, int(math.ceil(max(col_a, col_b))) + pad_pixels)
    row_min = max(0, int(math.floor(min(row_a, row_b))) - pad_pixels)
    row_max = min(height, int(math.ceil(max(row_a, row_b))) + pad_pixels)

    if col_max <= col_min or row_max <= row_min:
        return None

    return slice(row_min, row_max), slice(col_min, col_max)


def write_unit_processing_report(
    candidate_dir: Path,
    unit_reports: list[dict[str, Any]],
) -> Path:
    report_path = candidate_dir / "township_processing_report.csv"
    fieldnames = [
        "unit_id",
        "unit_name",
        "status",
        "window_rows",
        "window_cols",
        "window_pixels",
        "candidate_count",
        "point_count",
        "message",
    ]
    with report_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for item in unit_reports:
            writer.writerow({key: item.get(key) for key in fieldnames})
    return report_path



def candidate_raster_profile(
    shape: tuple[int, int],
    transform: Affine,
    crs: Any,
    dtype: str,
    nodata: int,
) -> dict[str, Any]:
    height, width = shape
    return {
        "driver": "GTiff",
        "height": int(height),
        "width": int(width),
        "count": 1,
        "dtype": dtype,
        "crs": crs,
        "transform": transform,
        "nodata": nodata,
        "compress": "LZW",
        "tiled": True,
        "BIGTIFF": "IF_SAFER",
    }


def read_modify_write_candidate_window(
    dataset: rasterio.io.DatasetWriter,
    window,
    region_mask: np.ndarray,
    fill_value: int,
    *,
    priority_level: int | None = None,
) -> None:
    """
    将候选区掩膜写入磁盘栅格，避免额外创建全县同尺寸中间数组。
    priority_level:
      - None：仅将候选 ID 写入对应类型栅格；
      - int：用于最终优先级栅格，低数字优先级更高。
    """
    existing = dataset.read(1, window=window)

    if priority_level is None:
        existing[region_mask] = int(fill_value)
    else:
        replace_mask = region_mask & ((existing == 0) | (int(priority_level) < existing))
        existing[replace_mask] = int(fill_value)

    dataset.write(existing, 1, window=window)


def write_candidate_point_json(
    point_records: list[dict[str, Any]],
    candidate_dir: Path,
) -> Path:
    """
    候选点以轻量 JSON 保存，不生成 GeoJSON。
    JSON 同时提供 standard 与 amap 两套坐标，便于底图切换。
    """
    points_standard: list[dict[str, Any]] = []
    points_amap: list[dict[str, Any]] = []

    for item in point_records:
        lon = float(item["lon"])
        lat = float(item["lat"])
        amap_lon, amap_lat = wgs84_to_gcj02(lon, lat)

        common = {
            key: value
            for key, value in item.items()
            if key not in {"lon", "lat"}
        }

        points_standard.append(
            {
                **common,
                "lon": lon,
                "lat": lat,
            }
        )
        points_amap.append(
            {
                **common,
                "lon": float(amap_lon),
                "lat": float(amap_lat),
            }
        )

    out_path = candidate_dir / "candidate_points.json"
    out_path.write_text(
        json.dumps(
            {
                "standard": points_standard,
                "amap": points_amap,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return out_path


def reproject_raster_band_to_3857_preview(
    src_path: Path,
    max_preview_size: int,
    *,
    src_nodata: int = 0,
    dst_nodata: int = 0,
    dtype: str = "int32",
) -> tuple[np.ndarray, Affine]:
    """
    将候选区 ID 栅格重投影到较小的 WebMercator 预览数组。
    使用 rasterio.band 作为 reproject 源，避免将全分辨率候选栅格整幅再次读入内存。
    """
    with rasterio.open(src_path) as src:
        left, bottom, right, top = src.bounds
        dst_transform, dst_width, dst_height = calculate_default_transform(
            src.crs,
            "EPSG:3857",
            src.width,
            src.height,
            left,
            bottom,
            right,
            top,
        )

        scale = max(
            dst_width / max_preview_size,
            dst_height / max_preview_size,
            1.0,
        )
        if scale > 1:
            dst_width = max(1, int(dst_width / scale))
            dst_height = max(1, int(dst_height / scale))
            dst_transform = dst_transform * Affine.scale(scale, scale)

        dst = np.full(
            (int(dst_height), int(dst_width)),
            dst_nodata,
            dtype=np.dtype(dtype),
        )

        reproject(
            source=rasterio.band(src, 1),
            destination=dst,
            src_transform=src.transform,
            src_crs=src.crs,
            src_nodata=src_nodata,
            dst_transform=dst_transform,
            dst_crs="EPSG:3857",
            dst_nodata=dst_nodata,
            resampling=Resampling.nearest,
        )

    return dst, dst_transform


def save_candidate_preview_png(
    candidate_mask_array: np.ndarray,
    candidate_transform_3857: Affine,
    result_dir: Path,
    filename: str,
    rgb: tuple[int, int, int],
    alpha: int = 140,
) -> tuple[str | None, dict[str, list[float]] | None]:
    """
    将候选区预览掩膜渲染为透明 PNG。
    返回 PNG URL 与 standard/amap 显示范围。
    """
    mask = candidate_mask_array > 0
    rows, cols = np.where(mask)
    if rows.size == 0 or cols.size == 0:
        return None, None

    min_row = int(rows.min())
    max_row = int(rows.max()) + 1
    min_col = int(cols.min())
    max_col = int(cols.max()) + 1

    cropped = mask[min_row:max_row, min_col:max_col]
    crop_transform = candidate_transform_3857 * Affine.translation(min_col, min_row)

    height, width = cropped.shape
    standard_extent = list(
        rasterio.transform.array_bounds(height, width, crop_transform)
    )
    amap_extent = (
        amap_correct_extent_from_3857(standard_extent)
        if AMAP_PREVIEW_SHIFT
        else standard_extent.copy()
    )

    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    r, g, b = rgb
    rgba[cropped] = (int(r), int(g), int(b), int(alpha))

    out_path = result_dir / filename
    Image.fromarray(rgba, mode="RGBA").save(out_path, optimize=True)

    png_url = url_for(
        "static",
        filename=f"results/{result_dir.parent.name}/{result_dir.name}/{filename}"
        if result_dir.parent.name == "candidate_sites"
        else f"results/{result_dir.name}/{filename}",
    )

    # 上式对 candidate_dir 的相对路径不够直观，因此优先按实际目录层级重建。
    # 若 result_dir 位于 .../results/<job>/candidate_sites，则使用该格式。
    if result_dir.name == "candidate_sites":
        png_url = url_for(
            "static",
            filename=f"results/{result_dir.parent.name}/candidate_sites/{filename}",
        )

    return png_url, {
        "standard": standard_extent,
        "amap": amap_extent,
    }


def save_candidate_preview_layers(
    raster_paths: dict[str, Path],
    candidate_dir: Path,
    max_preview_size: int,
) -> list[dict[str, Any]]:
    """
    为网页显示生成三类候选区透明 PNG。
    """
    style_map = {
        "bare": {
            "label": "一级：裸地主导候选区",
            "rgb": (220, 38, 38),
            "level": 1,
        },
        "combo": {
            "label": "二级：裸地-草地组合候选区",
            "rgb": (234, 88, 12),
            "level": 2,
        },
        "grass": {
            "label": "三级：草地备选区",
            "rgb": (21, 128, 61),
            "level": 3,
        },
    }

    layers: list[dict[str, Any]] = []

    for key, style in style_map.items():
        raster_path = raster_paths[key]
        preview, preview_transform = reproject_raster_band_to_3857_preview(
            raster_path,
            max_preview_size=max_preview_size,
            src_nodata=0,
            dst_nodata=0,
            dtype="int32",
        )
        url, extents = save_candidate_preview_png(
            candidate_mask_array=preview,
            candidate_transform_3857=preview_transform,
            result_dir=candidate_dir,
            filename=f"candidate_{key}_preview.png",
            rgb=style["rgb"],
            alpha=150,
        )

        if url and extents:
            layers.append(
                {
                    "key": key,
                    "level": style["level"],
                    "label": style["label"],
                    "url": url,
                    "extents": extents,
                }
            )

    return layers


def generate_candidate_site_artifacts(
    land_class: np.ndarray,
    out_transform: Affine,
    target_crs: Any,
    boundary: gpd.GeoDataFrame,
    result_dir: Path,
    candidate_params: dict[str, float],
    max_preview_size: int,
) -> dict[str, Any]:
    """
    按乡镇 / 边界要素逐个处理候选区，结果保持栅格格式：
    - 每类候选区输出 ID GeoTIFF；
    - 另输出综合优先级 GeoTIFF 与综合 ID GeoTIFF；
    - 候选点输出为轻量 JSON；
    - 网页显示使用由候选区栅格生成的透明 PNG，而不是候选区 GeoJSON。
    """
    candidate_dir = result_dir / "candidate_sites"
    candidate_dir.mkdir(parents=True, exist_ok=True)

    boundary_raster_crs = boundary.to_crs(target_crs)
    units = unit_records_from_boundary(boundary_raster_crs)

    pixel_width_m, pixel_height_m = pixel_metric_resolution(
        out_transform,
        target_crs,
        boundary,
    )
    pixel_area_ha = (pixel_width_m * pixel_height_m) / 10000.0
    if pixel_area_ha <= 0:
        raise ValueError("无法估算像元面积，候选区筛选终止。")

    metric_crs = choose_local_metric_crs(boundary)
    metric_crs_text = metric_crs.to_string()

    min_core_width_m = float(candidate_params["min_core_width_m"])
    min_core_area_ha = float(candidate_params["min_core_area_ha"])
    max_aspect_ratio = float(candidate_params["max_aspect_ratio"])
    min_combo_bare_ratio = float(candidate_params["min_combo_bare_ratio"])

    specs_template = [
        {
            "type_code": "bare",
            "type_name": "裸地主导候选区",
            "level": "一级",
            "priority_level": 1,
            "priority": 3,
            "min_area_ha": float(candidate_params["min_bare_area_ha"]),
        },
        {
            "type_code": "combo",
            "type_name": "裸地-草地组合候选区",
            "level": "二级",
            "priority_level": 2,
            "priority": 2,
            "min_area_ha": float(candidate_params["min_combo_area_ha"]),
        },
        {
            "type_code": "grass",
            "type_name": "草地备选区",
            "level": "三级",
            "priority_level": 3,
            "priority": 1,
            "min_area_ha": float(candidate_params["min_grass_area_ha"]),
        },
    ]

    height, width = land_class.shape

    raster_paths = {
        "priority_level": candidate_dir / "candidate_priority_level.tif",
        "priority_id": candidate_dir / "candidate_priority_id.tif",
        "bare": candidate_dir / "candidate_bare_region_id.tif",
        "combo": candidate_dir / "candidate_combo_region_id.tif",
        "grass": candidate_dir / "candidate_grass_region_id.tif",
    }

    priority_level_profile = candidate_raster_profile(
        shape=land_class.shape,
        transform=out_transform,
        crs=target_crs,
        dtype="uint8",
        nodata=0,
    )
    id_profile = candidate_raster_profile(
        shape=land_class.shape,
        transform=out_transform,
        crs=target_crs,
        dtype="int32",
        nodata=0,
    )

    region_records: list[dict[str, Any]] = []
    point_records_for_json: list[dict[str, Any]] = []
    unit_reports: list[dict[str, Any]] = []
    candidate_id = 1
    structure = np.ones((3, 3), dtype=np.uint8)

    with (
        rasterio.open(raster_paths["priority_level"], "w+", **priority_level_profile) as priority_level_ds,
        rasterio.open(raster_paths["priority_id"], "w+", **id_profile) as priority_id_ds,
        rasterio.open(raster_paths["bare"], "w+", **id_profile) as bare_ds,
        rasterio.open(raster_paths["combo"], "w+", **id_profile) as combo_ds,
        rasterio.open(raster_paths["grass"], "w+", **id_profile) as grass_ds,
    ):
        # rasterio 新建数据集通常初始化为 0；为保险起见显式分块写零会额外耗时，这里保持默认。
        datasets_by_type = {
            "bare": bare_ds,
            "combo": combo_ds,
            "grass": grass_ds,
        }

        priority_level_ds.update_tags(
            dataset_role="candidate_priority_level",
            level_encoding="1=bare,2=bare_grass_combo,3=grass,0=not_candidate",
            overlap_policy="priority: bare > combo > grass",
        )
        priority_id_ds.update_tags(
            dataset_role="candidate_priority_id",
            description="Candidate ID raster after applying priority policy.",
        )
        bare_ds.update_tags(dataset_role="candidate_bare_region_id")
        combo_ds.update_tags(dataset_role="candidate_bare_grass_combo_region_id")
        grass_ds.update_tags(dataset_role="candidate_grass_region_id")

        for unit in units:
            unit_id = int(unit["unit_id"])
            unit_name = _safe_text(unit["unit_name"], default=f"单元{unit_id}")
            unit_geom = unit["geometry"]

            window_slices = array_window_for_geometry(
                geom=unit_geom,
                raster_transform=out_transform,
                full_shape=land_class.shape,
                pad_pixels=2,
            )

            if window_slices is None:
                unit_reports.append(
                    {
                        "unit_id": unit_id,
                        "unit_name": unit_name,
                        "status": "跳过",
                        "window_rows": 0,
                        "window_cols": 0,
                        "window_pixels": 0,
                        "candidate_count": 0,
                        "point_count": 0,
                        "message": "该处理单元与裁剪栅格窗口无交集。",
                    }
                )
                continue

            row_slice, col_slice = window_slices
            sub_land_class = land_class[row_slice, col_slice].copy()
            rows_count, cols_count = sub_land_class.shape
            window_pixels = int(rows_count * cols_count)

            if window_pixels > MAX_CANDIDATE_UNIT_PIXELS:
                unit_reports.append(
                    {
                        "unit_id": unit_id,
                        "unit_name": unit_name,
                        "status": "跳过",
                        "window_rows": rows_count,
                        "window_cols": cols_count,
                        "window_pixels": window_pixels,
                        "candidate_count": 0,
                        "point_count": 0,
                        "message": (
                            f"单元窗口 {window_pixels:,} 像元，超过阈值 "
                            f"{MAX_CANDIDATE_UNIT_PIXELS:,}。"
                        ),
                    }
                )
                continue

            unit_transform = out_transform * Affine.translation(
                int(col_slice.start),
                int(row_slice.start),
            )

            unit_inside = geometry_mask(
                [unit_geom.__geo_interface__],
                transform=unit_transform,
                invert=True,
                out_shape=sub_land_class.shape,
            )
            sub_land_class[~unit_inside] = NODATA_CLASS

            unit_bare_mask = sub_land_class == BARE_CLASS_ID
            unit_grass_mask = sub_land_class == GRASS_CLASS_ID
            unit_combo_mask = unit_bare_mask | unit_grass_mask

            specs = []
            for template in specs_template:
                mask = {
                    "bare": unit_bare_mask,
                    "combo": unit_combo_mask,
                    "grass": unit_grass_mask,
                }[template["type_code"]]
                specs.append({**template, "mask": mask})

            unit_candidate_start = len(region_records)
            unit_point_start = len(point_records_for_json)

            for spec in specs:
                mask = spec["mask"]
                if not np.any(mask):
                    continue

                labels, region_count = ndimage.label(mask, structure=structure)
                if int(region_count) <= 0:
                    continue

                component_counts = np.bincount(labels.ravel())
                component_slices = ndimage.find_objects(labels)
                min_pixels = max(
                    1,
                    int(math.ceil(float(spec["min_area_ha"]) / pixel_area_ha)),
                )

                for label_id in range(1, int(region_count) + 1):
                    if label_id >= len(component_counts):
                        continue

                    pixel_count = int(component_counts[label_id])
                    if pixel_count < min_pixels:
                        continue

                    component_slice = component_slices[label_id - 1]
                    if component_slice is None:
                        continue

                    sub_labels = labels[component_slice]
                    region_mask = sub_labels == label_id
                    if not np.any(region_mask):
                        continue

                    sub_classes = sub_land_class[component_slice]
                    bare_pixels = int(np.count_nonzero(region_mask & (sub_classes == BARE_CLASS_ID)))
                    grass_pixels = int(np.count_nonzero(region_mask & (sub_classes == GRASS_CLASS_ID)))
                    valid_pixels = int(np.count_nonzero(region_mask))
                    if valid_pixels <= 0:
                        continue

                    bare_ratio = bare_pixels / valid_pixels
                    grass_ratio = grass_pixels / valid_pixels

                    if spec["type_code"] == "combo":
                        if bare_pixels <= 0 or grass_pixels <= 0:
                            continue
                        if bare_ratio < min_combo_bare_ratio:
                            continue

                    distance_map = ndimage.distance_transform_edt(
                        region_mask,
                        sampling=(pixel_height_m, pixel_width_m),
                    )
                    max_distance_m = float(distance_map.max())
                    core_width_m = 2.0 * max_distance_m
                    if core_width_m < min_core_width_m:
                        continue

                    core_pixels = int(np.count_nonzero(distance_map >= (min_core_width_m / 2.0)))
                    core_area_ha = core_pixels * pixel_area_ha
                    if core_area_ha < min_core_area_ha:
                        continue

                    component_col_start = int(component_slice[1].start)
                    component_row_start = int(component_slice[0].start)
                    component_transform = unit_transform * Affine.translation(
                        component_col_start,
                        component_row_start,
                    )

                    region_geom = component_polygon_geometry(region_mask, component_transform)
                    if region_geom is None:
                        continue

                    metric_geom = project_geometry(region_geom, target_crs, metric_crs)
                    if metric_geom is None or metric_geom.is_empty:
                        continue

                    geom_metrics = rotated_rectangle_metrics(metric_geom)
                    if geom_metrics["area_ha"] < float(spec["min_area_ha"]):
                        continue
                    if geom_metrics["aspect_ratio"] > max_aspect_ratio:
                        continue

                    point_basis = "区域最大内切点"
                    point_distance = distance_map
                    point_mask = region_mask

                    if bare_pixels > 0:
                        bare_region_mask = region_mask & (sub_classes == BARE_CLASS_ID)
                        if np.any(bare_region_mask):
                            bare_distance = ndimage.distance_transform_edt(
                                bare_region_mask,
                                sampling=(pixel_height_m, pixel_width_m),
                            )
                            if float(bare_distance.max()) > 0:
                                point_distance = bare_distance
                                point_mask = bare_region_mask
                                point_basis = "裸地内部优先点"

                    point_row_local, point_col_local = np.unravel_index(
                        int(np.argmax(point_distance)),
                        point_distance.shape,
                    )
                    if not point_mask[point_row_local, point_col_local]:
                        point_row_local, point_col_local = np.unravel_index(
                            int(np.argmax(distance_map)),
                            distance_map.shape,
                        )
                        point_basis = "区域最大内切点"

                    global_row = int(row_slice.start) + component_row_start + int(point_row_local)
                    global_col = int(col_slice.start) + component_col_start + int(point_col_local)
                    point_x, point_y = rasterio.transform.xy(
                        out_transform,
                        global_row,
                        global_col,
                        offset="center",
                    )

                    point_to_wgs84 = Transformer.from_crs(
                        target_crs,
                        "EPSG:4326",
                        always_xy=True,
                    )
                    point_lon, point_lat = point_to_wgs84.transform(
                        float(point_x),
                        float(point_y),
                    )

                    bare_area_ha = geom_metrics["area_ha"] * bare_ratio
                    grass_area_ha = geom_metrics["area_ha"] * grass_ratio
                    screen_score = candidate_screen_score(
                        type_code=spec["type_code"],
                        area_ha=geom_metrics["area_ha"],
                        core_width_m=core_width_m,
                        compactness=geom_metrics["compactness"],
                        rectangularity=geom_metrics["rectangularity"],
                        aspect_ratio=geom_metrics["aspect_ratio"],
                        bare_ratio=bare_ratio,
                    )

                    record = {
                        "candidate_id": candidate_id,
                        "unit_id": unit_id,
                        "unit_name": unit_name,
                        "candidate_level": spec["level"],
                        "candidate_type": spec["type_code"],
                        "candidate_name": spec["type_name"],
                        "score": screen_score,
                        "area_ha": round(float(geom_metrics["area_ha"]), 6),
                        "area_m2": round(float(geom_metrics["area_m2"]), 4),
                        "bare_ratio": round(float(bare_ratio), 6),
                        "grass_ratio": round(float(grass_ratio), 6),
                        "bare_area_ha": round(float(bare_area_ha), 6),
                        "grass_area_ha": round(float(grass_area_ha), 6),
                        "core_width_m": round(float(core_width_m), 4),
                        "core_area_ha": round(float(core_area_ha), 6),
                        "rectangle_width_m": round(float(geom_metrics["rectangle_width_m"]), 4),
                        "rectangle_length_m": round(float(geom_metrics["rectangle_length_m"]), 4),
                        "aspect_ratio": round(float(geom_metrics["aspect_ratio"]), 6),
                        "rectangularity": round(float(geom_metrics["rectangularity"]), 6),
                        "compactness": round(float(geom_metrics["compactness"]), 6),
                        "perimeter_m": round(float(geom_metrics["perimeter_m"]), 4),
                        "point_basis": point_basis,
                    }

                    point_record = {
                        "candidate_id": candidate_id,
                        "unit_id": unit_id,
                        "unit_name": unit_name,
                        "candidate_level": spec["level"],
                        "candidate_type": spec["type_code"],
                        "candidate_name": spec["type_name"],
                        "score": screen_score,
                        "point_basis": point_basis,
                        "core_width_m": round(float(core_width_m), 4),
                        "area_ha": round(float(geom_metrics["area_ha"]), 6),
                        "bare_ratio": round(float(bare_ratio), 6),
                        "lon": float(point_lon),
                        "lat": float(point_lat),
                    }

                    # 以组件局部窗口写入磁盘栅格
                    write_row_start = int(row_slice.start) + component_row_start
                    write_col_start = int(col_slice.start) + component_col_start
                    write_height, write_width = region_mask.shape
                    write_window = rasterio.windows.Window(
                        col_off=write_col_start,
                        row_off=write_row_start,
                        width=int(write_width),
                        height=int(write_height),
                    )

                    type_dataset = datasets_by_type[spec["type_code"]]
                    read_modify_write_candidate_window(
                        dataset=type_dataset,
                        window=write_window,
                        region_mask=region_mask,
                        fill_value=candidate_id,
                        priority_level=None,
                    )
                    read_modify_write_candidate_window(
                        dataset=priority_level_ds,
                        window=write_window,
                        region_mask=region_mask,
                        fill_value=int(spec["priority_level"]),
                        priority_level=int(spec["priority_level"]),
                    )
                    read_modify_write_candidate_window(
                        dataset=priority_id_ds,
                        window=write_window,
                        region_mask=region_mask,
                        fill_value=candidate_id,
                        priority_level=int(spec["priority_level"]),
                    )

                    region_records.append(record)
                    point_records_for_json.append(point_record)
                    candidate_id += 1

                del labels

            unit_reports.append(
                {
                    "unit_id": unit_id,
                    "unit_name": unit_name,
                    "status": "完成",
                    "window_rows": rows_count,
                    "window_cols": cols_count,
                    "window_pixels": window_pixels,
                    "candidate_count": len(region_records) - unit_candidate_start,
                    "point_count": len(point_records_for_json) - unit_point_start,
                    "message": "按处理单元完成筛选。",
                }
            )

    # 排序仅影响 CSV / JSON 展示，不改变已写入栅格中的 candidate_id
    if region_records:
        region_records = sorted(
            region_records,
            key=lambda item: float(item["score"]),
            reverse=True,
        )
    if point_records_for_json:
        point_records_for_json = sorted(
            point_records_for_json,
            key=lambda item: float(item["score"]),
            reverse=True,
        )

    summary_csv = candidate_dir / "candidate_sites_summary.csv"
    with summary_csv.open("w", newline="", encoding="utf-8-sig") as f:
        fieldnames = [
            "candidate_id",
            "unit_id",
            "unit_name",
            "candidate_level",
            "candidate_type",
            "candidate_name",
            "score",
            "area_ha",
            "bare_ratio",
            "grass_ratio",
            "bare_area_ha",
            "grass_area_ha",
            "core_width_m",
            "core_area_ha",
            "rectangle_width_m",
            "rectangle_length_m",
            "aspect_ratio",
            "rectangularity",
            "compactness",
            "point_basis",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for record in region_records:
            writer.writerow({key: record.get(key) for key in fieldnames})

    processing_report_path = write_unit_processing_report(
        candidate_dir=candidate_dir,
        unit_reports=unit_reports,
    )

    points_json_path = write_candidate_point_json(
        point_records=point_records_for_json,
        candidate_dir=candidate_dir,
    )

    preview_layers = save_candidate_preview_layers(
        raster_paths={
            "bare": raster_paths["bare"],
            "combo": raster_paths["combo"],
            "grass": raster_paths["grass"],
        },
        candidate_dir=candidate_dir,
        max_preview_size=max_preview_size,
    )

    counts_by_type = {
        "bare": sum(1 for item in region_records if item["candidate_type"] == "bare"),
        "combo": sum(1 for item in region_records if item["candidate_type"] == "combo"),
        "grass": sum(1 for item in region_records if item["candidate_type"] == "grass"),
    }

    completed_unit_count = sum(1 for item in unit_reports if item["status"] == "完成")
    skipped_unit_count = sum(1 for item in unit_reports if item["status"] == "跳过")

    candidate_manifest = {
        "enabled": True,
        "processing_mode": "feature_by_feature_raster_outputs",
        "unit_interpretation": (
            "边界 SHP 中每个面要素被视为一个处理单元。"
            "上传乡镇边界时即为按乡镇依次处理。"
        ),
        "output_format_policy": {
            "candidate_regions": "GeoTIFF raster outputs, no candidate region GeoJSON is generated.",
            "candidate_points": "Lightweight JSON in standard/amap coordinate variants.",
            "web_display": "Transparent PNG previews generated from candidate GeoTIFF rasters.",
        },
        "method": {
            "priority": [
                "一级：裸地主导候选区",
                "二级：裸地-草地组合候选区",
                "三级：草地备选区",
            ],
            "filters": {
                "minimum_area": "按候选类型分别设置",
                "minimum_core_width_m": min_core_width_m,
                "minimum_core_area_ha": min_core_area_ha,
                "maximum_aspect_ratio": max_aspect_ratio,
                "minimum_combo_bare_ratio": min_combo_bare_ratio,
            },
            "point_rule": "优先裸地内部最大内切点；无可用裸地时取区域最大内切点。",
            "priority_raster_policy": "priority_level raster keeps bare > combo > grass in overlapping cells.",
        },
        "metric_crs": metric_crs_text,
        "pixel_metric_estimation": {
            "pixel_width_m": pixel_width_m,
            "pixel_height_m": pixel_height_m,
            "pixel_area_ha": pixel_area_ha,
        },
        "unit_summary": {
            "total_units": len(unit_reports),
            "completed_units": completed_unit_count,
            "skipped_units": skipped_unit_count,
        },
        "counts_by_type": counts_by_type,
        "region_count": len(region_records),
        "point_count": len(point_records_for_json),
        "rasters": {
            "priority_level": raster_paths["priority_level"].name,
            "priority_id": raster_paths["priority_id"].name,
            "bare_region_id": raster_paths["bare"].name,
            "combo_region_id": raster_paths["combo"].name,
            "grass_region_id": raster_paths["grass"].name,
        },
        "outputs": {
            "candidate_points_json": points_json_path.name,
            "summary_csv": summary_csv.name,
            "township_processing_report_csv": processing_report_path.name,
            "preview_png_count": len(preview_layers),
        },
        "parameters": candidate_params,
    }

    manifest_path = candidate_dir / "candidate_sites_manifest.json"
    manifest_path.write_text(
        json.dumps(candidate_manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    note = (
        f"已按 {len(unit_reports)} 个乡镇 / 处理单元依次筛选；"
        f"完成 {completed_unit_count} 个，跳过 {skipped_unit_count} 个。"
        "候选区结果保留为 GeoTIFF 栅格，不生成候选区 GeoJSON；"
        "网页展示使用候选区栅格生成的透明 PNG。"
    )

    static_prefix = f"results/{result_dir.name}/candidate_sites"

    return {
        "enabled": True,
        "region_count": len(region_records),
        "point_count": len(point_records_for_json),
        "counts_by_type": counts_by_type,
        "unit_summary": {
            "total_units": len(unit_reports),
            "completed_units": completed_unit_count,
            "skipped_units": skipped_unit_count,
        },
        "preview_layers": preview_layers,
        "points_url": url_for(
            "static",
            filename=f"{static_prefix}/{points_json_path.name}",
        ),
        "raster_urls": {
            "priority_level": url_for(
                "static",
                filename=f"{static_prefix}/{raster_paths['priority_level'].name}",
            ),
            "priority_id": url_for(
                "static",
                filename=f"{static_prefix}/{raster_paths['priority_id'].name}",
            ),
            "bare_region_id": url_for(
                "static",
                filename=f"{static_prefix}/{raster_paths['bare'].name}",
            ),
            "combo_region_id": url_for(
                "static",
                filename=f"{static_prefix}/{raster_paths['combo'].name}",
            ),
            "grass_region_id": url_for(
                "static",
                filename=f"{static_prefix}/{raster_paths['grass'].name}",
            ),
        },
        "summary_url": url_for(
            "static",
            filename=f"{static_prefix}/{summary_csv.name}",
        ),
        "processing_report_url": url_for(
            "static",
            filename=f"{static_prefix}/{processing_report_path.name}",
        ),
        "manifest_url": url_for(
            "static",
            filename=f"{static_prefix}/{manifest_path.name}",
        ),
        "parameters": candidate_params,
        "note": note,
    }


def save_analysis_geotiff_and_stats(
    tif_paths: list[Path],
    boundary: gpd.GeoDataFrame,
    categories: dict[int, dict[str, Any]],
    ignore_values: list[int],
    result_dir: Path,
    generate_candidates: bool,
    candidate_params: dict[str, float],
    max_preview_size: int,
) -> dict[str, Any]:
    """
    生成用于后续选址规划的分析级成果：
    1) 边界内全分辨率分类 GeoTIFF，保留类别编码、CRS、仿射变换；
    2) 未做 GCJ-02 显示偏移的边界 GeoJSON；
    3) 全分辨率类别统计 CSV；
    4) manifest.json，记录产物和空间参考信息。

    这些成果与网页显示 PNG 分离：PNG 只用于浏览器预览，不可替代分析栅格。
    """
    analysis_dir = result_dir / "analysis_ready"
    analysis_dir.mkdir(parents=True, exist_ok=True)

    datasets: list[rasterio.io.DatasetReader] = []
    try:
        for tif_path in tif_paths:
            ds = rasterio.open(tif_path)
            if ds.crs is None:
                raise ValueError(f"{tif_path.name} 缺少坐标系。")
            if ds.count < 1:
                raise ValueError(f"{tif_path.name} 没有可读波段。")
            datasets.append(ds)

        target_crs = datasets[0].crs
        for ds in datasets[1:]:
            if ds.crs != target_crs:
                raise ValueError(
                    "多个 TIF 坐标系不一致，无法生成统一的分析级 GeoTIFF。"
                )

        boundary_raster_crs = boundary.to_crs(target_crs)
        width_est, height_est, pixel_est = estimate_native_grid_size(
            datasets,
            boundary_raster_crs,
        )

        if pixel_est > MAX_ANALYSIS_PIXELS:
            raise ValueError(
                f"分析级裁剪预计约 {pixel_est:,} 像元，超过安全阈值 "
                f"{MAX_ANALYSIS_PIXELS:,}。"
                "可取消“生成分析级成果”仅做预览，或缩小边界后再处理。"
            )

        left, bottom, right, top = boundary_raster_crs.total_bounds

        mosaic, out_transform = merge(
            datasets,
            bounds=(left, bottom, right, top),
            indexes=1,
            nodata=NODATA_CLASS,
            dtype="int32",
            resampling=Resampling.nearest,
        )

        land_class = mosaic[0].astype(np.int32, copy=False)

        geoms = [geom.__geo_interface__ for geom in boundary_raster_crs.geometry]
        inside = geometry_mask(
            geoms,
            transform=out_transform,
            invert=True,
            out_shape=land_class.shape,
        )

        land_class[~inside] = NODATA_CLASS
        for value in ignore_values:
            land_class[land_class == int(value)] = NODATA_CLASS

        valid = land_class != NODATA_CLASS
        if not np.any(valid):
            raise ValueError("分析级裁剪后未找到有效分类像元。")

        values, counts = np.unique(land_class[valid], return_counts=True)
        total = int(counts.sum())

        for value in values:
            class_id = int(value)
            if class_id not in categories:
                categories[class_id] = make_unknown_category(class_id)

        tif_out = analysis_dir / "landcover_clipped_fullres.tif"
        height, width = land_class.shape

        profile = {
            "driver": "GTiff",
            "height": int(height),
            "width": int(width),
            "count": 1,
            "dtype": "int32",
            "crs": target_crs,
            "transform": out_transform,
            "nodata": NODATA_CLASS,
            "compress": "LZW",
            "tiled": True,
            "BIGTIFF": "IF_SAFER",
        }

        with rasterio.open(tif_out, "w", **profile) as dst:
            dst.write(land_class, 1)
            dst.update_tags(
                dataset_role="analysis_ready_landcover",
                landcover_product="GLC_FCS10",
                class_encoding="integer categorical codes",
                nodata_value=str(NODATA_CLASS),
            )

        # 分析边界不做高德显示偏移，固定导出为标准 WGS84 GeoJSON。
        boundary_analysis = boundary.to_crs("EPSG:4326")
        boundary_out = analysis_dir / "boundary_wgs84.geojson"
        boundary_analysis.to_file(boundary_out, driver="GeoJSON")

        stats_out = analysis_dir / "class_statistics_fullres.csv"
        with stats_out.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["class_id", "label_zh", "pixel_count", "ratio_percent", "color"])
            for value, count in zip(values, counts):
                class_id = int(value)
                count_int = int(count)
                category = categories[class_id]
                ratio = count_int / total * 100.0
                writer.writerow([
                    class_id,
                    category["label"],
                    count_int,
                    round(ratio, 6),
                    category["color"],
                ])

        bounds_native = list(
            rasterio.transform.array_bounds(height, width, out_transform)
        )

        if generate_candidates:
            candidate_artifacts = generate_candidate_site_artifacts(
                land_class=land_class,
                out_transform=out_transform,
                target_crs=target_crs,
                boundary=boundary,
                result_dir=result_dir,
                candidate_params=candidate_params,
                max_preview_size=max_preview_size,
            )
        else:
            candidate_artifacts = {
                "enabled": False,
                "note": "本次未启用裸地/草地候选区筛选。",
            }

        manifest = {
            "format_assessment": {
                "analysis_ready": True,
                "reason": (
                    "后续选址规划需保留分类编码、空间参考与精确边界；"
                    "该目录已输出全分辨率 GeoTIFF 和标准 WGS84 边界。"
                ),
            },
            "raster": {
                "path": tif_out.name,
                "dtype": "int32",
                "nodata": NODATA_CLASS,
                "crs": target_crs.to_string() if target_crs else None,
                "width": int(width),
                "height": int(height),
                "bounds_native_crs": bounds_native,
                "categorical": True,
            },
            "boundary": {
                "path": boundary_out.name,
                "crs": "EPSG:4326",
                "display_shift_applied": False,
            },
            "statistics": {
                "path": stats_out.name,
                "basis": "full_resolution clipped categorical raster",
                "valid_pixel_count": total,
            },
            "inputs": {
                "ignore_values": ignore_values,
                "generate_candidates": generate_candidates,
                "candidate_parameters": candidate_params,
            },
            "candidate_screening": {
                "enabled": bool(candidate_artifacts.get("enabled", False)),
                "region_count": int(candidate_artifacts.get("region_count", 0) or 0),
                "point_count": int(candidate_artifacts.get("point_count", 0) or 0),
            },
        }

        manifest_out = analysis_dir / "manifest.json"
        manifest_out.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        return {
            "enabled": True,
            "raster_url": url_for(
                "static",
                filename=f"results/{result_dir.name}/analysis_ready/{tif_out.name}",
            ),
            "boundary_url": url_for(
                "static",
                filename=f"results/{result_dir.name}/analysis_ready/{boundary_out.name}",
            ),
            "stats_url": url_for(
                "static",
                filename=f"results/{result_dir.name}/analysis_ready/{stats_out.name}",
            ),
            "manifest_url": url_for(
                "static",
                filename=f"results/{result_dir.name}/analysis_ready/{manifest_out.name}",
            ),
            "valid_pixel_count": total,
            "native_width": int(width),
            "native_height": int(height),
            "estimated_native_width": int(width_est),
            "estimated_native_height": int(height_est),
            "candidate_artifacts": candidate_artifacts,
            "note": (
                "该 GeoTIFF 保留类别编码和空间参考，可作为后续选址规划的土地覆盖基础栅格。"
            ),
        }

    finally:
        for ds in datasets:
            ds.close()


def save_analysis_artifacts(
    generate_analysis: bool,
    generate_candidates: bool,
    tif_paths: list[Path],
    boundary: gpd.GeoDataFrame,
    categories: dict[int, dict[str, Any]],
    ignore_values: list[int],
    result_dir: Path,
    candidate_params: dict[str, float],
    max_preview_size: int,
) -> dict[str, Any]:
    if not generate_analysis:
        return {
            "enabled": False,
            "candidate_artifacts": {
                "enabled": False,
                "note": "候选区筛选依赖分析级全分辨率分类栅格，因此未执行。",
            },
            "note": (
                "本次未生成分析级 GeoTIFF。当前网页 PNG 仅适合展示，不建议直接用于选址规划。"
            ),
        }

    return save_analysis_geotiff_and_stats(
        tif_paths=tif_paths,
        boundary=boundary,
        categories=categories,
        ignore_values=ignore_values,
        result_dir=result_dir,
        generate_candidates=generate_candidates,
        candidate_params=candidate_params,
        max_preview_size=max_preview_size,
    )


def save_boundary_geojson(
    boundary: gpd.GeoDataFrame,
    result_dir: Path,
) -> dict[str, str]:
    """
    同时输出两套网页显示边界：
    - standard：标准 WGS84，适配 ArcGIS 等常规 EPSG:3857 底图；
    - amap：GCJ-02 近似显示纠偏，适配高德底图。
    """
    boundary_standard = boundary.to_crs("EPSG:4326")
    standard_path = result_dir / "boundary_standard.geojson"
    boundary_standard.to_file(standard_path, driver="GeoJSON")

    if AMAP_PREVIEW_SHIFT:
        boundary_amap = shift_boundary_to_gcj02(boundary_standard)
    else:
        boundary_amap = boundary_standard.copy()

    amap_path = result_dir / "boundary_amap.geojson"
    boundary_amap.to_file(amap_path, driver="GeoJSON")

    return {
        "standard": url_for(
            "static",
            filename=f"results/{result_dir.name}/{standard_path.name}",
        ),
        "amap": url_for(
            "static",
            filename=f"results/{result_dir.name}/{amap_path.name}",
        ),
    }


def save_category_png_layers(
    preview_3857: np.ndarray,
    preview_transform: Affine,
    categories: dict[int, dict[str, Any]],
    stats: dict[int, dict[str, Any]],
    result_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, list[float] | None]]:
    """
    生成分类透明 PNG，并为不同底图返回各自的显示范围：
    - standard：标准 EPSG:3857 范围，适配 ArcGIS；
    - amap：近似 GCJ-02 偏移后的显示范围，适配高德瓦片。
    """
    layers: list[dict[str, Any]] = []
    map_extents: dict[str, list[float] | None] = {
        "standard": None,
        "amap": None,
    }

    def expand_extent(
        current: list[float] | None,
        extent: list[float],
    ) -> list[float]:
        if current is None:
            return extent.copy()
        return [
            min(current[0], extent[0]),
            min(current[1], extent[1]),
            max(current[2], extent[2]),
            max(current[3], extent[3]),
        ]

    for class_id in present_class_values(preview_3857):
        category = categories[class_id]
        mask = preview_3857 == class_id

        rows, cols = np.where(mask)
        if rows.size == 0 or cols.size == 0:
            continue

        min_row = int(rows.min())
        max_row = int(rows.max()) + 1
        min_col = int(cols.min())
        max_col = int(cols.max()) + 1

        cropped = preview_3857[min_row:max_row, min_col:max_col]
        crop_transform = preview_transform * Affine.translation(min_col, min_row)

        height, width = cropped.shape
        standard_extent = list(
            rasterio.transform.array_bounds(height, width, crop_transform)
        )

        if AMAP_PREVIEW_SHIFT:
            amap_extent = amap_correct_extent_from_3857(standard_extent)
        else:
            amap_extent = standard_extent.copy()

        map_extents["standard"] = expand_extent(
            map_extents["standard"],
            standard_extent,
        )
        map_extents["amap"] = expand_extent(
            map_extents["amap"],
            amap_extent,
        )

        rgba = np.zeros((height, width, 4), dtype=np.uint8)
        r, g, b = category["color_rgb"]
        alpha = category["alpha"]
        rgba[cropped == class_id] = (r, g, b, alpha)

        filename = f"class_{class_id}.png"
        out_png = result_dir / filename
        Image.fromarray(rgba, mode="RGBA").save(out_png, optimize=True)

        layers.append(
            {
                "class_id": class_id,
                "label": category["label"],
                "color": category["color"],
                "unknown": bool(category.get("unknown", False)),
                "url": url_for(
                    "static",
                    filename=f"results/{result_dir.name}/{filename}",
                ),
                "extents": {
                    "standard": standard_extent,
                    "amap": amap_extent,
                },
                "stats": stats.get(class_id, {}),
            }
        )

    layers.sort(key=lambda item: item["class_id"])
    return layers, map_extents


# ============================================================
# 主处理流程

# ============================================================
# 主处理流程
# ============================================================

def process_request_files(
    tif_paths: list[Path],
    qml_path: Path,
    boundary_zip: Path,
    result_dir: Path,
    max_preview_size: int,
    ignore_values: list[int],
    generate_analysis: bool,
    generate_candidates: bool,
    candidate_params: dict[str, float],
) -> dict[str, Any]:
    categories = parse_qml_palette(qml_path)
    boundary = load_boundary(boundary_zip, result_dir / "boundary_src")

    land_class, out_transform, raster_crs, boundary_raster_crs, scale = preview_mosaic_and_clip(
        tif_paths=tif_paths,
        boundary=boundary,
        max_preview_size=max_preview_size,
        ignore_values=ignore_values,
    )

    class_values = present_class_values(land_class)
    if not class_values:
        raise ValueError("边界内未找到有效分类像元。请检查边界、TIF 和忽略值设置。")

    for class_id in class_values:
        if class_id not in categories:
            categories[class_id] = make_unknown_category(class_id)

    stats = compute_preview_stats(land_class, categories)

    preview_3857, preview_transform = reproject_preview_to_3857(
        land_class=land_class,
        src_transform=out_transform,
        src_crs=raster_crs,
        max_preview_size=max_preview_size,
    )

    layers, map_extents = save_category_png_layers(
        preview_3857=preview_3857,
        preview_transform=preview_transform,
        categories=categories,
        stats=stats,
        result_dir=result_dir,
    )

    if not layers:
        raise ValueError("未生成可显示图层。请检查输入数据。")

    boundary_urls = save_boundary_geojson(boundary, result_dir)
    analysis_artifacts = save_analysis_artifacts(
        generate_analysis=generate_analysis,
        generate_candidates=generate_candidates,
        tif_paths=tif_paths,
        boundary=boundary,
        categories=categories,
        ignore_values=ignore_values,
        result_dir=result_dir,
        candidate_params=candidate_params,
        max_preview_size=max_preview_size,
    )
    candidate_artifacts = analysis_artifacts.get(
        "candidate_artifacts",
        {
            "enabled": False,
            "note": "未生成候选区筛选结果。",
        },
    )

    return {
        "layers": layers,
        "boundary_urls": boundary_urls,
        "analysis_artifacts": analysis_artifacts,
        "candidate_artifacts": candidate_artifacts,
        "map_extents": map_extents,
        "present_class_ids": class_values,
        "class_count": len(layers),
        "ignore_values": ignore_values,
        "preview_size": {
            "source_rows": int(land_class.shape[0]),
            "source_cols": int(land_class.shape[1]),
            "web_rows": int(preview_3857.shape[0]),
            "web_cols": int(preview_3857.shape[1]),
            "source_downsample_scale": round(float(scale), 4),
        },
        "note": "统计为 Web 预览数组的像元统计，适合分类概览，不等同于全分辨率精确面积统计。",
    }


# ============================================================
# Flask 路由
# ============================================================

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/process", methods=["POST"])
def api_process():
    try:
        tif_files = request.files.getlist("tifs")
        qml_file = request.files.get("qml")
        boundary_zip_file = request.files.get("boundary_zip")

        if not tif_files or not any(file.filename for file in tif_files):
            raise ValueError("请至少选择一个 TIF 文件。")
        if qml_file is None or not qml_file.filename:
            raise ValueError("请选择 QML 样式文件。")
        if boundary_zip_file is None or not boundary_zip_file.filename:
            raise ValueError("请选择边界 Shapefile ZIP。")

        for tif in tif_files:
            if not check_suffix(tif.filename, ALLOWED_TIF):
                raise ValueError(f"TIF 文件扩展名不支持：{tif.filename}")

        if not check_suffix(qml_file.filename, ALLOWED_QML):
            raise ValueError("QML 文件扩展名必须为 .qml 或 .xml。")

        if not check_suffix(boundary_zip_file.filename, ALLOWED_ZIP):
            raise ValueError("边界文件必须是 .zip。")

        max_preview_size = parse_positive_int(
            request.form.get("max_preview_size"),
            default=5000,
            low=800,
            high=12000,
        )
        ignore_values = parse_int_list(request.form.get("ignore_values"), default=[0])
        generate_analysis = request.form.get("generate_analysis") == "on"
        generate_candidates = request.form.get("generate_candidates") == "on"

        # 候选区筛选依赖全分辨率分析栅格；一旦启用候选区筛选，自动保留分析级成果。
        if generate_candidates:
            generate_analysis = True

        candidate_params = {
            "min_bare_area_ha": parse_float_field(
                request.form.get("min_bare_area_ha"),
                default=5.0,
                low=0.01,
                high=1_000_000.0,
                label="裸地主导区最小面积",
            ),
            "min_combo_area_ha": parse_float_field(
                request.form.get("min_combo_area_ha"),
                default=10.0,
                low=0.01,
                high=1_000_000.0,
                label="裸地-草地组合区最小面积",
            ),
            "min_grass_area_ha": parse_float_field(
                request.form.get("min_grass_area_ha"),
                default=20.0,
                low=0.01,
                high=1_000_000.0,
                label="草地备选区最小面积",
            ),
            "min_core_width_m": parse_float_field(
                request.form.get("min_core_width_m"),
                default=150.0,
                low=1.0,
                high=100_000.0,
                label="最小核心宽度",
            ),
            "min_core_area_ha": parse_float_field(
                request.form.get("min_core_area_ha"),
                default=0.5,
                low=0.0,
                high=1_000_000.0,
                label="最小核心区面积",
            ),
            "max_aspect_ratio": parse_float_field(
                request.form.get("max_aspect_ratio"),
                default=5.0,
                low=1.0,
                high=1000.0,
                label="最大长宽比",
            ),
            "min_combo_bare_ratio": parse_float_field(
                request.form.get("min_combo_bare_ratio"),
                default=0.15,
                low=0.0,
                high=1.0,
                label="组合区最小裸地占比",
            ),
        }

        job_id = uuid.uuid4().hex[:12]
        upload_dir = UPLOAD_ROOT / job_id
        result_dir = RESULT_ROOT / job_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        result_dir.mkdir(parents=True, exist_ok=True)

        tif_paths: list[Path] = []
        for index, tif in enumerate(tif_files, start=1):
            safe_name = secure_filename(tif.filename) or f"raster_{index}.tif"
            out_path = upload_dir / f"{index:02d}_{safe_name}"
            tif.save(out_path)
            tif_paths.append(out_path)

        qml_name = secure_filename(qml_file.filename) or "style.qml"
        qml_path = upload_dir / qml_name
        qml_file.save(qml_path)

        zip_name = secure_filename(boundary_zip_file.filename) or "boundary.zip"
        boundary_zip_path = upload_dir / zip_name
        boundary_zip_file.save(boundary_zip_path)

        result = process_request_files(
            tif_paths=tif_paths,
            qml_path=qml_path,
            boundary_zip=boundary_zip_path,
            result_dir=result_dir,
            max_preview_size=max_preview_size,
            ignore_values=ignore_values,
            generate_analysis=generate_analysis,
            generate_candidates=generate_candidates,
            candidate_params=candidate_params,
        )

        result["job_id"] = job_id
        return jsonify({"ok": True, "result": result})

    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
