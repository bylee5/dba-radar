// 시계열 라인 차트 (의존성 없는 SVG). 차트 하나 = 단위 하나.
// 사용: DBCharts.render(el, chart, {start, end, period, tzOffsetMin})
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const SLOTS = 8;

  // ---------- 숫자 / 시간 포맷
  function human(v, base, units) {
    let i = 0;
    while (Math.abs(v) >= base && i < units.length - 1) { v /= base; i++; }
    return (Math.abs(v) >= 100 ? v.toFixed(0) : Math.abs(v) >= 10 ? v.toFixed(1) : v.toFixed(2)).replace(/\.0+$/, "") + " " + units[i];
  }
  function fmt(v, unit) {
    if (v == null || isNaN(v)) return "-";
    switch (unit) {
      case "%": return v.toFixed(1) + "%";
      case "bytes": return human(v, 1024, ["B", "KiB", "MiB", "GiB", "TiB"]);
      case "bytes/s": return human(v, 1024, ["B/s", "KiB/s", "MiB/s", "GiB/s"]);
      case "count/s": return human(v, 1000, ["/s", "K/s", "M/s"]).replace(" /s", "/s");
      case "ms": return v.toFixed(v < 10 ? 2 : 1) + " ms";
      case "s":
        if (Math.abs(v) < 60) return v.toFixed(Math.abs(v) < 10 ? 1 : 0) + "초";
        if (Math.abs(v) < 3600) return (v / 60).toFixed(1).replace(/\.0$/, "") + "분";
        return (v / 3600).toFixed(1).replace(/\.0$/, "") + "시간";
      default: return human(v, 1000, ["", "K", "M", "B"]).trim();
    }
  }
  function tfmt(ts, off, long) {
    const d = new Date(ts + off * 60000).toISOString(); // YYYY-MM-DDTHH:MM
    return long ? `${d.slice(5, 7)}/${d.slice(8, 10)} ${d.slice(11, 16)}` : d.slice(11, 16);
  }
  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
    return 10 * p;
  }
  // y 축 최대값: 눈금 4칸이 각각 깔끔한 값(1·2·2.5·5 × 10^n)이 되도록. 바이트는 KiB/MiB/GiB 단위 안에서 계산
  function niceTop(v, unit) {
    if (!(v > 0)) return 1;
    if (unit === "%" && v > 80) return 100;
    let scale = 1;
    if (unit === "bytes" || unit === "bytes/s") while (v / scale >= 1024) scale *= 1024;
    if (unit === "s") scale = v >= 3600 ? 3600 : v >= 60 ? 60 : 1;  // 초 → 분/시간 단위로 깔끔한 눈금
    const raw = Math.max(v / scale, 1e-9) / 4;
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map(m => m * p).find(s => s >= raw);
    return step * 4 * scale;
  }
  function el(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  const color = i => `var(--series-${(i % SLOTS) + 1})`;

  function stats(points) {
    if (!points.length) return { avg: null, max: null, last: null };
    let s = 0, mx = -Infinity;
    for (const [, v] of points) { s += v; if (v > mx) mx = v; }
    return { avg: s / points.length, max: mx, last: points[points.length - 1][1] };
  }

  // ---------- 렌더
  function render(root, c, o) {
    root.innerHTML = "";
    root.classList.add("chart");
    const head = document.createElement("div");
    head.className = "chart-head";
    head.innerHTML = `<span class="chart-title">${c.title}</span><span class="chart-unit">${c.unit === "count" ? "" : c.unit}</span>`;
    const csv = document.createElement("button");
    csv.className = "btn ghost small"; csv.textContent = "CSV"; csv.type = "button";
    csv.onclick = () => downloadCsv(c, o);
    head.appendChild(csv);
    root.appendChild(head);

    const series = c.series.map((s, i) => ({ ...s, idx: i, st: stats(s.points) }));
    const live = series.filter(s => s.points.length);
    if (!live.length) {
      const p = document.createElement("div");
      p.className = "chart-empty"; p.textContent = "데이터 없음";
      root.appendChild(p);
      return;
    }

    // 범례 (계열 2개 이상일 때) — 이름 + 평균/최대/최근값
    if (series.length > 1) {
      const lg = document.createElement("div");
      lg.className = "legend";
      for (const s of series) {
        const it = document.createElement("span");
        it.className = "lg-item" + (s.points.length ? "" : " lg-off");
        it.innerHTML = `<i style="background:${color(s.idx)}"></i>${s.name}` +
          (s.points.length ? ` <span class="lg-val">최대 ${fmt(s.st.max, c.unit)}</span>` : " <span class=\"lg-val\">없음</span>");
        lg.appendChild(it);
      }
      root.appendChild(lg);
    } else {
      const s = series[0];
      const lg = document.createElement("div");
      lg.className = "legend";
      lg.innerHTML = `<span class="lg-val">평균 ${fmt(s.st.avg, c.unit)} · 최대 ${fmt(s.st.max, c.unit)} · 최근 ${fmt(s.st.last, c.unit)}</span>`;
      root.appendChild(lg);
    }

    const W = Math.max(root.clientWidth - 2, 280), H = 170, m = { l: 62, r: 10, t: 8, b: 22 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const svg = el("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": c.title });
    root.appendChild(svg);

    let ymax = 0;
    for (const s of live) for (const [, v] of s.points) if (v > ymax) ymax = v;
    ymax = niceTop(ymax, c.unit);
    const x = t => m.l + (t - o.start) / (o.end - o.start) * iw;
    const y = v => m.t + ih - (v / ymax) * ih;

    // 격자 + y 축
    for (let i = 0; i <= 4; i++) {
      const v = ymax * i / 4, yy = y(v);
      el("line", { x1: m.l, x2: W - m.r, y1: yy, y2: yy, class: i ? "grid" : "axis" }, svg);
      el("text", { x: m.l - 6, y: yy + 3.5, class: "tick", "text-anchor": "end" }, svg).textContent = fmt(v, c.unit);
    }
    // x 축
    const span = o.end - o.start, long = span > 36 * 3600e3;
    for (let i = 0; i <= 4; i++) {
      const t = o.start + span * i / 4;
      el("text", { x: x(t), y: H - 6, class: "tick", "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle" }, svg)
        .textContent = tfmt(t, o.tzOffsetMin, long);
    }
    // 선 (수집 공백은 끊어서 표시)
    const gap = o.period * 1000 * 2.5;
    for (const s of live) {
      let d = "", prev = null;
      for (const [t, v] of s.points) {
        d += (prev === null || t - prev > gap ? "M" : "L") + x(t).toFixed(1) + " " + y(v).toFixed(1);
        prev = t;
      }
      el("path", { d, class: "line", stroke: color(s.idx) }, svg);
    }

    // ---------- 호버: 세로선 + 툴팁 + 마커
    const cross = el("line", { y1: m.t, y2: m.t + ih, class: "cross", visibility: "hidden" }, svg);
    const dots = live.map(s => el("circle", { r: 4, class: "dot", fill: color(s.idx), visibility: "hidden" }, svg));
    const tip = document.createElement("div");
    tip.className = "chart-tip"; tip.hidden = true;
    root.appendChild(tip);
    const hit = el("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" }, svg);

    function nearest(points, t) {
      let lo = 0, hi = points.length - 1;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (points[mid][0] < t) lo = mid + 1; else hi = mid; }
      const a = points[Math.max(lo - 1, 0)], b = points[lo];
      return Math.abs(a[0] - t) < Math.abs(b[0] - t) ? a : b;
    }
    hit.addEventListener("mousemove", ev => {
      const r = svg.getBoundingClientRect();
      const px = ev.clientX - r.left;
      const t = o.start + (px - m.l) / iw * span;
      let rows = [], ref = null;
      live.forEach((s, i) => {
        const p = nearest(s.points, t);
        if (Math.abs(p[0] - t) > gap) { dots[i].setAttribute("visibility", "hidden"); return; }
        ref = ref ?? p[0];
        dots[i].setAttribute("cx", x(p[0])); dots[i].setAttribute("cy", y(p[1]));
        dots[i].setAttribute("visibility", "visible");
        rows.push([s, p[1]]);
      });
      if (ref === null) { leave(); return; }
      cross.setAttribute("x1", x(ref)); cross.setAttribute("x2", x(ref));
      cross.setAttribute("visibility", "visible");
      rows.sort((a, b) => b[1] - a[1]);
      tip.innerHTML = `<div class="tip-time">${tfmt(ref, o.tzOffsetMin, true)}</div>` +
        rows.map(([s, v]) => `<div><i style="background:${color(s.idx)}"></i>${series.length > 1 ? s.name + " " : ""}<b>${fmt(v, c.unit)}</b></div>`).join("");
      tip.hidden = false;
      const left = x(ref) + 12, tw = tip.offsetWidth;
      tip.style.left = (left + tw > W ? x(ref) - tw - 12 : left) + "px";
      tip.style.top = (m.t + 30) + "px";
    });
    function leave() {
      cross.setAttribute("visibility", "hidden");
      dots.forEach(d => d.setAttribute("visibility", "hidden"));
      tip.hidden = true;
    }
    hit.addEventListener("mouseleave", leave);
  }

  function downloadCsv(c, o) {
    const ts = [...new Set(c.series.flatMap(s => s.points.map(p => p[0])))].sort((a, b) => a - b);
    const maps = c.series.map(s => new Map(s.points));
    const lines = [["time", ...c.series.map(s => `${s.name} (${c.unit})`)].join(",")];
    for (const t of ts) lines.push([tfmt(t, o.tzOffsetMin, true), ...maps.map(mp => mp.has(t) ? mp.get(t) : "")].join(","));
    const blob = new Blob(["﻿" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${c.id}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  // 기간 버튼 + 차트 그리드를 한 번에 연결. url(h) 는 JSON({charts, start, end, period, notes}) 주소
  function panel(o) {
    const grid = document.getElementById(o.grid), meta = document.getElementById(o.meta),
      notes = document.getElementById(o.notes), seg = document.getElementById(o.range);
    let last = null;
    function draw() {
      if (!last) return;
      grid.innerHTML = "";
      for (const c of last.charts) {
        const box = document.createElement("div");
        grid.appendChild(box);
        render(box, c, { start: last.start, end: last.end, period: last.period, tzOffsetMin: o.tz });
      }
    }
    function load(h) {
      grid.innerHTML = '<div class="loading">불러오는 중...</div>';
      fetch(o.url(h)).then(r => r.json()).then(j => {
        if (j.error) { grid.innerHTML = ""; notes.innerHTML = `<div class="alert">${j.error}</div>`; return; }
        last = j;
        meta.textContent = `집계 간격 ${j.period >= 3600 ? j.period / 3600 + "시간" : j.period / 60 + "분"} · CloudWatch`;
        notes.innerHTML = (j.notes || []).map(n => `<p class="muted small">${n}</p>`).join("");
        draw();
      }).catch(e => { grid.innerHTML = `<div class="alert">${e}</div>`; });
    }
    seg.querySelectorAll("a").forEach(a => a.addEventListener("click", e => {
      e.preventDefault();
      seg.querySelectorAll("a").forEach(x => x.classList.remove("on"));
      a.classList.add("on");
      load(a.dataset.h);
    }));
    let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(draw, 200); });
    load(o.initial || 6);
  }

  window.DBCharts = { render, fmt, panel };
})();
