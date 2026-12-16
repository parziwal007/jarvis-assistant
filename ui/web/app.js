/* Jarvis HUD front-end.
 *
 * Python (ui/webview_ui.py) owns all the logic. This page asks it for news with api.poll() about 14 times
 * a second and gets back {events: [...], mic: 0..1}. Each event is [kind, payload]:
 *   state    {state: "idle" | "listening" | "thinking" | "speaking" | "locked" | "error", sub}
 *   user     {text, via}              a command the user typed or said
 *   thinking true / false             show or clear the "processing" line
 *   step     {label, status}          a tool step in the work log ("run" | "ok" | "fail")
 *   reply    {text, interim}          Jarvis's answer, typed out like a terminal (interim: "on it" while working)
 *   status   {online, model, locked, cpu, ram, cmds, user}
 *   tasks    [{id, title, status, seconds}]
 *   memory   [{text, added}]
 *   jobs     [{id, title, status, running, steps: [{agent, label, status, progress}]}]
 *   reviews  [{id, job, kind, title, body, to}]   items waiting for the user's approval
 *   boot     [[name, value, warn]]
 * The page calls back api.send(text), api.wake() and api.review(id, "approve" | "reject").
 * Opened in a normal browser (no pywebview), it plays a demo so the design can be checked.
 */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const feed = $("feed");

  // ------------------------------------------------------------------ states
  const STATES = {
    //          colour     dim        title          subtitle                       spin pulse size
    idle:      ["#27d8ff", "#0f5a70", "STANDING BY", "SAY “JARVIS” OR TYPE BELOW", 0.6, 0.8, 0.04],
    listening: ["#27d8ff", "#1690b0", "LISTENING",   "GO AHEAD, {name}",            1.4, 2.2, 0.10],
    thinking:  ["#ffb238", "#8a5a12", "PROCESSING",  "WORKING ON IT",               4.5, 3.0, 0.06],
    speaking:  ["#5cf2ff", "#1aa6c4", "SPEAKING",    "VOICE OUTPUT ACTIVE",         1.8, 6.0, 0.16],
    locked:    ["#ff4d5e", "#7a1e28", "LOCKED",      "AUTHORIZATION REQUIRED",      0.4, 1.0, 0.05],
    error:     ["#ff4d5e", "#7a1e28", "MIC ERROR",   "",                            0.3, 0.6, 0.03],
  };
  const BG = [2, 6, 12], EDGE = [19, 64, 92], WHITE = [255, 255, 255];
  let state = "idle", userName = "SARTHAK";

  const hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const mix = (a, b, t) => a.map((v, i) => v + (b[i] - v) * Math.max(0, Math.min(1, t)));
  const rgb = (c, a = 1) => `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${a})`;

  function setState(next, sub) {
    if (!STATES[next]) return;
    const changed = next !== state;
    state = next;
    const [, , title, defSub] = STATES[next];
    const text = (sub || defSub).replace("{name}", userName).toUpperCase();
    const t = $("state-title"), s = $("state-sub");
    t.textContent = title;
    s.textContent = text ? `// ${text}` : "";
    if (changed) [t, s].forEach((el) => { el.classList.remove("glitch"); void el.offsetWidth; el.classList.add("glitch"); });
    document.body.className = document.body.className.replace(/\bs-\w+/g, "").trim() + ` s-${next}`;
    $("mic").classList.toggle("on", next === "listening");
  }

  // ------------------------------------------------------------------ arc reactor
  const orb = $("orb"), g = orb.getContext("2d");
  const wave = $("wave"), wg = wave.getContext("2d");
  const R = { angle: 0, sweep: 0, phase: 0, colour: hex("#27d8ff"), dim: hex("#0f5a70") };
  let mic = 0, micSmooth = 0;
  const ARCS = [];
  for (const [rad, extent, width, count] of [[0.80, 70, 5, 3], [0.67, 38, 2.5, 4], [0.55, 110, 3.5, 2]])
    for (let k = 0; k < count; k++) ARCS.push({ rad, extent, width, offset: (360 / count) * k, idx: ARCS.length });
  const PARTICLES = Array.from({ length: 26 }, () => ({ a: Math.random() * 6.28, r: 0.45 + Math.random() * 0.5, s: 0.2 + Math.random() * 0.8, z: Math.random() }));
  const deg = (d) => (d * Math.PI) / 180;

  function circle(x, y, r) { g.beginPath(); g.arc(x, y, Math.max(0, r), 0, Math.PI * 2); }

  function drawReactor(dt, time) {
    const [col, dim, , , spin, pulseSpeed, pulseSize] = STATES[state];
    R.colour = mix(R.colour, hex(col), dt * 6);
    R.dim = mix(R.dim, hex(dim), dt * 6);
    R.angle = (R.angle + spin * 60 * dt) % 360;
    R.sweep = (R.sweep + (90 + spin * 40) * dt) % 360;
    R.phase += pulseSpeed * dt;
    micSmooth += (mic - micSmooth) * Math.min(1, dt * 12);
    const voice = state === "listening" ? micSmooth : state === "speaking" ? 0.25 + 0.3 * Math.abs(Math.sin(time * 9) * Math.sin(time * 3.1)) : 0;
    const pulse = (Math.sin(R.phase * Math.PI) + 1) / 2;
    const C = R.colour;
    const W = orb.width, cx = W / 2, cy = W / 2, r = W * 0.46;
    g.clearRect(0, 0, W, W);
    g.lineCap = "butt";

    // bloom behind everything
    const bloom = g.createRadialGradient(cx, cy, r * 0.1, cx, cy, r * 1.08);
    bloom.addColorStop(0, rgb(C, 0.22 + pulse * 0.08 + voice * 0.2));
    bloom.addColorStop(0.45, rgb(C, 0.07));
    bloom.addColorStop(1, rgb(C, 0));
    g.fillStyle = bloom; g.fillRect(0, 0, W, W);

    // outer tick ring
    g.save(); g.translate(cx, cy); g.rotate(deg(-R.angle * 0.08));
    for (let i = 0; i < 72; i++) {
      const major = i % 6 === 0, a = deg(i * 5);
      const inner = r - (major ? 20 : 11);
      g.strokeStyle = rgb(mix(EDGE, C, major ? 0.35 + pulse * 0.3 : 0.18), 1);
      g.lineWidth = major ? 3 : 1.3;
      g.beginPath(); g.moveTo(Math.cos(a) * inner, Math.sin(a) * inner); g.lineTo(Math.cos(a) * (r - 4), Math.sin(a) * (r - 4)); g.stroke();
    }
    g.restore();
    g.strokeStyle = rgb(mix(EDGE, C, 0.45)); g.lineWidth = 1.5; circle(cx, cy, r - 2); g.stroke();
    g.setLineDash([3, 9]); g.strokeStyle = rgb(mix(EDGE, C, 0.35)); circle(cx, cy, r * 0.9); g.stroke(); g.setLineDash([]);

    // radar sweep with a fading trail
    if (g.createConicGradient) {
      const sweep = g.createConicGradient(deg(R.sweep - 50), cx, cy);
      sweep.addColorStop(0, rgb(C, 0)); sweep.addColorStop(50 / 360, rgb(C, 0.32)); sweep.addColorStop(50.5 / 360, rgb(C, 0)); sweep.addColorStop(1, rgb(C, 0));
      g.fillStyle = sweep;
      g.beginPath(); g.arc(cx, cy, r * 0.86, 0, Math.PI * 2); g.arc(cx, cy, r * 0.45, 0, Math.PI * 2, true); g.fill();
    }
    const sa = deg(R.sweep);
    g.strokeStyle = rgb(mix(C, WHITE, 0.3), 0.9); g.lineWidth = 2; g.shadowColor = rgb(C); g.shadowBlur = 12;
    g.beginPath(); g.moveTo(cx + Math.cos(sa) * r * 0.45, cy + Math.sin(sa) * r * 0.45); g.lineTo(cx + Math.cos(sa) * r * 0.86, cy + Math.sin(sa) * r * 0.86); g.stroke();

    // rotating arc segments, glowing
    for (const a of ARCS) {
      const rad = r * a.rad;
      const dir = a.rad > 0.6 && a.rad < 0.7 ? -1 : 1;
      const speed = a.rad > 0.7 ? 1 : 1.7;
      const start = deg(a.offset + R.angle * dir * speed);
      g.strokeStyle = a.idx % 2 === 0 ? rgb(C) : rgb(mix(C, BG, 0.45));
      g.shadowBlur = a.idx % 2 === 0 ? 14 : 4;
      g.lineWidth = a.width * 1.4;
      g.beginPath(); g.arc(cx, cy, rad, start, start + deg(a.extent)); g.stroke();
    }

    // orbiting particles
    g.shadowBlur = 6;
    for (const p of PARTICLES) {
      p.a += dt * p.s * (0.4 + spin * 0.25);
      const pr = r * p.r;
      g.fillStyle = rgb(mix(C, WHITE, 0.4), 0.25 + p.z * 0.6);
      circle(cx + Math.cos(p.a) * pr, cy + Math.sin(p.a) * pr, 1 + p.z * 1.6); g.fill();
    }

    // inner ring, reacting to the voice
    const inner = r * 0.40 + pulse * r * pulseSize * 0.2 + voice * r * 0.05;
    g.shadowBlur = 16; g.strokeStyle = rgb(mix(R.dim, C, pulse)); g.lineWidth = 3;
    circle(cx, cy, inner); g.stroke();
    // voice ripple
    if (voice > 0.05) {
      g.strokeStyle = rgb(C, 0.5 * voice); g.lineWidth = 1.5;
      circle(cx, cy, inner + 6 + voice * r * 0.1); g.stroke();
    }
    g.shadowBlur = 0;

    // crosshair marks
    g.strokeStyle = rgb(mix(EDGE, C, 0.7)); g.lineWidth = 2;
    for (let i = 0; i < 4; i++) {
      const a = deg(i * 90 + 45 + R.angle * 0.3);
      g.beginPath(); g.moveTo(cx + Math.cos(a) * r * 0.30, cy + Math.sin(a) * r * 0.30); g.lineTo(cx + Math.cos(a) * r * 0.36, cy + Math.sin(a) * r * 0.36); g.stroke();
    }

    // the core: layered glow and a hot centre
    const core = r * (0.19 + pulse * pulseSize * 0.6 + voice * 0.08);
    const glow = g.createRadialGradient(cx, cy, core * 0.2, cx, cy, core * 2.2);
    glow.addColorStop(0, rgb(mix(C, WHITE, 0.7), 1));
    glow.addColorStop(0.42, rgb(mix(C, WHITE, 0.35 + pulse * 0.25), 0.95));
    glow.addColorStop(0.5, rgb(C, 0.5));
    glow.addColorStop(1, rgb(C, 0));
    g.fillStyle = glow; circle(cx, cy, core * 2.2); g.fill();
    g.strokeStyle = rgb(WHITE, 0.25); g.lineWidth = 1; circle(cx, cy, core * 0.98); g.stroke();

    if (state === "locked") {
      const w = r * 0.15;
      g.fillStyle = "rgba(245,250,255,.95)"; g.strokeStyle = "rgba(245,250,255,.95)"; g.lineWidth = 7;
      g.beginPath(); g.arc(cx, cy - w * 0.45, w * 0.65, Math.PI, 0); g.stroke();
      g.fillRect(cx - w, cy - w * 0.4, w * 2, w * 1.5);
      g.fillStyle = rgb(C); circle(cx, cy + w * 0.3, w * 0.22); g.fill();
    }
  }

  // ------------------------------------------------------------------ voice meter
  const BARS = 40, levels = new Array(BARS).fill(0.05);
  let meterT = 0;
  function drawMeter(dt) {
    meterT += dt;
    const W = wave.width, H = wave.height, gap = 5, bw = (W - gap * (BARS - 1)) / BARS;
    wg.clearRect(0, 0, W, H);
    const C = R.colour;
    for (let i = 0; i < BARS; i++) {
      const centre = 1 - Math.abs(i - (BARS - 1) / 2) / (BARS / 2);
      let target;
      if (state === "speaking") target = 0.25 + 0.75 * Math.random() * (0.4 + 0.6 * centre);
      else if (state === "listening") target = 0.06 + micSmooth * (0.5 + 0.5 * Math.random()) * (0.3 + 0.7 * centre);
      else if (state === "thinking") { const pos = (meterT * 14) % (BARS * 1.6); target = 0.08 + 0.7 * Math.max(0, 1 - Math.abs(i - pos) / 3); }
      else target = 0.05 + 0.04 * (Math.sin(meterT * 2 + i * 0.5) + 1);
      levels[i] += (target - levels[i]) * Math.min(1, dt * 14);
      const h = Math.max(2, H * 0.9 * levels[i]);
      wg.fillStyle = rgb(mix(EDGE, C, 0.35 + levels[i] * 0.65));
      wg.shadowColor = rgb(C); wg.shadowBlur = levels[i] > 0.3 ? 8 : 0;
      wg.fillRect(i * (bw + gap), H - h, bw, h);
    }
  }

  let last = performance.now();
  function frame(now) {
    const dt = Math.min(0.1, (now - last) / 1000);
    last = now;
    drawReactor(dt, now / 1000);
    drawMeter(dt);
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // ------------------------------------------------------------------ communication log
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const stamp = () => new Date().toLocaleTimeString("en-GB", { hour12: false });
  const scrollDown = () => { feed.scrollTop = feed.scrollHeight; };

  function addUser(text, via) {
    finishAll();
    live = null;
    const el = document.createElement("div");
    el.className = "msg you";
    el.innerHTML = `<div class="head">YOU <span class="time">// ${stamp()}${via === "voice" ? " // VOICE" : ""}</span> &lt;</div><div class="text"></div>`;
    el.querySelector(".text").textContent = text;
    feed.appendChild(el);
    scrollDown();
  }

  let live = null;       // the Jarvis entry being built (work log, then reply)
  const queue = [];
  let typing = null;

  function openEntry() {
    if (live) return live;
    const el = document.createElement("div");
    el.className = "msg jarvis";
    el.innerHTML = `<div class="head">&gt; JARVIS <span class="time">// ${stamp()}</span></div><div class="steps"></div><div class="text"></div>`;
    feed.appendChild(el);
    live = el;
    scrollDown();
    return el;
  }

  function thinking(on) {
    const el = on ? openEntry() : live;
    if (!el) return;
    let line = el.querySelector(".think-line");
    if (on && !line && !el.querySelector(".text").textContent) {
      line = document.createElement("div");
      line.className = "think-line";
      line.innerHTML = `[◐] PROCESSING REQUEST<span class="dots"></span>`;
      el.querySelector(".steps").appendChild(line);
    } else if (!on && line) line.remove();
    if (!on && el && !el.querySelector(".steps").childElementCount && !el.querySelector(".text").textContent) { el.remove(); live = null; }
  }

  function step(label, status) {
    const el = openEntry();
    const steps = el.querySelector(".steps");
    const think = steps.querySelector(".think-line");
    if (think) think.remove();
    let row = [...steps.children].find((r) => r.dataset.label === label && r.classList.contains("run"));
    if (!row) {
      row = document.createElement("div");
      row.dataset.label = label;
      row.innerHTML = `<span class="mark"></span><span class="lbl"></span>`;
      row.querySelector(".lbl").textContent = label.toUpperCase();
      steps.appendChild(row);
    }
    row.className = `step ${status || "run"}`;
    row.querySelector(".mark").innerHTML = status === "ok" ? "[✓]" : status === "fail" ? "[✗]" : `<span class="spin"></span>`;
    scrollDown();
  }

  // Light markdown clean-up for a terminal readout: bullets become ▸, ** and ` are dropped.
  function plain(text) {
    return String(text).replace(/\r/g, "")
      .replace(/```[a-z]*\n?/gi, "")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/^\s*[-*•]\s+/gm, "  ▸ ")
      .trim();
  }

  function reply(text, interim) {
    queue.push({ text: plain(text), interim: !!interim });
    if (!typing) nextReply();
  }

  function nextReply() {
    if (!queue.length) { typing = null; return; }
    const { text, interim } = queue.shift();
    const el = openEntry();
    const think = el.querySelector(".think-line");
    if (think) think.remove();
    // "On it" while working keeps the entry open for the steps and the result that follow.
    if (!interim) {
      live = null;
      el.querySelectorAll(".step.run").forEach((r) => { r.className = "step ok"; r.querySelector(".mark").textContent = "[✓]"; });
    }
    const box = el.querySelector(".text");
    if (box.textContent) box.appendChild(document.createElement("br"));
    const node = document.createTextNode("");
    const cursor = document.createElement("span");
    cursor.className = "cursor";
    box.append(node, cursor);
    // long replies type faster, so typing takes at most ~2.5 s
    const step = Math.max(1, Math.ceil(text.length / 160));
    typing = { el, text, node, cursor, done: 0, step };
    tick();
  }

  function tick() {
    const t = typing;
    if (!t) return;
    t.done = Math.min(t.text.length, t.done + t.step);
    t.node.data = t.text.slice(0, t.done);
    scrollDown();
    if (t.done < t.text.length) t.timer = setTimeout(tick, 16);
    else endReply();
  }

  function endReply() {
    const t = typing;
    if (!t) return;
    clearTimeout(t.timer);
    t.node.data = t.text;
    t.cursor.remove();
    typing = null;
    scrollDown();
    setTimeout(nextReply, 60);
  }

  function finishAll() { while (typing) endReply(); }

  function boot(lines) {
    const el = document.createElement("div");
    el.className = "boot";
    lines.forEach(([name, value, warn], i) => {
      const row = document.createElement("div");
      row.style.animationDelay = `${i * 0.14}s`;
      const left = `[BOOT] ${String(name).toUpperCase()} `;
      row.innerHTML = `${esc(left.padEnd(32, "."))} <b class="${warn ? "warn" : ""}">${esc(String(value).toUpperCase())}</b>`;
      el.appendChild(row);
    });
    feed.appendChild(el);
  }

  // ------------------------------------------------------------------ readouts and panels
  function setGauge(id, value) {
    const box = $(id + "-g");
    box.style.setProperty("--p", Math.round(value));
    box.classList.toggle("hot", value >= 85);
    $(id).textContent = `${Math.round(value)}%`;
  }

  let cmds = 0;
  function setStatus(s) {
    if (s.user) userName = String(s.user).toUpperCase();
    if (s.online != null) {
      $("net-pill").className = "tag " + (s.online ? "on" : "off");
      $("net-text").textContent = s.online ? "ONLINE" : "OFFLINE";
      $("net").textContent = s.online ? "ONLINE" : "OFFLINE";
      $("net").className = s.online ? "ok" : "warn";
    }
    if (s.model) $("model-pill").textContent = String(s.model).toUpperCase();
    if (s.locked != null) {
      const locked = s.locked === true;
      $("lock-pill").textContent = s.locked === "off" ? "NO PASSWORD" : locked ? "LOCKED" : "UNLOCKED";
      $("lock-pill").className = locked ? "warn" : "";
      $("sec").textContent = s.locked === "off" ? "OPEN" : locked ? "LOCKED" : "CLEARED";
      $("sec").className = s.locked === "off" ? "" : locked ? "bad" : "ok";
      $("input").type = locked ? "password" : "text";
      $("input").placeholder = locked ? "ENTER PASSWORD…" : "ENTER COMMAND…";
    }
    if (s.cpu != null) setGauge("cpu", s.cpu);
    if (s.ram != null) setGauge("ram", s.ram);
    if (s.cmds != null) cmds = s.cmds;
    $("ticker").textContent = `SESSION ${String(cmds).padStart(3, "0")} CMDS // VOICE: WHISPER // MAIL: WATCHING // MEMORY: ${$("mem-count").textContent} FACTS // SAY “LOCK YOURSELF” TO SECURE`;
  }

  const fmtSecs = (n) => (n < 60 ? `${n}S` : `${Math.floor(n / 60)}M ${n % 60}S`);
  function setTasks(list) {
    const ul = $("tasks");
    $("task-count").textContent = list.filter((t) => t.status === "running").length;
    if (!list.length) { ul.innerHTML = `<li class="empty mono">NO BACKGROUND OPERATIONS</li>`; return; }
    ul.querySelector(".empty")?.remove();
    const seen = new Set();
    list.forEach((t) => {
      seen.add(String(t.id));
      let li = ul.querySelector(`[data-id="${t.id}"]`);
      if (!li) {
        li = document.createElement("li");
        li.dataset.id = t.id;
        li.innerHTML = `<div class="t"></div><div class="s"></div>`;
        ul.appendChild(li);
      }
      li.className = `task ${t.status}`;
      li.querySelector(".t").textContent = `#${t.id} ${t.title}`;
      li.querySelector(".s").textContent = t.status === "running" ? `RUNNING // ${fmtSecs(t.seconds)}` : String(t.status).toUpperCase();
    });
    [...ul.children].forEach((li) => { if (!seen.has(li.dataset.id)) li.remove(); });
  }

  const JOB_STATE = { running: "IN PROGRESS", review: "AWAITING REVIEW", done: "COMPLETE", failed: "FAILED", cancelled: "CANCELLED" };
  function setJobs(list) {
    const ul = $("jobs");
    $("job-count").textContent = list.filter((j) => j.running).length;
    if (!list.length) { ul.innerHTML = `<li class="empty mono">NO ACTIVE MISSIONS</li>`; return; }
    ul.innerHTML = "";
    list.forEach((j) => {
      const li = document.createElement("li");
      li.className = `job ${j.status}`;
      const head = document.createElement("div");
      head.className = "t";
      head.innerHTML = `<span></span><i></i>`;
      head.querySelector("span").textContent = `#${j.id} ${j.title}`;
      head.querySelector("i").textContent = JOB_STATE[j.status] || String(j.status).toUpperCase();
      const steps = document.createElement("ol");
      j.steps.forEach((s) => {
        const row = document.createElement("li");
        row.className = s.status;
        row.innerHTML = `<b></b><span></span><em></em>`;
        row.querySelector("b").textContent = s.agent.toUpperCase();
        row.querySelector("span").textContent = s.label;
        row.querySelector("em").textContent = s.progress || "";
        steps.appendChild(row);
      });
      li.append(head, steps);
      ul.appendChild(li);
    });
  }

  const openReviews = new Set();
  const KIND = { email: "EMAIL DRAFT", call: "CALL SCRIPT", publish: "PUBLISH SITE", action: "LAPTOP ACTION" };
  function setReviews(list) {
    const ul = $("reviews");
    $("review-count").textContent = list.length;
    if (!list.length) { ul.innerHTML = `<li class="empty mono">NOTHING TO REVIEW</li>`; return; }
    ul.innerHTML = "";
    list.forEach((r) => {
      const li = document.createElement("li");
      li.className = "rev" + (openReviews.has(r.id) ? " open" : "");
      li.innerHTML = `<div class="k"></div><div class="t"></div><div class="b"></div>
        <div class="acts"><button class="ok">APPROVE</button><button class="no">REJECT</button><button class="more">READ</button></div>`;
      li.querySelector(".k").textContent = `#${r.id} // ${KIND[r.kind] || r.kind.toUpperCase()}${r.to ? " // " + r.to : ""}`;
      li.querySelector(".t").textContent = r.title;
      li.querySelector(".b").textContent = r.body;
      const decide = (d) => { li.style.opacity = 0.4; if (api) api.review(r.id, d); };
      li.querySelector(".ok").onclick = () => decide("approve");
      li.querySelector(".no").onclick = () => decide("reject");
      li.querySelector(".more").onclick = () => {
        li.classList.toggle("open");
        li.classList.contains("open") ? openReviews.add(r.id) : openReviews.delete(r.id);
      };
      ul.appendChild(li);
    });
  }

  let memoryKeys = null;
  function setMemory(facts) {
    const ul = $("memory");
    $("mem-count").textContent = facts.length;
    if (!facts.length) { ul.innerHTML = `<li class="empty mono">MEMORY BANK EMPTY</li>`; memoryKeys = new Set(); return; }
    const before = memoryKeys;
    memoryKeys = new Set(facts.map((f) => f.text));
    ul.innerHTML = "";
    facts.slice().reverse().forEach((f, i) => {
      const li = document.createElement("li");
      li.textContent = f.text;
      li.title = f.added ? `Stored ${f.added}` : "";
      if (before && !before.has(f.text)) li.classList.add("fresh");
      else li.style.animationDelay = `${Math.min(i, 12) * 0.05}s`;
      ul.appendChild(li);
    });
  }

  function clock() {
    const now = new Date();
    $("time-big").textContent = now.toLocaleTimeString("en-GB", { hour12: false });
    $("clock").textContent = now.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
    $("date").textContent = now.toLocaleDateString("en-GB").replace(/\//g, ".");
    $("day").textContent = now.toLocaleDateString("en-GB", { weekday: "long" }).toUpperCase();
  }
  setInterval(clock, 1000); clock();

  // ------------------------------------------------------------------ wiring
  const handlers = {
    state: (p) => (typeof p === "string" ? setState(p) : setState(p.state, p.sub)),
    user: (p) => addUser(p.text, p.via),
    thinking: (p) => thinking(p !== false),
    step: (p) => step(p.label, p.status),
    reply: (p) => reply(p.text, p.interim),
    status: setStatus,
    tasks: setTasks,
    memory: setMemory,
    jobs: setJobs,
    reviews: setReviews,
    boot: boot,
  };
  function dispatch(events) {
    for (const [kind, payload] of events || []) {
      try { handlers[kind] && handlers[kind](payload); } catch (e) { console.error(kind, e); }
    }
  }
  window.jarvisUI = { dispatch };

  let api = null;
  async function poll() {
    if (!api) return;
    try {
      const news = await api.poll();
      mic = Math.max(0, Math.min(1, (news && news.mic) || 0));
      dispatch(news && news.events);
    } catch (e) { /* window closing */ }
    setTimeout(poll, 70);
  }

  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = $("input");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    if (api) api.send(text); else demoSend(text);
  });
  $("mic").addEventListener("click", () => { if (api) api.wake(); else setState("listening"); });
  document.addEventListener("keydown", (e) => { if (!e.ctrlKey && !e.altKey && !e.metaKey && e.key.length === 1) $("input").focus(); });

  const demoTimers = [];
  let demoRan = false;
  window.addEventListener("pywebviewready", () => {
    if (demoRan) {  // a demo started before the app connected: wipe it
      demoTimers.forEach(clearTimeout);
      finishAll();
      feed.innerHTML = "";
      setTasks([]); setMemory([]); setJobs([]); setReviews([]);
    }
    api = window.pywebview.api;
    api.ready();
    poll();
  });

  // ------------------------------------------------------------------ demo (plain browser only)
  function demoSend(text) {
    addUser(text, "typed");
    setState("thinking"); thinking(true);
    demoTimers.push(setTimeout(() => step("Analysing request", "ok"), 700));
    demoTimers.push(setTimeout(() => { setState("speaking"); reply(`Acknowledged: ${text}. In the live system I would carry that out now.`); }, 1300));
    demoTimers.push(setTimeout(() => setState("idle"), 4200));
  }

  function demo(snapshot) {
    demoRan = true;
    const at = (ms, fn) => (snapshot ? fn() : demoTimers.push(setTimeout(fn, ms)));
    setStatus({ online: true, model: "Cloud AI", locked: false, cpu: 42, ram: 74, cmds: 3, user: "Sarthak" });
    setMemory([
      { text: "Sister is Priya", added: "2026-12-02" },
      { text: "Portfolio project lives in Desktop/portfolio", added: "2026-12-05" },
      { text: "Prefers short spoken answers", added: "2026-12-08" },
      { text: "Exams start on 18 December", added: "2026-12-10" },
    ]);
    setStatus({ locked: true });
    boot([["Core systems", "Online", 0], ["Voice recognition", "Active", 0], ["Language model", "Cloud + local", 0], ["Mail monitor", "Armed", 0], ["Security", "Locked", 1]]);
    if (!snapshot) {
      setState("locked");
      at(900, () => reply("Jarvis is locked. Please say the password, or type it below."));
      at(2400, () => { addUser("(hidden while Jarvis is locked)", "voice"); setState("thinking"); });
      at(2900, () => { setStatus({ locked: false }); setState("speaking"); reply("Password accepted. Welcome back, Sarthak."); });
    } else {
      setStatus({ locked: false });
      reply("Password accepted. Welcome back, Sarthak.");
    }
    at(3600, () => { setState("listening"); mic = 0.6; });
    at(4600, () => { mic = 0; addUser("open my portfolio in VS Code and find bugs", "voice"); });
    at(4800, () => { setState("thinking"); thinking(true); });
    at(5200, () => step("Opening folder portfolio", "ok"));
    at(5800, () => step("Opening VS Code", "ok"));
    at(6400, () => step("Reviewing code app.js, contact.js", snapshot ? "ok" : "run"));
    at(8200, () => {
      setState("speaking");
      reply("Two issues found in your portfolio:\n- The contact form never checks for an empty email, so blank messages get sent.\n- menu.js runs before the page loads, so the mobile menu button does nothing.\nShall I patch both?");
    });
    at(8300, () => setTasks([
      { id: 4, title: "Accessibility sweep of the portfolio", status: "running", seconds: 42 },
      { id: 3, title: "Summarize today's mail", status: "done", seconds: 18 },
    ]));
    at(8600, () => setJobs([{ id: 1, title: "Websites for Goa hotels", status: "running", running: true, steps: [
      { agent: "Scout", label: "Find hotels in Goa without a website", status: "done", progress: "" },
      { agent: "Scout", label: "Double-check each place has no website", status: "done", progress: "" },
      { agent: "Dev", label: "Build a website for each place", status: "running", progress: "6/9" },
      { agent: "Scribe", label: "Write a call script for each place", status: "waiting", progress: "" },
      { agent: "Scribe", label: "Write the report", status: "waiting", progress: "" },
    ] }]));
    at(9000, () => setReviews([
      { id: 1, job: 1, kind: "email", title: "Email Casa Anjuna Guest House", to: "stay@casaanjuna.in", body: "Hi,\n\nI came across Casa Anjuna on the map and noticed you don't have a website yet, so I made you a free sample one..." },
      { id: 2, job: 1, kind: "call", title: "Call Hotel Sea Breeze", to: "+91 832 227 1234", body: "Opening: Hi, this is Sarthak. I build websites for small hotels in Goa..." },
    ]));
    at(13000, () => setState("idle"));
  }

  const params = new URLSearchParams(location.search);
  if (params.has("snapshot")) {
    document.body.classList.add("still");
    demo(true);
    finishAll();
    const shot = params.get("snapshot") || "speaking";
    if (shot === "locked") { feed.innerHTML = ""; setStatus({ locked: true }); boot([["Core systems", "Online", 0], ["Voice recognition", "Active", 0], ["Security", "Locked", 1]]); reply("Jarvis is locked. Please say the password, or type it below."); finishAll(); $("input").value = "hunter22"; }
    setState(shot);
    mic = 0.6;
  } else {
    setState("idle");
    setTimeout(() => { if (!api && !window.pywebview) demo(false); }, 1500);
  }
})();
