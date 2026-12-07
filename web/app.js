(function () {
  "use strict";

  const DATA = window.BIKECAST_DATA || { dataset_version: "v1", thresholds: { low_lt: 4.0, high_gte: 15.0 }, stations: [] };
  const STATIONS_MAP = new Map(DATA.stations.map((s) => [s.id, s]));
  const STORAGE_URL_KEY = "bikecast_api_base_url";

  const el = {
    apiMode: document.getElementById("apiMode"),
    apiUrlGroup: document.getElementById("apiUrlGroup"),
    apiBaseUrl: document.getElementById("apiBaseUrl"),
    saveUrlBtn: document.getElementById("saveUrlBtn"),
    stationCountPill: document.getElementById("stationCountPill"),
    toggleModeList: document.getElementById("toggleModeList"),
    toggleModeManual: document.getElementById("toggleModeManual"),
    stationListPane: document.getElementById("stationListPane"),
    stationManualPane: document.getElementById("stationManualPane"),
    stationSearch: document.getElementById("stationSearch"),
    stationSelect: document.getElementById("stationSelect"),
    selectedStationInfo: document.getElementById("selectedStationInfo"),
    stInfoTitle: document.getElementById("stInfoTitle"),
    stInfoMeta: document.getElementById("stInfoMeta"),
    stationIdInput: document.getElementById("stationIdInput"),
    demo404Btn: document.getElementById("demo404Btn"),
    predictDatetime: document.getElementById("predictDatetime"),
    optTemp: document.getElementById("optTemp"),
    optRain: document.getElementById("optRain"),
    optWind: document.getElementById("optWind"),
    optHumidity: document.getElementById("optHumidity"),
    optParkedNow: document.getElementById("optParkedNow"),
    runPredictBtn: document.getElementById("runPredictBtn"),
    forecastDate: document.getElementById("forecastDate"),
    runForecastBtn: document.getElementById("runForecastBtn"),
    metaStatus: document.getElementById("metaStatus"),
    metaRequestId: document.getElementById("metaRequestId"),
    copyReqIdBtn: document.getElementById("copyReqIdBtn"),
    metaModelVersion: document.getElementById("metaModelVersion"),
    metaDatasetVersion: document.getElementById("metaDatasetVersion"),
    metaLatency: document.getElementById("metaLatency"),
    errorBanner: document.getElementById("errorBanner"),
    errorTitle: document.getElementById("errorTitle"),
    errorMessage: document.getElementById("errorMessage"),
    predictSummaryText: document.getElementById("predictSummaryText"),
    currentBikeStrip: document.getElementById("currentBikeStrip"),
    curStationLabel: document.getElementById("curStationLabel"),
    curRequestTime: document.getElementById("curRequestTime"),
    curParkedNow: document.getElementById("curParkedNow"),
    curParkedSource: document.getElementById("curParkedSource"),
    curWeatherSummary: document.getElementById("curWeatherSummary"),
    curWeatherSource: document.getElementById("curWeatherSource"),
    horizonGrid: document.getElementById("horizonGrid"),
    forecastSummaryText: document.getElementById("forecastSummaryText"),
    metaBatchRunId: document.getElementById("metaBatchRunId"),
    batchContextStrip: document.getElementById("batchContextStrip"),
    batchInferenceSource: document.getElementById("batchInferenceSource"),
    batchWeatherSource: document.getElementById("batchWeatherSource"),
    batchWeatherSummary: document.getElementById("batchWeatherSummary"),
    forecastEmpty: document.getElementById("forecastEmpty"),
    forecastBarChart: document.getElementById("forecastBarChart"),
    forecastTableDetails: document.getElementById("forecastTableDetails"),
    forecastTableBody: document.getElementById("forecastTableBody"),
    rawRequestPre: document.getElementById("rawRequestPre"),
    rawResponsePre: document.getElementById("rawResponsePre"),
  };

  function kstNow() {
    const now = new Date();
    const utcMs = now.getTime() + now.getTimezoneOffset() * 60000;
    return new Date(utcMs + 9 * 3600000);
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function formatDatetimeLocal(d) {
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:00`;
  }

  function formatDateInput(d) {
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  }

  function formatShortTime(isoStr) {
    if (!isoStr) return "-";
    return isoStr.replace("T", " ").slice(0, 16);
  }

  function normalizeStationId(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (/^\d{1,5}$/.test(s)) return s.padStart(5, "0");
    return s;
  }

  function classifyLevel(bikes) {
    const lowLt = DATA.thresholds.low_lt ?? 4.0;
    const highGte = DATA.thresholds.high_gte ?? 15.0;
    if (bikes < lowLt) return "low";
    if (bikes >= highGte) return "high";
    return "normal";
  }

  function levelInfo(level) {
    if (level === "low") {
      return { label: "부족 (low)", cls: "level-low", barCls: "bar-low", guide: "재배치 보충 필요 (고갈 주의)" };
    }
    if (level === "high") {
      return { label: "여유 (high)", cls: "level-high", barCls: "bar-high", guide: "대여 가능 자전거 충분" };
    }
    return { label: "보통 (normal)", cls: "level-normal", barCls: "bar-normal", guide: "평시 적정 수준 유지" };
  }

  function sourceLabel(src) {
    const map = {
      seoul_realtime_api: "서울시 실시간 API",
      user_override: "사용자 직접 입력",
      station_profile_fallback: "대여소 시간대 기준값",
      sagemaker_endpoint: "SageMaker 엔드포인트",
      demo_simulation: "데모 시뮬레이션",
    };
    return map[src] || src || "-";
  }

  function weatherSourceLabel(src) {
    const map = {
      kma_ultra_srt_ncst: "기상청 초단기실황 API",
      kma_vilage_fcst: "기상청 단기예보 API",
      "kma_ultra_srt_ncst+user_override": "기상청 실황 + 사용자 보정",
      "kma_vilage_fcst+user_override": "기상청 예보 + 사용자 보정",
      user_override: "사용자 시나리오 입력",
      event_override: "배치 지정 기상값",
      default_fallback: "기본 기상 조건 (폴백)",
      demo_simulation: "데모 기상 시뮬레이션",
    };
    return map[src] || src || "-";
  }

  function isKmaSource(src) {
    return typeof src === "string" && src.startsWith("kma_");
  }

  function formatWeatherLine(w) {
    if (!w || typeof w !== "object") return "-";
    const t = w.temp !== undefined ? `${Number(w.temp).toFixed(1)}°C` : "-";
    const r = w.rain !== undefined ? `강수 ${Number(w.rain).toFixed(1)}mm` : "-";
    const wd = w.wind !== undefined ? `풍속 ${Number(w.wind).toFixed(1)}m/s` : "-";
    const h = w.humidity !== undefined ? `습도 ${Number(w.humidity).toFixed(0)}%` : "-";
    return `${t} · ${r} · ${wd} · ${h}`;
  }

  function formatBatchWeatherSummary(ws) {
    if (!ws || typeof ws !== "object" || ws.temp_min === undefined) {
      return "사전 배치 기본 기상 조건 적용 (기온 8.0°C · 강수 0.0mm 기준)";
    }
    const tRange =
      ws.temp_min === ws.temp_max
        ? `${Number(ws.temp_min).toFixed(1)}°C`
        : `${Number(ws.temp_min).toFixed(1)}~${Number(ws.temp_max).toFixed(1)}°C`;
    return `기온 ${tRange} · 최대 강수 ${Number(ws.rain_max ?? 0).toFixed(1)}mm · 평균 풍속 ${Number(ws.wind_avg ?? 0).toFixed(1)}m/s · 습도 ${Number(ws.humidity_avg ?? 0).toFixed(0)}%`;
  }

  let stationMode = "list"; // "list" | "manual"

  function updateSelectedStationCard(sid) {
    const st = STATIONS_MAP.get(sid);
    if (!st) {
      el.stInfoTitle.textContent = "선택된 성북구 대여소 없음";
      el.stInfoMeta.textContent = "검색어를 지우거나 다른 이름·번호를 입력해 주세요.";
      return;
    }
    el.stInfoTitle.textContent = `[${st.id}] ${st.name}`;
    const rackTxt = st.rack_count ? `설치 거치대 ${st.rack_count}대 · ` : "";
    const addrTxt = st.address ? ` | ${st.address}` : "";
    el.stInfoMeta.textContent = `${rackTxt}평시 평균 ${st.mean}대${addrTxt}`;
  }

  function setStationSelectMode(mode) {
    stationMode = mode;
    const isList = mode === "list";
    el.toggleModeList.classList.toggle("active", isList);
    el.toggleModeList.setAttribute("aria-selected", String(isList));
    el.toggleModeManual.classList.toggle("active", !isList);
    el.toggleModeManual.setAttribute("aria-selected", String(!isList));
    el.stationListPane.classList.toggle("hidden", !isList);
    el.stationManualPane.classList.toggle("hidden", isList);

    if (isList && el.stationSelect.value) {
      el.stationIdInput.value = el.stationSelect.value;
      updateSelectedStationCard(el.stationSelect.value);
    }
  }

  function renderStationOptions(filterText) {
    const q = String(filterText || "").trim().toLowerCase();
    const currentId = normalizeStationId(el.stationIdInput.value);
    el.stationSelect.innerHTML = "";

    const list = DATA.stations.filter(
      (s) =>
        !q ||
        s.id.includes(q) ||
        String(s.code).includes(q) ||
        (s.name && s.name.toLowerCase().includes(q)) ||
        (s.address && s.address.toLowerCase().includes(q))
    );

    el.stationCountPill.textContent = q ? `검색 ${list.length}개소` : `성북구 ${DATA.stations.length}개소`;

    if (list.length === 0) {
      const emptyOpt = document.createElement("option");
      emptyOpt.value = "";
      emptyOpt.textContent = "일치하는 대여소가 없습니다";
      el.stationSelect.appendChild(emptyOpt);
      updateSelectedStationCard("");
      return;
    }

    let matchedCurrent = false;
    for (const st of list) {
      const opt = document.createElement("option");
      opt.value = st.id;
      opt.textContent = `[${st.id}] ${st.name} (평균 ${st.mean}대)`;
      if (st.id === currentId) {
        opt.selected = true;
        matchedCurrent = true;
      }
      el.stationSelect.appendChild(opt);
    }

    const chosenId = matchedCurrent ? currentId : list[0].id;
    el.stationSelect.value = chosenId;
    if (stationMode === "list") {
      el.stationIdInput.value = chosenId;
    }
    updateSelectedStationCard(chosenId);
  }

  function updateTraceBar(httpStatus, body) {
    const ok = httpStatus >= 200 && httpStatus < 300;
    el.metaStatus.textContent = `${httpStatus} ${ok ? "OK" : "ERROR"}`;
    el.metaStatus.className = `trace-val status-badge ${ok ? "status-ok" : "status-err"}`;

    const reqId = (body && body.request_id) || "-";
    el.metaRequestId.textContent = reqId;
    el.copyReqIdBtn.disabled = reqId === "-";

    el.metaModelVersion.textContent = (body && body.model_version) || "-";
    el.metaDatasetVersion.textContent = (body && body.dataset_version) || "-";
    el.metaLatency.textContent =
      body && typeof body.latency_ms === "number" ? `${body.latency_ms} ms` : "-";
  }

  function showError(httpStatus, errObj) {
    const code = (errObj && errObj.code) || "REQUEST_FAILED";
    const msg = (errObj && errObj.message) || "요청 처리 중 오류가 발생했습니다.";
    el.errorTitle.textContent = `[HTTP ${httpStatus}] ${code}`;
    el.errorMessage.textContent = msg;
    el.errorBanner.classList.remove("hidden");
  }

  function clearError() {
    el.errorBanner.classList.add("hidden");
  }

  function setRawJson(reqInfo, respBody) {
    el.rawRequestPre.textContent = JSON.stringify(reqInfo, null, 2);
    el.rawResponsePre.textContent = JSON.stringify(respBody, null, 2);
  }

  function resolveStationName(sid, apiName) {
    if (apiName) return apiName;
    const st = STATIONS_MAP.get(sid);
    return st && st.name ? st.name : "";
  }

  function renderPredictResult(data) {
    el.currentBikeStrip.classList.remove("hidden");
    const stName = resolveStationName(data.station_id, data.station_name);
    const nameSuffix = stName ? ` · ${stName}` : "";
    el.curStationLabel.textContent = `${data.station_id}${nameSuffix}`;
    el.curRequestTime.textContent = formatShortTime(data.request_datetime);
    el.curParkedNow.textContent = `${Number(data.parked_now).toFixed(1)} 대`;
    el.curParkedSource.textContent = sourceLabel(data.parked_source);
    el.curWeatherSummary.textContent = formatWeatherLine(data.weather);
    el.curWeatherSource.textContent = weatherSourceLabel(data.weather_source);
    el.curWeatherSource.classList.toggle("source-kma", isKmaSource(data.weather_source));
    el.predictSummaryText.textContent = `[${data.station_id}] ${stName || "대여소"} 기준 1~3시간 뒤 예상 잔여 주차 대수입니다.`;

    el.horizonGrid.innerHTML = "";
    for (const k of [1, 2, 3]) {
      const hData = data.predictions[`h${k}`];
      if (!hData) continue;
      const lv = levelInfo(hData.level);
      const deltaNum = Number(hData.pred_delta || 0);
      const deltaStr = deltaNum >= 0 ? `+${deltaNum.toFixed(2)}` : deltaNum.toFixed(2);

      const card = document.createElement("div");
      card.className = "horizon-box";
      card.innerHTML = `
        <div class="h-top">
          <span class="h-badge">+${k}시간 (h${k})</span>
          <span class="level-tag ${lv.cls}">${lv.label}</span>
        </div>
        <div class="h-time">목표: ${formatShortTime(hData.target_datetime)}</div>
        <div class="h-value">${Number(hData.predicted_bikes).toFixed(1)}<span class="h-unit">대</span></div>
        <div class="h-delta">현재 대비 변화량(delta): <strong>${deltaStr}대</strong></div>
        <div class="h-guide">${lv.guide}</div>
      `;
      el.horizonGrid.appendChild(card);
    }
  }

  function renderForecastResult(data) {
    const items = Array.isArray(data.items) ? data.items : [];
    const stName = resolveStationName(data.station_id, data.station_name);
    const titleLabel = stName ? `[${data.station_id}] ${stName}` : `대여소 ${data.station_id}`;
    el.metaBatchRunId.textContent = data.batch_run_id || "(적재 이력 없음)";
    el.forecastSummaryText.textContent = `${titleLabel} | 조회일 ${data.date} | 사전 배치 참고 예측 ${items.length}건 (실시간 재고 미반영 · 추이 참고용)`;

    if (items.length === 0) {
      el.batchContextStrip.classList.add("hidden");
      el.forecastEmpty.textContent = `${data.date} 날짜에 적재된 배치 예측 데이터가 없습니다. bikecast-batch-forecast 실행 후 다시 조회해 주세요.`;
      el.forecastEmpty.classList.remove("hidden");
      el.forecastBarChart.classList.add("hidden");
      el.forecastTableDetails.classList.add("hidden");
      return;
    }

    el.batchContextStrip.classList.remove("hidden");
    el.batchInferenceSource.textContent = sourceLabel(data.inference_source);
    el.batchWeatherSource.textContent = weatherSourceLabel(data.weather_source);
    el.batchWeatherSource.classList.toggle("source-kma", isKmaSource(data.weather_source));
    el.batchWeatherSummary.textContent = formatBatchWeatherSummary(data.weather_summary);

    el.forecastEmpty.classList.add("hidden");
    el.forecastBarChart.classList.remove("hidden");
    el.forecastTableDetails.classList.remove("hidden");

    const maxBikes = Math.max(18, ...items.map((it) => Number(it.predicted_bikes) || 0));
    el.forecastBarChart.innerHTML = "";
    el.forecastTableBody.innerHTML = "";

    for (const it of items) {
      const val = Number(it.predicted_bikes) || 0;
      const lv = levelInfo(it.level || classifyLevel(val));
      const pct = Math.max(4, Math.round((val / maxBikes) * 125));
      const hourStr = (it.forecast_datetime || "").slice(11, 13) || "--";

      const hrWeatherTxt =
        it.weather && it.weather.temp !== undefined
          ? `${Number(it.weather.temp).toFixed(1)}°C / ${Number(it.weather.rain || 0).toFixed(1)}mm`
          : "기본 기상값";

      const col = document.createElement("div");
      col.className = "bar-col";
      col.title = `${formatShortTime(it.forecast_datetime)}: ${val.toFixed(1)}대 (${lv.label}) | 기상: ${hrWeatherTxt}`;
      col.innerHTML = `
        <span class="bar-val">${val.toFixed(0)}</span>
        <div class="bar-fill ${lv.barCls}" style="height: ${pct}px;"></div>
        <span class="bar-hr">${hourStr}시</span>
      `;
      el.forecastBarChart.appendChild(col);

      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><code>${formatShortTime(it.forecast_datetime)}</code></td>
        <td><strong>${val.toFixed(1)} 대</strong></td>
        <td><span class="level-tag ${lv.cls}">${lv.label}</span></td>
        <td>${hrWeatherTxt}</td>
        <td>${lv.guide}</td>
      `;
      el.forecastTableBody.appendChild(tr);
    }
  }

  /* 로컬 데모 시뮬레이션 응답 생성 (API Gateway 미연결 시에도 동일 계약 재현) */
  function mockPredict(payload) {
    const t0 = performance.now();
    const rawSid = payload.station_id;
    const reqId = `req-demo-${Date.now().toString().slice(-8)}`;
    const modelVer = "bikecast-h{1,2,3}-v1-20261128-1455";

    if (!rawSid || !String(rawSid).trim()) {
      return {
        status: 400,
        body: {
          request_id: reqId,
          station_id: "UNKNOWN",
          dataset_version: DATA.dataset_version,
          model_version: modelVer,
          latency_ms: 1,
          error: { code: "INVALID_REQUEST", message: "station_id는 필수 입력 항목입니다." },
        },
      };
    }

    const sid = normalizeStationId(rawSid);
    const st = STATIONS_MAP.get(sid);
    if (!st) {
      return {
        status: 404,
        body: {
          request_id: reqId,
          station_id: sid,
          dataset_version: DATA.dataset_version,
          model_version: modelVer,
          latency_ms: 2,
          error: { code: "STATION_NOT_FOUND", message: `성북구 대상 대여소가 아닙니다: ${sid}` },
        },
      };
    }

    const baseIso = payload.datetime || `${formatDatetimeLocal(kstNow())}:00+09:00`;
    const baseDate = new Date(baseIso);
    const baseHour = Number.isNaN(baseDate.getHours()) ? 18 : baseDate.getHours();

    const opts = payload.options || {};
    const hasOverride = opts.parked_now !== null && opts.parked_now !== undefined && opts.parked_now !== "";
    const parkedNow = hasOverride ? Number(opts.parked_now) : st.hourly[baseHour];
    const parkedSource = hasOverride ? "user_override" : "demo_simulation";

    const hasUserWeather = [opts.temp, opts.rain, opts.wind, opts.humidity].every(
      (v) => v !== null && v !== undefined && v !== ""
    );
    const resolvedWeather = {
      temp: opts.temp !== null && opts.temp !== undefined && opts.temp !== "" ? Number(opts.temp) : 5.2,
      rain: opts.rain !== null && opts.rain !== undefined && opts.rain !== "" ? Number(opts.rain) : 0.0,
      wind: opts.wind !== null && opts.wind !== undefined && opts.wind !== "" ? Number(opts.wind) : 1.9,
      humidity: opts.humidity !== null && opts.humidity !== undefined && opts.humidity !== "" ? Number(opts.humidity) : 48,
    };
    const weatherSource = hasUserWeather ? "user_override" : "demo_simulation";

    const rainPenalty = Number(resolvedWeather.rain || 0) > 0 ? 0.35 : 1.0;
    const tempAdj = Number(resolvedWeather.temp ?? 10) < 0 ? 0.6 : 1.0;

    const predictions = {};
    for (const k of [1, 2, 3]) {
      const tgt = new Date(baseDate.getTime() + k * 3600000);
      const tgtHour = (baseHour + k) % 24;
      const typicalNext = st.hourly[tgtHour];
      const rawDelta = (typicalNext - parkedNow) * 0.65 * rainPenalty * tempAdj;
      const predDelta = Math.round(rawDelta * 100) / 100;
      const predBikes = Math.round(Math.max(0, parkedNow + predDelta) * 10) / 10;
      const tgtIso = `${tgt.getFullYear()}-${pad2(tgt.getMonth() + 1)}-${pad2(tgt.getDate())}T${pad2(tgt.getHours())}:${pad2(tgt.getMinutes())}:00+09:00`;

      predictions[`h${k}`] = {
        horizon_h: k,
        target_datetime: tgtIso,
        pred_delta: predDelta,
        predicted_bikes: predBikes,
        level: classifyLevel(predBikes),
      };
    }

    return {
      status: 200,
      body: {
        request_id: reqId,
        station_id: sid,
        station_name: st.name || "",
        request_datetime: baseIso,
        parked_now: Math.round(parkedNow * 10) / 10,
        parked_source: parkedSource,
        weather: resolvedWeather,
        weather_source: weatherSource,
        predictions,
        dataset_version: DATA.dataset_version,
        model_version: modelVer,
        latency_ms: Math.max(4, Math.round(performance.now() - t0)),
        error: null,
      },
    };
  }

  function mockForecasts(rawSid, dateStr) {
    const reqId = `req-demo-${Date.now().toString().slice(-8)}`;
    const modelVer = "bikecast-h1-v1-20261128-1455";
    const sid = normalizeStationId(rawSid);
    const st = STATIONS_MAP.get(sid);

    if (!st) {
      return {
        status: 404,
        body: {
          request_id: reqId,
          station_id: sid || "UNKNOWN",
          dataset_version: DATA.dataset_version,
          model_version: modelVer,
          latency_ms: 2,
          error: { code: "STATION_NOT_FOUND", message: `성북구 대상 대여소가 아닙니다: ${sid}` },
        },
      };
    }

    const items = st.hourly.map((val, hr) => {
      const hrTemp = Math.round((1.5 + Math.sin(((hr - 5) / 24) * Math.PI * 2) * 4.0) * 10) / 10;
      return {
        forecast_datetime: `${dateStr}T${pad2(hr)}:00:00+09:00`,
        predicted_bikes: val,
        level: classifyLevel(val),
        weather: { temp: hrTemp, rain: 0.0, wind: 2.0, humidity: 52 },
      };
    });

    return {
      status: 200,
      body: {
        request_id: reqId,
        station_id: sid,
        station_name: st.name || "",
        date: dateStr,
        count: 24,
        forecast_type: "reference_batch",
        batch_run_id: `batch-demo-${dateStr.replace(/-/g, "")}`,
        inference_source: "demo_simulation",
        weather_source: "demo_simulation",
        weather_summary: { temp_min: -2.5, temp_max: 5.5, rain_max: 0.0, wind_avg: 2.0, humidity_avg: 52.0 },
        dataset_version: DATA.dataset_version,
        model_version: modelVer,
        items,
        latency_ms: 3,
        error: null,
      },
    };
  }

  function getCleanBaseUrl() {
    return String(el.apiBaseUrl.value || "").trim().replace(/\/+$/, "");
  }

  function parseOptionalInput(inputEl) {
    const raw = String(inputEl.value || "").trim();
    return raw === "" ? null : Number(raw);
  }

  async function runPredict() {
    clearError();
    const dtVal = el.predictDatetime.value;
    const isoDt = dtVal ? `${dtVal}:00+09:00` : undefined;

    const payload = {
      station_id: el.stationIdInput.value.trim(),
      datetime: isoDt,
      options: {
        temp: parseOptionalInput(el.optTemp),
        rain: parseOptionalInput(el.optRain),
        wind: parseOptionalInput(el.optWind),
        humidity: parseOptionalInput(el.optHumidity),
        parked_now: parseOptionalInput(el.optParkedNow),
      },
    };

    const mode = el.apiMode.value;
    if (mode === "mock") {
      const res = mockPredict(payload);
      setRawJson({ mode: "mock", method: "POST", path: "/predict", body: payload }, res.body);
      updateTraceBar(res.status, res.body);
      if (res.status === 200) {
        renderPredictResult(res.body);
      } else {
        showError(res.status, res.body.error);
      }
      return;
    }

    const baseUrl = getCleanBaseUrl();
    if (!baseUrl) {
      showError(400, {
        code: "MISSING_API_URL",
        message: "상단에 API Gateway 기본 URL을 입력하거나 '로컬 데모 시뮬레이션' 모드로 전환해 주세요.",
      });
      return;
    }

    const url = `${baseUrl}/predict`;
    el.runPredictBtn.disabled = true;
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      setRawJson({ mode: "live", method: "POST", url, body: payload }, data);
      updateTraceBar(resp.status, data);
      if (resp.ok) {
        renderPredictResult(data);
      } else {
        showError(resp.status, data.error);
      }
    } catch (err) {
      setRawJson({ mode: "live", method: "POST", url, body: payload }, { network_error: String(err) });
      showError(0, {
        code: "NETWORK_OR_CORS_ERROR",
        message: `API 호출에 실패했습니다(${err.message}). API Gateway URL과 CORS 설정을 확인해 주세요.`,
      });
    } finally {
      el.runPredictBtn.disabled = false;
    }
  }

  async function runForecasts() {
    clearError();
    const rawSid = el.stationIdInput.value.trim();
    const dateStr = el.forecastDate.value || formatDateInput(kstNow());
    const mode = el.apiMode.value;

    if (mode === "mock") {
      const res = mockForecasts(rawSid, dateStr);
      setRawJson({ mode: "mock", method: "GET", path: `/forecasts/${rawSid}?date=${dateStr}` }, res.body);
      updateTraceBar(res.status, res.body);
      if (res.status === 200) {
        renderForecastResult(res.body);
      } else {
        showError(res.status, res.body.error);
      }
      return;
    }

    const baseUrl = getCleanBaseUrl();
    if (!baseUrl) {
      showError(400, {
        code: "MISSING_API_URL",
        message: "상단에 API Gateway 기본 URL을 입력하거나 '로컬 데모 시뮬레이션' 모드로 전환해 주세요.",
      });
      return;
    }

    const url = `${baseUrl}/forecasts/${encodeURIComponent(rawSid)}?date=${encodeURIComponent(dateStr)}`;
    el.runForecastBtn.disabled = true;
    try {
      const resp = await fetch(url, { method: "GET" });
      const data = await resp.json();
      setRawJson({ mode: "live", method: "GET", url }, data);
      updateTraceBar(resp.status, data);
      if (resp.ok) {
        renderForecastResult(data);
      } else {
        showError(resp.status, data.error);
      }
    } catch (err) {
      setRawJson({ mode: "live", method: "GET", url }, { network_error: String(err) });
      showError(0, {
        code: "NETWORK_OR_CORS_ERROR",
        message: `배치 조회 호출에 실패했습니다(${err.message}). API Gateway URL과 CORS 설정을 확인해 주세요.`,
      });
    } finally {
      el.runForecastBtn.disabled = false;
    }
  }

  function syncModeUi() {
    const isMock = el.apiMode.value === "mock";
    el.apiUrlGroup.style.opacity = isMock ? "0.55" : "1";
  }

  function init() {
    const now = kstNow();
    const tomorrow = new Date(now.getTime() + 24 * 3600000);
    el.predictDatetime.value = formatDatetimeLocal(now);
    el.forecastDate.value = formatDateInput(tomorrow);

    const params = new URLSearchParams(window.location.search);
    const savedUrl = params.get("api") || localStorage.getItem(STORAGE_URL_KEY) || "";
    el.apiBaseUrl.value = savedUrl;
    el.apiMode.value = savedUrl ? "live" : "mock";
    syncModeUi();

    renderStationOptions("");

    el.apiMode.addEventListener("change", syncModeUi);

    el.saveUrlBtn.addEventListener("click", () => {
      const clean = getCleanBaseUrl();
      el.apiBaseUrl.value = clean;
      localStorage.setItem(STORAGE_URL_KEY, clean);
      if (clean) {
        el.apiMode.value = "live";
        syncModeUi();
      }
      el.saveUrlBtn.textContent = "저장됨";
      setTimeout(() => {
        el.saveUrlBtn.textContent = "저장";
      }, 1200);
    });

    el.toggleModeList.addEventListener("click", () => {
      setStationSelectMode("list");
    });

    el.toggleModeManual.addEventListener("click", () => {
      setStationSelectMode("manual");
      el.stationIdInput.focus();
    });

    el.stationSearch.addEventListener("input", (e) => {
      renderStationOptions(e.target.value);
    });

    el.stationSelect.addEventListener("change", () => {
      if (el.stationSelect.value) {
        el.stationIdInput.value = el.stationSelect.value;
        updateSelectedStationCard(el.stationSelect.value);
      }
    });

    const presetBtns = Array.from(document.querySelectorAll(".chip-btn"));
    function setActivePreset(presetName) {
      presetBtns.forEach((b) => b.classList.toggle("active", b.dataset.preset === presetName));
    }

    presetBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.dataset.preset;
        setActivePreset(p);
        if (p === "kma") {
          el.optTemp.value = "";
          el.optRain.value = "";
          el.optWind.value = "";
          el.optHumidity.value = "";
        } else if (p === "mild") {
          el.optTemp.value = "14.0";
          el.optRain.value = "0.0";
          el.optWind.value = "1.8";
          el.optHumidity.value = "50";
        } else if (p === "cold") {
          el.optTemp.value = "-4.5";
          el.optRain.value = "0.0";
          el.optWind.value = "4.2";
          el.optHumidity.value = "40";
        } else if (p === "rain") {
          el.optTemp.value = "9.0";
          el.optRain.value = "8.5";
          el.optWind.value = "3.5";
          el.optHumidity.value = "88";
        }
      });
    });

    [el.optTemp, el.optRain, el.optWind, el.optHumidity].forEach((inp) => {
      inp.addEventListener("input", () => {
        const allEmpty = [el.optTemp, el.optRain, el.optWind, el.optHumidity].every(
          (elItem) => String(elItem.value || "").trim() === ""
        );
        setActivePreset(allEmpty ? "kma" : "");
      });
    });

    el.demo404Btn.addEventListener("click", () => {
      setStationSelectMode("manual");
      el.stationIdInput.value = "99999";
      runPredict();
    });

    el.runPredictBtn.addEventListener("click", runPredict);
    el.runForecastBtn.addEventListener("click", runForecasts);

    el.copyReqIdBtn.addEventListener("click", () => {
      const txt = el.metaRequestId.textContent;
      if (!txt || txt === "-") return;
      navigator.clipboard.writeText(txt).then(() => {
        el.copyReqIdBtn.textContent = "복사됨";
        setTimeout(() => {
          el.copyReqIdBtn.textContent = "복사";
        }, 1200);
      });
    });
  }

  init();
})();
