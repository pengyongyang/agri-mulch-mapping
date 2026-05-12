const amapUrls = [
    "https://webrd01.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
    "https://webrd02.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
    "https://webrd03.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
    "https://webrd04.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
];

const baseLayers = {
    amap: new ol.layer.Tile({
        visible: true,
        source: new ol.source.XYZ({
            urls: amapUrls,
            crossOrigin: "anonymous",
            attributions: "底图 © 高德地图",
        }),
    }),
    arcgis_topo: new ol.layer.Tile({
        visible: false,
        source: new ol.source.XYZ({
            url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
            crossOrigin: "anonymous",
            attributions: "Tiles © ArcGIS",
        }),
    }),
    arcgis_imagery: new ol.layer.Tile({
        visible: false,
        source: new ol.source.XYZ({
            url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
            crossOrigin: "anonymous",
            attributions: "Imagery © ArcGIS",
        }),
    }),
};

const map = new ol.Map({
    target: "map",
    layers: [
        baseLayers.amap,
        baseLayers.arcgis_topo,
        baseLayers.arcgis_imagery,
    ],
    view: new ol.View({
        center: ol.proj.fromLonLat([86.20, 44.35]),
        zoom: 8,
        minZoom: 2,
        maxZoom: 19,
    }),
    controls: ol.control.defaults.defaults({
        attributionOptions: {
            collapsible: false,
        },
    }),
});

let currentBasemapKey = "amap";
let latestResult = null;

function displayAlignmentKey() {
    return currentBasemapKey === "amap" ? "amap" : "standard";
}

const uploadForm = document.getElementById("uploadForm");
const processBtn = document.getElementById("processBtn");
const statusBox = document.getElementById("status");
const layerControl = document.getElementById("layerControl");
const summaryBox = document.getElementById("summary");
const showAllBtn = document.getElementById("showAllBtn");
const hideAllBtn = document.getElementById("hideAllBtn");
const opacityRange = document.getElementById("opacityRange");
const opacityValue = document.getElementById("opacityValue");
const analysisReadyBox = document.getElementById("analysisReadyBox");
const candidateReadyBox = document.getElementById("candidateReadyBox");
const candidateRegionsToggleBtn = document.getElementById("candidateRegionsToggleBtn");
const candidatePointsToggleBtn = document.getElementById("candidatePointsToggleBtn");
const basemapSwitcher = document.getElementById("basemapSwitcher");

let classLayers = [];
let boundaryLayer = null;
let candidateRegionLayers = [];
let candidatePointLayer = null;
let candidateRegionsVisible = true;
let candidatePointsVisible = true;

function setStatus(message, type = "idle") {
    statusBox.textContent = message;
    statusBox.className = `status ${type}`;
}

function resetResultLayers() {
    latestResult = null;
    classLayers.forEach((entry) => map.removeLayer(entry.layer));
    classLayers = [];

    if (boundaryLayer) {
        map.removeLayer(boundaryLayer);
        boundaryLayer = null;
    }

    candidateRegionLayers.forEach((layer) => map.removeLayer(layer));
    candidateRegionLayers = [];

    if (candidatePointLayer) {
        map.removeLayer(candidatePointLayer);
        candidatePointLayer = null;
    }

    candidateRegionsVisible = true;
    candidatePointsVisible = true;
    candidateRegionsToggleBtn.disabled = true;
    candidatePointsToggleBtn.disabled = true;
    candidateRegionsToggleBtn.textContent = "隐藏候选区";
    candidatePointsToggleBtn.textContent = "隐藏候选点";

    layerControl.innerHTML = "";
    summaryBox.textContent = "尚未处理数据。";
    analysisReadyBox.textContent = "尚未生成分析级成果。";
    candidateReadyBox.className = "candidate-ready muted";
    candidateReadyBox.textContent = "尚未生成裸地 / 草地候选区。";
    showAllBtn.disabled = true;
    hideAllBtn.disabled = true;
    opacityRange.disabled = true;
}

function makeImageLayer(item, opacity) {
    const key = displayAlignmentKey();
    const extent = item.extents?.[key] || item.extent;

    return new ol.layer.Image({
        visible: true,
        opacity,
        source: new ol.source.ImageStatic({
            url: item.url,
            projection: "EPSG:3857",
            imageExtent: extent,
        }),
    });
}

function addBoundaryLayer(url) {
    if (boundaryLayer) {
        map.removeLayer(boundaryLayer);
        boundaryLayer = null;
    }

    boundaryLayer = new ol.layer.Vector({
        source: new ol.source.Vector({
            url,
            format: new ol.format.GeoJSON({
                dataProjection: "EPSG:4326",
                featureProjection: "EPSG:3857",
            }),
        }),
        style: new ol.style.Style({
            stroke: new ol.style.Stroke({
                color: "#111827",
                width: 2,
                lineDash: [8, 5],
            }),
            fill: new ol.style.Fill({
                color: "rgba(255, 255, 255, 0.02)",
            }),
        }),
    });

    map.addLayer(boundaryLayer);
}



function setBasemap(nextKey) {
    if (!baseLayers[nextKey]) {
        return;
    }

    currentBasemapKey = nextKey;

    Object.entries(baseLayers).forEach(([key, layer]) => {
        layer.setVisible(key === nextKey);
    });

    refreshOverlayAlignment();
}

function refreshOverlayAlignment() {
    if (!latestResult) {
        return;
    }

    const alignmentKey = displayAlignmentKey();

    classLayers.forEach((entry) => {
        const extent = entry.item.extents?.[alignmentKey] || entry.item.extent;
        entry.layer.setSource(
            new ol.source.ImageStatic({
                url: entry.item.url,
                projection: "EPSG:3857",
                imageExtent: extent,
            })
        );
    });

    const boundaryUrl = latestResult.boundary_urls?.[alignmentKey];
    if (boundaryUrl) {
        addBoundaryLayer(boundaryUrl);
    }

    reloadCandidateLayers();
}


function candidatePointStyle(feature) {
    const type = feature.get("candidate_type");
    let color = "#dc2626";
    if (type === "combo") {
        color = "#ea580c";
    } else if (type === "grass") {
        color = "#15803d";
    }

    return new ol.style.Style({
        image: new ol.style.Circle({
            radius: 5,
            fill: new ol.style.Fill({ color }),
            stroke: new ol.style.Stroke({ color: "#ffffff", width: 1.5 }),
        }),
    });
}

function removeCandidateLayers() {
    candidateRegionLayers.forEach((layer) => map.removeLayer(layer));
    candidateRegionLayers = [];

    if (candidatePointLayer) {
        map.removeLayer(candidatePointLayer);
        candidatePointLayer = null;
    }
}

function makeCandidateImageLayer(item) {
    const alignmentKey = displayAlignmentKey();
    const extent = item.extents?.[alignmentKey];

    return new ol.layer.Image({
        visible: candidateRegionsVisible,
        opacity: 0.78,
        source: new ol.source.ImageStatic({
            url: item.url,
            projection: "EPSG:3857",
            imageExtent: extent,
        }),
    });
}

async function buildCandidatePointLayer(artifacts) {
    if (!artifacts?.points_url) {
        return null;
    }

    const response = await fetch(artifacts.points_url, { cache: "no-store" });
    if (!response.ok) {
        throw new Error("候选点 JSON 加载失败。");
    }

    const payload = await response.json();
    const alignmentKey = displayAlignmentKey();
    const points = payload?.[alignmentKey] || [];

    const features = points.map((item) => {
        const feature = new ol.Feature({
            geometry: new ol.geom.Point(
                ol.proj.fromLonLat([Number(item.lon), Number(item.lat)])
            ),
            ...item,
        });
        return feature;
    });

    return new ol.layer.Vector({
        visible: candidatePointsVisible,
        source: new ol.source.Vector({ features }),
        style: candidatePointStyle,
    });
}

async function addCandidateLayers(artifacts) {
    removeCandidateLayers();

    if (!artifacts || !artifacts.enabled) {
        candidateRegionsToggleBtn.disabled = true;
        candidatePointsToggleBtn.disabled = true;
        return;
    }

    const previewLayers = artifacts.preview_layers || [];
    previewLayers.forEach((item) => {
        const layer = makeCandidateImageLayer(item);
        map.addLayer(layer);
        candidateRegionLayers.push(layer);
    });

    try {
        candidatePointLayer = await buildCandidatePointLayer(artifacts);
        if (candidatePointLayer) {
            map.addLayer(candidatePointLayer);
        }
    } catch (error) {
        console.warn(error);
    }

    candidateRegionsToggleBtn.disabled = candidateRegionLayers.length === 0;
    candidatePointsToggleBtn.disabled = !candidatePointLayer;
}

function reloadCandidateLayers() {
    if (!latestResult?.candidate_artifacts) {
        return;
    }
    addCandidateLayers(latestResult.candidate_artifacts);
}

function renderCandidateArtifacts(artifacts) {
    if (!artifacts || !artifacts.enabled) {
        candidateReadyBox.className = "candidate-ready muted";
        candidateReadyBox.innerHTML = escapeHtml(
            artifacts?.note || "本次未生成候选区筛选结果。"
        );
        candidateRegionsToggleBtn.disabled = true;
        candidatePointsToggleBtn.disabled = true;
        return;
    }

    const counts = artifacts.counts_by_type || {};
    const bareCount = Number(counts.bare || 0);
    const comboCount = Number(counts.combo || 0);
    const grassCount = Number(counts.grass || 0);

    candidateReadyBox.className = "candidate-ready";
    candidateReadyBox.innerHTML = `
        <p>
            共筛选 <strong>${formatNumber(artifacts.region_count)}</strong> 个候选区，
            <strong>${formatNumber(artifacts.point_count)}</strong> 个候选点。
        </p>
        <p class="muted">
            处理单元：${formatNumber(artifacts.unit_summary?.total_units || 0)} 个；
            完成 ${formatNumber(artifacts.unit_summary?.completed_units || 0)} 个；
            跳过 ${formatNumber(artifacts.unit_summary?.skipped_units || 0)} 个。
        </p>
        <div class="candidate-count-grid">
            <div><span>一级裸地</span><strong>${formatNumber(bareCount)}</strong></div>
            <div><span>二级组合区</span><strong>${formatNumber(comboCount)}</strong></div>
            <div><span>三级草地</span><strong>${formatNumber(grassCount)}</strong></div>
        </div>
        <div class="download-links">
            <a href="${artifacts.raster_urls.priority_level}" download>下载候选优先级 GeoTIFF</a>
            <a href="${artifacts.raster_urls.priority_id}" download>下载候选优先级 ID GeoTIFF</a>
            <a href="${artifacts.raster_urls.bare_region_id}" download>下载裸地候选 ID GeoTIFF</a>
            <a href="${artifacts.raster_urls.combo_region_id}" download>下载组合区候选 ID GeoTIFF</a>
            <a href="${artifacts.raster_urls.grass_region_id}" download>下载草地候选 ID GeoTIFF</a>
            <a href="${artifacts.points_url}" download>下载候选点 JSON</a>
            <a href="${artifacts.summary_url}" download>下载候选区统计 CSV</a>
            <a href="${artifacts.processing_report_url}" download>下载乡镇处理报告 CSV</a>
            <a href="${artifacts.manifest_url}" download>下载候选区说明 JSON</a>
        </div>
        <p class="muted">${escapeHtml(artifacts.note || "")}</p>
    `;
}


function renderAnalysisArtifacts(artifacts) {
    if (!artifacts || !artifacts.enabled) {
        analysisReadyBox.className = "analysis-ready muted";
        analysisReadyBox.innerHTML = escapeHtml(
            artifacts?.note || "本次未生成分析级成果。"
        );
        return;
    }

    analysisReadyBox.className = "analysis-ready";
    analysisReadyBox.innerHTML = `
        <p>
            已生成适合后续选址规划的分析级数据：
            <strong>${formatNumber(artifacts.native_width)} × ${formatNumber(artifacts.native_height)}</strong>
            像元，保留分类编码与空间参考。
        </p>
        <div class="download-links">
            <a href="${artifacts.raster_url}" download>下载裁剪 GeoTIFF</a>
            <a href="${artifacts.boundary_url}" download>下载标准边界 GeoJSON</a>
            <a href="${artifacts.stats_url}" download>下载全分辨率统计 CSV</a>
            <a href="${artifacts.manifest_url}" download>下载 manifest.json</a>
        </div>
        <p class="muted">${escapeHtml(artifacts.note || "")}</p>
    `;
}

function renderLayerControls(items) {
    layerControl.innerHTML = "";
    const currentOpacity = Number(opacityRange.value);

    items.forEach((entry) => {
        const item = entry.item;
        const stats = item.stats || {};
        const wrapper = document.createElement("div");
        wrapper.className = "layer-item";

        const top = document.createElement("label");
        top.className = "layer-top";

        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = true;
        checkbox.addEventListener("change", () => {
            entry.layer.setVisible(checkbox.checked);
        });

        const swatch = document.createElement("span");
        swatch.className = "swatch";
        swatch.style.backgroundColor = item.color;

        const label = document.createElement("span");
        label.className = "layer-label";
        label.innerHTML = `
            <span class="layer-id">${item.class_id}</span>
            ${escapeHtml(item.label)}
            ${item.unknown ? '<span class="unknown">（QML 未定义）</span>' : ""}
        `;

        top.appendChild(checkbox);
        top.appendChild(swatch);
        top.appendChild(label);

        const meta = document.createElement("div");
        meta.className = "layer-meta";
        if (stats.pixel_count !== undefined) {
            meta.textContent = `预览像元：${formatNumber(stats.pixel_count)}；占比：${stats.ratio}%`;
        } else {
            meta.textContent = "暂无预览统计。";
        }

        wrapper.appendChild(top);
        wrapper.appendChild(meta);
        layerControl.appendChild(wrapper);
    });

    showAllBtn.disabled = false;
    hideAllBtn.disabled = false;
    opacityRange.disabled = false;

    classLayers.forEach((entry) => entry.layer.setOpacity(currentOpacity));
}

function setAllLayerVisibility(visible) {
    classLayers.forEach((entry) => entry.layer.setVisible(visible));
    layerControl.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
        checkbox.checked = visible;
    });
}

function updateOpacity() {
    const opacity = Number(opacityRange.value);
    opacityValue.textContent = `${Math.round(opacity * 100)}%`;
    classLayers.forEach((entry) => entry.layer.setOpacity(opacity));
}

function formatNumber(value) {
    return Number(value || 0).toLocaleString("zh-CN");
}

function escapeHtml(value) {
    return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#39;");
}

uploadForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    resetResultLayers();

    const formData = new FormData(uploadForm);
    processBtn.disabled = true;
    setStatus("正在上传并生成边界内分类预览。TIF 较大时需要等待。", "loading");

    try {
        const response = await fetch("/api/process", {
            method: "POST",
            body: formData,
        });

        const payload = await response.json();

        if (!response.ok || !payload.ok) {
            throw new Error(payload.message || "处理失败。");
        }

        const result = payload.result;
        latestResult = result;
        const opacity = Number(opacityRange.value);

        result.layers.forEach((item) => {
            const layer = makeImageLayer(item, opacity);
            map.addLayer(layer);
            classLayers.push({ item, layer });
        });

        const alignmentKey = displayAlignmentKey();
        const boundaryUrl = result.boundary_urls?.[alignmentKey];
        if (boundaryUrl) {
            addBoundaryLayer(boundaryUrl);
        }

        renderLayerControls(classLayers);
        renderAnalysisArtifacts(result.analysis_artifacts);
        renderCandidateArtifacts(result.candidate_artifacts);
        await addCandidateLayers(result.candidate_artifacts);

        const currentMapExtent = result.map_extents?.[alignmentKey];
        if (Array.isArray(currentMapExtent) && currentMapExtent.length === 4) {
            map.getView().fit(currentMapExtent, {
                padding: [40, 40, 40, 40],
                duration: 450,
                maxZoom: 16,
            });
        }

        const preview = result.preview_size || {};
        summaryBox.innerHTML = `
            已生成 <strong>${result.class_count}</strong> 个类别图层。
            <br>
            预览数组：${formatNumber(preview.source_cols)} × ${formatNumber(preview.source_rows)}；
            Web 显示：${formatNumber(preview.web_cols)} × ${formatNumber(preview.web_rows)}。
            <br>
            ${escapeHtml(result.note || "")}
        `;

        setStatus("处理完成。可控制土地覆盖类别、底图与候选区图层显示。", "success");
    } catch (error) {
        console.error(error);
        setStatus(error.message || "处理失败。", "error");
    } finally {
        processBtn.disabled = false;
    }
});

showAllBtn.addEventListener("click", () => setAllLayerVisibility(true));
hideAllBtn.addEventListener("click", () => setAllLayerVisibility(false));
opacityRange.addEventListener("input", updateOpacity);


basemapSwitcher.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches('input[name="basemap"]')) {
        setBasemap(target.value);
    }
});


candidateRegionsToggleBtn.addEventListener("click", () => {
    candidateRegionsVisible = !candidateRegionsVisible;
    candidateRegionLayers.forEach((layer) => layer.setVisible(candidateRegionsVisible));
    candidateRegionsToggleBtn.textContent = candidateRegionsVisible ? "隐藏候选区" : "显示候选区";
});

candidatePointsToggleBtn.addEventListener("click", () => {
    candidatePointsVisible = !candidatePointsVisible;
    if (candidatePointLayer) {
        candidatePointLayer.setVisible(candidatePointsVisible);
    }
    candidatePointsToggleBtn.textContent = candidatePointsVisible ? "隐藏候选点" : "显示候选点";
});
