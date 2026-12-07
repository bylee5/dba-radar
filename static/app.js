// 테이블 검색 / 정렬 / CSV 내보내기, 로그 화면 보조 기능
(function () {
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // ---- 테이블 검색
  function updateCount(id) {
    const t = document.getElementById(id);
    const c = document.querySelector(`.tcount[data-table="${id}"]`);
    if (!t || !c) return;
    const rows = $$("tbody tr", t).filter(r => !r.classList.contains("grp-head"));  // 부서 머리 줄은 건수에서 뺌
    const shown = rows.filter(r => !r.classList.contains("hide")).length;
    c.textContent = shown === rows.length ? `${rows.length}건` : `${shown} / ${rows.length}건`;
  }
  $$(".tsearch").forEach(inp => {
    const id = inp.dataset.table;
    updateCount(id);
    inp.addEventListener("input", () => {
      const terms = inp.value.toLowerCase().split(/\s+/).filter(Boolean);
      const rows = $$(`#${id} tbody tr`);
      const hit = tr => terms.every(t => (tr.title + " " + tr.textContent + " " +
        $$("[title]", tr).map(e => e.title).join(" ")).toLowerCase().includes(t));
      rows.forEach(tr => tr.classList.toggle("hide", !hit(tr)));
      // 클러스터 묶음(data-group): 멤버가 걸리면 클러스터 행도, 클러스터가 걸리면 멤버도 보이게
      if (terms.length && rows.some(r => r.dataset.group)) {
        const groups = {};
        rows.forEach(r => { if (r.dataset.group) (groups[r.dataset.group] = groups[r.dataset.group] || []).push(r); });
        Object.values(groups).forEach(g => {
          const lead = g.find(r => r.dataset.lead);
          if (!lead || g.length < 2) return;
          if (!lead.classList.contains("hide")) g.forEach(r => r.classList.remove("hide"));
          else if (g.some(r => !r.classList.contains("hide"))) lead.classList.remove("hide");
        });
      }
      updateCount(id);
    });
  });

  // ---- 정렬 (data-v 가 있으면 그 값을 사용)
  function cellValue(td) {
    const raw = td && td.dataset.v !== undefined ? td.dataset.v : (td ? td.textContent.trim() : "");
    const n = parseFloat(raw.replace(/,/g, ""));
    return !isNaN(n) && /^-?[\d,.]+(\s|%|$)/.test(raw) ? n : raw.toLowerCase();
  }
  $$("table.sortable").forEach(table => {
    $$("thead th", table).forEach((th, idx) => {
      th.addEventListener("click", () => {
        const asc = !th.classList.contains("asc");
        $$("thead th", table).forEach(h => h.classList.remove("asc", "desc"));
        th.classList.add(asc ? "asc" : "desc");
        const tbody = table.tBodies[0];
        const rows = Array.from(tbody.rows);
        const cmp = (a, b) => {
          const x = cellValue(a.cells[idx]), y = cellValue(b.cells[idx]);
          if (typeof x === "number" && typeof y === "number") return asc ? x - y : y - x;
          return asc ? String(x).localeCompare(String(y), "ko") : String(y).localeCompare(String(x), "ko");
        };
        const heads = rows.filter(r => r.classList.contains("grp-head"));
        if (heads.length) {
          // 부서 묶음: 묶음 순서는 그대로 두고 각 부서 안에서만 정렬
          heads.forEach(h => {
            const members = rows.filter(r => r.dataset.group === h.dataset.group && r !== h).sort(cmp);
            tbody.appendChild(h);
            members.forEach(r => tbody.appendChild(r));
          });
          return;
        }
        if (rows.some(r => r.dataset.group)) {
          // 클러스터 묶음: 묶음의 대표 행(클러스터) 기준으로 정렬하고 멤버는 그 아래 원래 순서대로
          const groups = new Map();
          rows.forEach(r => {
            const k = r.dataset.group || Math.random();
            if (!groups.has(k)) groups.set(k, []);
            groups.get(k).push(r);
          });
          const list = Array.from(groups.values()).map(g => ({ lead: g.find(r => r.dataset.lead) || g[0], rows: g }));
          list.sort((a, b) => cmp(a.lead, b.lead));
          list.forEach(g => { tbody.appendChild(g.lead); g.rows.forEach(r => r !== g.lead && tbody.appendChild(r)); });
          return;
        }
        rows.sort(cmp);
        rows.forEach(r => tbody.appendChild(r));
      });
    });
  });

  // ---- 클러스터 멤버 접기/펼치기 (전체 설정은 브라우저에 기억)
  function setFold(btn, folded) {
    const g = btn.dataset.fold;
    $$(`tr[data-group="${CSS.escape(g)}"]:not([data-lead])`).forEach(r => r.classList.toggle("fold", folded));
    btn.textContent = folded ? "▸" : "▾";
    btn.closest("tr").classList.toggle("folded", folded);
  }
  $$(".fold-btn").forEach(btn => btn.addEventListener("click", e => {
    e.preventDefault();
    setFold(btn, btn.textContent === "▾");
  }));
  $$("[data-fold-all]").forEach(a => {
    const key = "fold-" + a.dataset.foldAll;
    a.addEventListener("click", e => {
      e.preventDefault();
      const close = a.dataset.v === "close";
      $$(`#${a.dataset.foldAll} .fold-btn`).forEach(b => setFold(b, close));
      $$(`[data-fold-all="${a.dataset.foldAll}"]`).forEach(x => x.classList.toggle("on", x === a));
      try { localStorage.setItem(key, a.dataset.v); } catch (err) { /* 저장 불가 무시 */ }
    });
    let saved = null;
    try { saved = localStorage.getItem(key); } catch (err) { /* 무시 */ }
    if ((saved || "open") === a.dataset.v) {
      a.classList.add("on");
      if (saved === "close") $$(`#${a.dataset.foldAll} .fold-btn`).forEach(b => setFold(b, true));
    }
  });

  // ---- CSV
  $$("[data-csv]").forEach(btn => {
    btn.addEventListener("click", () => {
      const t = document.getElementById(btn.dataset.csv);
      const esc = s => `"${s.replace(/\s+/g, " ").trim().replace(/"/g, '""')}"`;
      const lines = [];
      $$("tr", t).forEach(tr => {
        if (tr.classList.contains("hide") || tr.classList.contains("grp-head")) return;  // 부서 머리 줄 제외
        // 한 줄로 줄인 값(.one, +N)과 〃(클러스터와 동일)은 CSV 에 전체 값으로
        const full = c => {
          const one = c.querySelector(".one[title]");
          if (one) return one.title.split("\n").join(", ");
          const ditto = c.querySelector(".ditto[title]");
          if (ditto) return ditto.title.replace(/^클러스터와 동일:\s*/, "");
          return c.innerText;
        };
        lines.push($$("th,td", tr).map(c => esc(full(c))).join(","));
      });
      const blob = new Blob(["﻿" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `${btn.dataset.csv}-${new Date().toISOString().slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(a.href);
    });
  });

  // ---- 로그 화면: 오류/경고 키워드 강조, 레벨 필터, 결과 내 검색
  const LV = window.LOG_KEYWORDS || {};
  const words = a => a.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/ /g, "\\s+")).join("|");
  // DB 로그의 레벨 표기: MySQL [ERROR]/[Warning], PostgreSQL ERROR:/FATAL:/WARNING:, DMS ]E: / ]W:
  // 파일 경로 안의 단어(예: D:\Log\ERROR, /var/log/error.log)는 제외
  const kwRe = list => new RegExp(`(?<![\\\\/.])\\b(?:${words(list)})\\b(?![\\\\/.]\\w)`, "gi");
  const ERR_RE = new RegExp(`${kwRe(LV.error || []).source}|\\][EF]:`, "gi");
  const WARN_RE = new RegExp(`${kwRe(LV.warn || []).source}|\\]W:`, "gi");
  const INFO_RE = (LV.info || []).length ? kwRe(LV.info) : null;
  const DMS = LV.profile === "dms";
  // DMS: [SOURCE_CAPTURE  ] 같은 컴포넌트 태그, 'schema'.'table' 같은 테이블 이름, 수치+단위
  const COMP_RE = DMS ? /\[[A-Z][A-Z_]{2,}\s*(?=\])/g : null;  // 닫는 ] 는 ]E: 레벨 표기와 겹치므로 제외
  const OBJ_RE = DMS ? /'[^'\s]{1,128}'\.'[^'\s]{1,128}'|"[^"\s]{1,128}"\."[^"\s]{1,128}"|(?<=\btable )'[^'\s]{1,256}'/gi : null;
  const NUM_RE = DMS ? /\b\d[\d,.]*\s?(?:seconds|secs|sec|ms|rows|records|MB|GB|KB|%)(?!\w)/gi : null;
  const RANK = { "kw-err": 0, "kw-warn": 1, "kw-info": 2, "kw-obj": 3, "kw-num": 4, "kw-comp": 5 };
  const counts = { all: 0, error: 0, warn: 0, info: 0 };
  $$(".logline").forEach(line => {
    const msg = line.querySelector(".msg");
    if (!msg) return;
    const text = msg.textContent;
    const marks = [];
    for (const [re, cls] of [[ERR_RE, "kw-err"], [WARN_RE, "kw-warn"], [INFO_RE, "kw-info"],
                             [OBJ_RE, "kw-obj"], [NUM_RE, "kw-num"], [COMP_RE, "kw-comp"]]) {
      if (!re) continue;
      re.lastIndex = 0;
      let m;
      while ((m = re.exec(text))) {
        if (!m[0]) { re.lastIndex++; continue; }
        marks.push([m.index, m.index + m[0].length, cls]);
      }
    }
    counts.all++;
    const has = c => marks.some(x => x[2] === c);
    const lv = has("kw-err") ? "error" : has("kw-warn") ? "warn" : has("kw-info") ? "info" : "";
    line.dataset.lv = lv;
    if (lv) { line.classList.add("lv-" + lv); counts[lv]++; }
    if (!marks.length) return;
    // 겹치는 구간 제거 (오류 우선) 후 DOM 으로 재구성 — innerHTML 사용 안 함
    // 겹치면 우선순위(오류 > 경고 > 주요 > 테이블 > 수치 > 컴포넌트)가 높은 것만 남김
    marks.sort((a, b) => RANK[a[2]] - RANK[b[2]] || a[0] - b[0]);
    const kept = [];
    for (const m of marks) if (!kept.some(k => m[0] < k[1] && k[0] < m[1])) kept.push(m);
    marks.length = 0;
    marks.push(...kept.sort((a, b) => a[0] - b[0]));
    const frag = document.createDocumentFragment();
    let pos = 0;
    for (const [s, e, cls] of marks) {
      if (s < pos) continue;
      if (s > pos) frag.appendChild(document.createTextNode(text.slice(pos, s)));
      const sp = document.createElement("span");
      sp.className = cls;
      sp.textContent = text.slice(s, e);
      frag.appendChild(sp);
      pos = e;
    }
    if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
    msg.textContent = "";
    msg.appendChild(frag);
  });
  // 기준 시각(오류 시각)에 가장 가까운 줄 표시 + 스크롤
  if (window.LOG_AT) {
    let best = null, gap = Infinity;
    $$(".logline[data-ts]").forEach(l => {
      const g = Math.abs(Number(l.dataset.ts) - window.LOG_AT);
      if (g < gap) { gap = g; best = l; }
    });
    if (best) {
      best.classList.add("lv-at");
      best.title = "기준 시각에 가장 가까운 줄";
      best.scrollIntoView({ block: "center" });
    }
  }
  $$(".lvf [data-lv]").forEach(b => {
    const n = b.querySelector(".n");
    if (n) n.textContent = counts[b.dataset.lv] ?? 0;
  });

  let lvSel = "all";
  const ls = document.querySelector(".lsearch");
  function applyLogFilter() {
    const q = ls ? ls.value.toLowerCase() : "";
    let shown = 0;
    $$(".logline").forEach(l => {
      const lvOk = lvSel === "all" || l.dataset.lv === lvSel || (lvSel === "warn+" && l.dataset.lv);
      const hide = !lvOk || (q && !l.textContent.toLowerCase().includes(q));
      l.classList.toggle("hide", !!hide);
      if (!hide) shown++;
      // 검색어 표시
      const msg = l.querySelector(".msg");
      if (!msg) return;
      msg.querySelectorAll("mark").forEach(mk => mk.replaceWith(document.createTextNode(mk.textContent)));
      msg.normalize();
      if (!q || hide) return;
      const walker = document.createTreeWalker(msg, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      for (const node of nodes) {
        const t = node.textContent, low = t.toLowerCase();
        let i = low.indexOf(q);
        if (i < 0) continue;
        const frag = document.createDocumentFragment();
        let p = 0;
        while (i >= 0) {
          frag.appendChild(document.createTextNode(t.slice(p, i)));
          const mk = document.createElement("mark");
          mk.textContent = t.slice(i, i + q.length);
          frag.appendChild(mk);
          p = i + q.length;
          i = low.indexOf(q, p);
        }
        frag.appendChild(document.createTextNode(t.slice(p)));
        node.replaceWith(frag);
      }
    });
    const sc = document.querySelector(".lshown");
    if (sc) sc.textContent = (lvSel !== "all" || q) ? `${shown}건 표시` : "";
  }
  if (ls) ls.addEventListener("input", applyLogFilter);
  $$(".lvf [data-lv]").forEach(b => b.addEventListener("click", e => {
    e.preventDefault();
    lvSel = b.dataset.lv;
    $$(".lvf [data-lv]").forEach(x => x.classList.toggle("on", x === b));
    applyLogFilter();
  }));
  const wt = document.querySelector(".wrap-toggle");
  if (wt) wt.addEventListener("change", () => document.querySelector(".logbox").classList.toggle("wrap", wt.checked));

  // ---- 드롭다운 바깥 클릭 시 닫기
  document.addEventListener("click", e => {
    $$("details.dd[open]").forEach(d => { if (!d.contains(e.target)) d.removeAttribute("open"); });
  });
})();

// ---- 실시간 화면 자동 갱신: 주기마다 다시 불러오고, 로그 상자 스크롤 위치를 유지
(function () {
  const box = document.querySelector("[data-autoref]");
  const logbox = document.querySelector(".logbox");
  const posKey = "arpos:" + location.pathname + location.search;
  // 다시 불러온 뒤 스크롤 복원 (로그 맨 아래를 보고 있었으면 맨 아래로)
  try {
    const saved = JSON.parse(sessionStorage.getItem(posKey) || "null");
    sessionStorage.removeItem(posKey);
    if (saved) {
      window.scrollTo(0, saved.y || 0);
      if (logbox) logbox.scrollTop = saved.bottom ? logbox.scrollHeight : (saved.lb || 0);
    }
  } catch (e) { /* 저장소 사용 불가 */ }
  if (!box) return;
  const sel = box.querySelector("select"), left = box.querySelector(".ar-left");
  const key = "autoref:" + box.dataset.autoref;
  let period = Number(box.dataset.default || 60);
  try { const v = localStorage.getItem(key); if (v !== null) period = Number(v); } catch (e) { /* 무시 */ }
  sel.value = String(period);
  if (sel.value !== String(period)) { period = Number(box.dataset.default || 60); sel.value = String(period); }
  let remain = period;
  sel.addEventListener("change", () => {
    period = Number(sel.value); remain = period;
    try { localStorage.setItem(key, String(period)); } catch (e) { /* 무시 */ }
    tick(true);
  });
  function reload() {
    try {
      sessionStorage.setItem(posKey, JSON.stringify({
        y: window.scrollY,
        lb: logbox ? logbox.scrollTop : 0,
        bottom: logbox ? logbox.scrollTop + logbox.clientHeight >= logbox.scrollHeight - 8 : false,
      }));
    } catch (e) { /* 무시 */ }
    location.reload();
  }
  function tick(show) {
    if (!period) { left.textContent = ""; box.classList.add("paused"); return; }
    box.classList.remove("paused");
    if (!show) remain -= 1;
    if (remain <= 0) {
      const selecting = String(window.getSelection ? window.getSelection() : "").length > 0;
      if (document.hidden || selecting || document.activeElement === sel) { remain = 5; left.textContent = "· 잠시 미룸"; return; }
      reload();
      return;
    }
    left.textContent = "· " + (remain >= 60 ? Math.floor(remain / 60) + "분 " + (remain % 60 ? (remain % 60) + "초" : "") : remain + "초") + " 후";
  }
  tick(true);
  setInterval(() => tick(false), 1000);
})();
