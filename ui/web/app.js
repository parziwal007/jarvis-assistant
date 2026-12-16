/* Jarvis HUD front-end.
 *
 * Python (ui/webview_ui.py) owns all the logic. This page asks it for news with api.poll() about 14 times
 * a second and gets back {events: [...], mic: 0..1}. Each event is [kind, payload]:
 *   state    {state: "idle" | "listening" | "thinking" | "speaking" | "locked" | "error", sub}
 *   user     {text, via}              a command the user typed or said
 *   thinking true / false             show or clear the "processing" line
 *   step     {label, status}          a tool step in the work log ("run" | "ok" | "fail")
 *   reply    {text, interim}          Jarvis's answer, typed out like a terminal (interim: "on it" while working)
 *   status   {online, model, locked, cpu, ram, battery: {percent, plugged}, cmds, user}
 *   tasks    [{id, title, status, seconds}]
 *   memory   [{text, added}]
 *   jobs     [{id, title, status, running, steps: [{agent, label, status, progress}]}]
 *   reviews  [{id, job, kind, title, body, to}]   items waiting for the user's approval
 *   boot     [[name, value, warn]]
 * The page calls back api.send(text), api.wake() and api.review(id, "approve" | "reject").
 * Opened in a normal browser (no pywebview), it plays a demo so the design can be checked;
 * ?snapshot=<state> freezes it in one state for screenshots.
 */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const feed = $("feed");
  const params = new URLSearchParams(location.search);
  const STILL = params.has("snapshot");

  // ------------------------------------------------------------------ states
  const STATES = {
    //          colour     dim        title          subtitle                       spin pulse size
    idle:      ["#48e4ff", "#0f5a78", "STANDING BY", "SAY “JARVIS” OR TYPE BELOW", 0.6, 0.8, 0.04],
    listening: ["#48e4ff", "#1690b0", "LISTENING",   "GO AHEAD, {name}",            1.4, 2.2, 0.10],
    thinking:  ["#ffae2e", "#8a5a12", "PROCESSING",  "WORKING ON IT",               4.5, 3.0, 0.06],
    speaking:  ["#7cf4ff", "#1aa6c4", "SPEAKING",    "VOICE OUTPUT ACTIVE",         1.8, 6.0, 0.16],
    locked:    ["#ff3d4f", "#7a1e28", "LOCKED",      "AUTHORIZATION REQUIRED",      0.4, 1.0, 0.05],
    error:     ["#ff3d4f", "#7a1e28", "MIC ERROR",   "",                            0.3, 0.6, 0.03],
  };
  const BG = [1, 8, 18], EDGE = [22, 70, 110], WHITE = [255, 255, 255];
  let state = "idle", userName = "SARTHAK";

  const hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const mix = (a, b, t) => a.map((v, i) => v + (b[i] - v) * Math.max(0, Math.min(1, t)));
  const rgb = (c, a = 1) => `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${a})`;
  const deg = (d) => (d * Math.PI) / 180;

  // Text that "decodes" from random glyphs into the real words, like the films' HUD readouts.
  const GLYPHS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#%&@<>/\\";
  function decode(el, text) {
    clearInterval(el._decode);
    if (STILL) { el.textContent = text; return; }
    let n = 0;
    el._decode = setInterval(() => {
      n += 1;
      el.textContent = [...text].map((ch, i) => (ch === " " || i < n * 1.6 ? ch : GLYPHS[(Math.random() * GLYPHS.length) | 0])).join("");
      if (n * 1.6 >= text.length) { clearInterval(el._decode); el.textContent = text; }
    }, 28);
  }

  function setState(next, sub) {
    if (!STATES[next]) return;
    const changed = next !== state;
    const prev = state;
    state = next;
    const [, , title, defSub] = STATES[next];
    const text = (sub || defSub).replace("{name}", userName).toUpperCase();
    if (changed || !$("state-title").textContent) decode($("state-title"), title);
    $("state-sub").textContent = text ? `// ${text}` : "";
    document.body.className = document.body.className.replace(/\bs-\w+/g, "").trim() + ` s-${next}`;
    $("mic").classList.toggle("on", next === "listening");
    if (changed && prev) logEvent(`STATE <b>${title}</b>`, next === "locked" || next === "error" ? "x" : next === "thinking" ? "w" : "");
  }

  // ------------------------------------------------------------------ the reactor stage
  // A particle-cloud core inside the arc reactor's rings, a gyroscope of tilted holo-rings around it,
  // eight radial markers, data callouts, and a perspective grid floor underneath.
  const orb = $("orb"), g = orb.getContext("2d");
  const wave = $("wave"), wg = wave.getContext("2d");
  const radar = $("radar"), rg = radar.getContext("2d");
  const R = { angle: 0, sweep: 0, phase: 0, spinY: 0, floor: 0, colour: hex("#48e4ff"), dim: hex("#0f5a78") };
  let mic = 0, micSmooth = 0, voice = 0, pulse = 0;
  const ARCS = [];
  for (const [rad, extent, width, count] of [[0.80, 70, 5, 3], [0.67, 38, 2.5, 4], [0.55, 110, 3.5, 2]])
    for (let k = 0; k < count; k++) ARCS.push({ rad, extent, width, offset: (360 / count) * k, idx: ARCS.length });
  const PARTICLES = Array.from({ length: 30 }, () => ({ a: Math.random() * 6.28, r: 0.45 + Math.random() * 0.5, s: 0.2 + Math.random() * 0.8, z: Math.random() }));
  // points spread evenly over a sphere (Fibonacci lattice)
  const SPHERE_N = 520;
  const SPHERE = Array.from({ length: SPHERE_N }, (_, i) => {
    const y = 1 - (i / (SPHERE_N - 1)) * 2, rad = Math.sqrt(1 - y * y), t = i * 2.399963;
    return { x: Math.cos(t) * rad, y, z: Math.sin(t) * rad, n: Math.random() * 6.28 };
  });

  let W = 0, H = 0, dpr = 1;
  function fit() {
    dpr = Math.min(1.5, window.devicePixelRatio || 1);
    const w = Math.max(1, Math.round(orb.clientWidth * dpr)), h = Math.max(1, Math.round(orb.clientHeight * dpr));
    if (w !== orb.width || h !== orb.height) { orb.width = w; orb.height = h; }
    W = w; H = h;
  }
  window.addEventListener("resize", fit);

  function circle(ctx, x, y, r) { ctx.beginPath(); ctx.arc(x, y, Math.max(0, r), 0, Math.PI * 2); }

  function drawFloor(cx, horizon, C) {
    // perspective grid that streams towards the viewer
    g.save();
    g.beginPath(); g.rect(0, horizon, W, H - horizon); g.clip();
    const depth = H - horizon;
    const fade = g.createLinearGradient(0, horizon, 0, H);
    fade.addColorStop(0, rgb(C, 0)); fade.addColorStop(0.35, rgb(C, 0.16)); fade.addColorStop(1, rgb(C, 0.05));
    g.strokeStyle = fade; g.lineWidth = 1 * dpr;
    for (let k = -14; k <= 14; k++) {
      g.beginPath(); g.moveTo(cx + k * W * 0.012, horizon); g.lineTo(cx + k * W * 0.16, H); g.stroke();
    }
    const rows = 9;
    for (let k = 0; k < rows; k++) {
      const t = (k + R.floor) / rows, y = horizon + depth * t * t;
      g.beginPath(); g.moveTo(0, y); g.lineTo(W, y); g.stroke();
    }
    g.restore();
  }

  function drawGyro(cx, cy, r, C) {
    // two tilted rings that read as 3D orbits around the reactor
    g.save(); g.translate(cx, cy);
    for (const [tilt, dir, rx, ry] of [[-18, 1, 1.22, 0.30], [24, -1, 1.12, 0.24]]) {
      g.save(); g.rotate(deg(tilt + Math.sin(R.angle * 0.01) * 4));
      g.strokeStyle = rgb(C, 0.28); g.lineWidth = 1.2 * dpr;
      g.setLineDash([2 * dpr, 7 * dpr]); g.lineDashOffset = -R.angle * dir * 0.6;
      g.beginPath(); g.ellipse(0, 0, r * rx, r * ry, 0, 0, Math.PI * 2); g.stroke();
      g.setLineDash([]);
      g.strokeStyle = rgb(C, 0.55); g.lineWidth = 2 * dpr;
      const a0 = deg(R.angle * dir * 1.3);
      g.beginPath(); g.ellipse(0, 0, r * rx, r * ry, 0, a0, a0 + 0.9); g.stroke();
      // a bright node riding the orbit
      const a = deg(R.angle * dir * 1.3) + 0.9;
      g.fillStyle = rgb(mix(C, WHITE, 0.6)); g.shadowColor = rgb(C); g.shadowBlur = 10 * dpr;
      circle(g, Math.cos(a) * r * rx, Math.sin(a) * r * ry, 2.6 * dpr); g.fill(); g.shadowBlur = 0;
      g.restore();
    }
    g.restore();
  }

  function drawMarkers(cx, cy, r, C) {
    g.save(); g.translate(cx, cy); g.rotate(deg(R.angle * 0.05));
    g.strokeStyle = rgb(C, 0.22); g.lineWidth = 1 * dpr; circle(g, 0, 0, r * 1.06); g.stroke();
    for (let i = 0; i < 8; i++) {
      g.save(); g.rotate(deg(i * 45));
      g.fillStyle = rgb(C, i % 2 ? 0.45 : 0.85);
      g.beginPath(); g.moveTo(0, -r * 1.06 + 7 * dpr); g.lineTo(-5 * dpr, -r * 1.06 - 3 * dpr); g.lineTo(5 * dpr, -r * 1.06 - 3 * dpr); g.closePath(); g.fill();
      g.fillRect(-0.5 * dpr, -r * 1.16, 1 * dpr, r * 0.06);
      g.restore();
    }
    // a bracketed arc segment that slowly circles the outside
    g.rotate(deg(-R.angle * 0.12));
    g.strokeStyle = rgb(C, 0.5); g.lineWidth = 3 * dpr;
    g.beginPath(); g.arc(0, 0, r * 1.11, deg(200), deg(250)); g.stroke();
    g.beginPath(); g.arc(0, 0, r * 1.11, deg(20), deg(42)); g.stroke();
    g.restore();
  }

  function drawCallouts(cx, cy, r, C) {
    const spin = STATES[state][4];
    const labels = [
      [-140, "CORE SYNC", `${(99.2 + pulse * 0.7).toFixed(2)}%`],
      [-35, "SPIN RATE", `${(spin * 60).toFixed(0)} RPM`],
      [150, "VOICE GAIN", `${Math.round(voice * 100)}%`],
    ];
    g.font = `${10.5 * dpr}px ${getComputedStyle(document.body).getPropertyValue("--mono")}`;
    g.textBaseline = "alphabetic";
    for (const [a, name, value] of labels) {
      const ang = deg(a), x1 = cx + Math.cos(ang) * r * 0.94, y1 = cy + Math.sin(ang) * r * 0.94;
      const x2 = cx + Math.cos(ang) * r * 1.3, y2 = cy + Math.sin(ang) * r * 1.3;
      const right = Math.cos(ang) > 0, x3 = x2 + (right ? 1 : -1) * r * 0.32;
      if (x3 < 6 * dpr || x3 > W - 6 * dpr) continue;
      g.strokeStyle = rgb(C, 0.45); g.lineWidth = 1 * dpr;
      g.beginPath(); g.moveTo(x1, y1); g.lineTo(x2, y2); g.lineTo(x3, y2); g.stroke();
      g.fillStyle = rgb(C); circle(g, x1, y1, 2.2 * dpr); g.fill();
      g.textAlign = right ? "right" : "left";
      g.fillStyle = rgb(mix(EDGE, C, 0.75)); g.fillText(name, x3, y2 - 5 * dpr);
      g.fillStyle = rgb(mix(C, WHITE, 0.5)); g.fillText(value, x3, y2 + 13 * dpr);
    }
  }

  function drawReactor(cx, cy, r, dt, time) {
    const [, , , , spin, , pulseSize] = STATES[state];
    const C = R.colour;

    // bloom behind everything
    const bloom = g.createRadialGradient(cx, cy, r * 0.1, cx, cy, r * 1.25);
    bloom.addColorStop(0, rgb(C, 0.2 + pulse * 0.08 + voice * 0.2));
    bloom.addColorStop(0.45, rgb(C, 0.06));
    bloom.addColorStop(1, rgb(C, 0));
    g.fillStyle = bloom; g.fillRect(cx - r * 1.3, cy - r * 1.3, r * 2.6, r * 2.6);

    // outer tick ring
    g.save(); g.translate(cx, cy); g.rotate(deg(-R.angle * 0.08));
    for (let i = 0; i < 90; i++) {
      const major = i % 5 === 0, a = deg(i * 4);
      const inner = r - (major ? 18 : 9) * dpr;
      g.strokeStyle = rgb(mix(EDGE, C, major ? 0.45 + pulse * 0.3 : 0.22));
      g.lineWidth = (major ? 2.6 : 1.1) * dpr;
      g.beginPath(); g.moveTo(Math.cos(a) * inner, Math.sin(a) * inner); g.lineTo(Math.cos(a) * (r - 3 * dpr), Math.sin(a) * (r - 3 * dpr)); g.stroke();
    }
    g.restore();
    g.strokeStyle = rgb(mix(EDGE, C, 0.5)); g.lineWidth = 1.4 * dpr; circle(g, cx, cy, r - 1 * dpr); g.stroke();
    g.setLineDash([3 * dpr, 9 * dpr]); g.strokeStyle = rgb(mix(EDGE, C, 0.38)); circle(g, cx, cy, r * 0.9); g.stroke(); g.setLineDash([]);

    // radar sweep with a fading trail
    if (g.createConicGradient) {
      const sweep = g.createConicGradient(deg(R.sweep - 50), cx, cy);
      sweep.addColorStop(0, rgb(C, 0)); sweep.addColorStop(50 / 360, rgb(C, 0.26)); sweep.addColorStop(50.5 / 360, rgb(C, 0)); sweep.addColorStop(1, rgb(C, 0));
      g.fillStyle = sweep;
      g.beginPath(); g.arc(cx, cy, r * 0.86, 0, Math.PI * 2); g.arc(cx, cy, r * 0.47, 0, Math.PI * 2, true); g.fill();
    }
    const sa = deg(R.sweep);
    g.strokeStyle = rgb(mix(C, WHITE, 0.3), 0.85); g.lineWidth = 1.6 * dpr; g.shadowColor = rgb(C); g.shadowBlur = 10 * dpr;
    g.beginPath(); g.moveTo(cx + Math.cos(sa) * r * 0.47, cy + Math.sin(sa) * r * 0.47); g.lineTo(cx + Math.cos(sa) * r * 0.86, cy + Math.sin(sa) * r * 0.86); g.stroke();

    // rotating arc segments, glowing
    for (const a of ARCS) {
      const rad = r * a.rad;
      const dir = a.rad > 0.6 && a.rad < 0.7 ? -1 : 1;
      const speed = a.rad > 0.7 ? 1 : 1.7;
      const start = deg(a.offset + R.angle * dir * speed);
      g.strokeStyle = a.idx % 2 === 0 ? rgb(C) : rgb(mix(C, BG, 0.45));
      g.shadowBlur = (a.idx % 2 === 0 ? 14 : 4) * dpr;
      g.lineWidth = a.width * 1.3 * dpr;
      g.beginPath(); g.arc(cx, cy, rad, start, start + deg(a.extent)); g.stroke();
    }

    // orbiting particles
    g.shadowBlur = 0;
    for (const p of PARTICLES) {
      p.a += dt * p.s * (0.4 + spin * 0.25);
      const pr = r * p.r;
      g.fillStyle = rgb(mix(C, WHITE, 0.4), 0.25 + p.z * 0.6);
      circle(g, cx + Math.cos(p.a) * pr, cy + Math.sin(p.a) * pr, (1 + p.z * 1.6) * dpr); g.fill();
    }

    // inner ring, reacting to the voice
    const inner = r * 0.44 + pulse * r * pulseSize * 0.2 + voice * r * 0.05;
    g.shadowBlur = 16 * dpr; g.strokeStyle = rgb(mix(R.dim, C, pulse)); g.lineWidth = 2.6 * dpr;
    circle(g, cx, cy, inner); g.stroke();
    if (voice > 0.05) {
      g.strokeStyle = rgb(C, 0.5 * voice); g.lineWidth = 1.4 * dpr;
      circle(g, cx, cy, inner + 6 * dpr + voice * r * 0.1); g.stroke();
    }
    g.shadowBlur = 0;

    // particle-cloud core: a slowly turning sphere of points that swells with the voice
    const sr = r * (0.33 + pulse * pulseSize * 0.25 + voice * 0.06);
    const cy_ = Math.cos(R.spinY), sy_ = Math.sin(R.spinY), tilt = 0.42, ct = Math.cos(tilt), st = Math.sin(tilt);
    const hot = mix(C, WHITE, 0.55);
    for (const p of SPHERE) {
      const wob = 1 + voice * 0.18 * Math.sin(time * 7 + p.n * 3) + (state === "thinking" ? 0.05 * Math.sin(time * 5 + p.n) : 0);
      const x = (p.x * cy_ - p.z * sy_) * wob, z0 = (p.x * sy_ + p.z * cy_) * wob, y0 = p.y * wob;
      const y = y0 * ct - z0 * st, z = y0 * st + z0 * ct;
      const depth = (z + 1) / 2;
      g.fillStyle = rgb(depth > 0.6 ? hot : C, 0.12 + depth * 0.75);
      const s = (0.6 + depth * 1.3) * dpr;
      g.fillRect(cx + x * sr - s / 2, cy + y * sr - s / 2, s, s);
    }

    // crosshair marks
    g.strokeStyle = rgb(mix(EDGE, C, 0.7)); g.lineWidth = 2 * dpr;
    for (let i = 0; i < 4; i++) {
      const a = deg(i * 90 + 45 + R.angle * 0.3);
      g.beginPath(); g.moveTo(cx + Math.cos(a) * r * 0.37, cy + Math.sin(a) * r * 0.37); g.lineTo(cx + Math.cos(a) * r * 0.41, cy + Math.sin(a) * r * 0.41); g.stroke();
    }

    // the hot reactor centre
    const core = r * (0.09 + pulse * pulseSize * 0.3 + voice * 0.05);
    const glow = g.createRadialGradient(cx, cy, core * 0.15, cx, cy, core * 2.6);
    glow.addColorStop(0, rgb(mix(C, WHITE, 0.85), 1));
    glow.addColorStop(0.35, rgb(mix(C, WHITE, 0.4 + pulse * 0.2), 0.9));
    glow.addColorStop(0.6, rgb(C, 0.35));
    glow.addColorStop(1, rgb(C, 0));
    g.fillStyle = glow; circle(g, cx, cy, core * 2.6); g.fill();

    if (state === "locked") {
      const w = r * 0.13;
      g.fillStyle = "rgba(255,240,242,.96)"; g.strokeStyle = "rgba(255,240,242,.96)"; g.lineWidth = 6 * dpr;
      g.beginPath(); g.arc(cx, cy - w * 0.45, w * 0.65, Math.PI, 0); g.stroke();
      g.fillRect(cx - w, cy - w * 0.4, w * 2, w * 1.5);
      g.fillStyle = rgb(C); circle(g, cx, cy + w * 0.3, w * 0.22); g.fill();
    }
  }

  function drawStage(dt, time) {
    if (!W || Math.round(orb.clientWidth * Math.min(1.5, window.devicePixelRatio || 1)) !== W) fit();
    const [col, dim, , , spin, pulseSpeed] = STATES[state];
    R.colour = mix(R.colour, hex(col), STILL ? 1 : dt * 6);
    R.dim = mix(R.dim, hex(dim), STILL ? 1 : dt * 6);
    R.angle = (R.angle + spin * 60 * dt) % 36000;
    R.sweep = (R.sweep + (90 + spin * 40) * dt) % 360;
    R.phase += pulseSpeed * dt;
    R.spinY += dt * (0.25 + spin * 0.12);
    R.floor = (R.floor + dt * (0.18 + spin * 0.05)) % 1;
    micSmooth += (mic - micSmooth) * Math.min(1, dt * 12);
    voice = state === "listening" ? micSmooth : state === "speaking" ? 0.25 + 0.3 * Math.abs(Math.sin(time * 9) * Math.sin(time * 3.1)) : 0;
    pulse = (Math.sin(R.phase * Math.PI) + 1) / 2;

    g.clearRect(0, 0, W, H);
    const r = Math.min(W * 0.3, H * 0.36), cx = W / 2, cy = H * 0.47;
    drawFloor(cx, cy + r * 0.55, R.colour);
    drawGyro(cx, cy, r, R.colour);
    drawMarkers(cx, cy, r, R.colour);
    drawReactor(cx, cy, r, dt, time);
    drawCallouts(cx, cy, r, R.colour);
  }

  // ------------------------------------------------------------------ voice waveform
  let waveT = 0, amp = 0.05;
  function drawWave(dt) {
    waveT += dt;
    const Wd = wave.width, Hd = wave.height, mid = Hd / 2, C = R.colour;
    let target;
    if (state === "speaking") target = voice;
    else if (state === "listening") target = 0.05 + micSmooth * 0.9;
    else if (state === "thinking") target = 0.12;
    else target = 0.04;
    amp += (target - amp) * Math.min(1, dt * 10);
    wg.clearRect(0, 0, Wd, Hd);
    // scale ticks
    wg.fillStyle = rgb(mix(EDGE, C, 0.3));
    for (let x = 0; x <= Wd; x += 25) wg.fillRect(x, Hd - (x % 100 ? 5 : 10), 1, x % 100 ? 5 : 10);
    wg.fillRect(0, mid, Wd, 1);
    const lines = [[1, 0.95, 2.4], [0.6, 0.45, 1.4], [-0.45, 0.25, 1]];
    for (const [k, alpha, lw] of lines) {
      wg.beginPath();
      for (let x = 0; x <= Wd; x += 4) {
        const u = x / Wd, env = Math.sin(Math.PI * u) ** 1.6;
        let y = Math.sin(u * 22 + waveT * 9 * k) * 0.55 + Math.sin(u * 51 - waveT * 13) * 0.3 + Math.sin(u * 9 + waveT * 4) * 0.25;
        if (state === "thinking") y = Math.exp(-(((u - ((waveT * 0.6) % 1.2) + 0.1) * 9) ** 2)) * Math.sin(u * 90) * 2.4;
        const py = mid + y * env * amp * mid * 2.2 * k;
        x ? wg.lineTo(x, py) : wg.moveTo(x, py);
      }
      wg.strokeStyle = rgb(mix(C, WHITE, k > 0.9 ? 0.25 : 0), alpha);
      wg.lineWidth = lw; wg.shadowColor = rgb(C); wg.shadowBlur = k > 0.9 ? 10 : 0;
      wg.stroke();
    }
    wg.shadowBlur = 0;
  }

  // ------------------------------------------------------------------ operations radar
  let taskList = [];
  function drawRadar() {
    const S = radar.width, c = S / 2, r = S * 0.46, C = R.colour;
    rg.clearRect(0, 0, S, S);
    rg.strokeStyle = rgb(C, 0.3); rg.lineWidth = 1.5;
    for (const k of [1, 0.66, 0.33]) { circle(rg, c, c, r * k); rg.stroke(); }
    rg.beginPath(); rg.moveTo(c - r, c); rg.lineTo(c + r, c); rg.moveTo(c, c - r); rg.lineTo(c, c + r); rg.stroke();
    const sweep = deg(R.sweep * 1.3);
    if (rg.createConicGradient) {
      const cg = rg.createConicGradient(sweep - deg(70), c, c);
      cg.addColorStop(0, rgb(C, 0)); cg.addColorStop(70 / 360, rgb(C, 0.4)); cg.addColorStop(70.5 / 360, rgb(C, 0)); cg.addColorStop(1, rgb(C, 0));
      rg.fillStyle = cg; circle(rg, c, c, r); rg.fill();
    }
    rg.strokeStyle = rgb(mix(C, WHITE, 0.4)); rg.lineWidth = 2;
    rg.beginPath(); rg.moveTo(c, c); rg.lineTo(c + Math.cos(sweep) * r, c + Math.sin(sweep) * r); rg.stroke();
    for (const t of taskList) {
      const id = Number(t.id) || String(t.id).length;
      const a = deg((id * 137.5) % 360), d = r * (0.3 + ((id * 0.37) % 0.6));
      const behind = ((sweep - a) % (Math.PI * 2) + Math.PI * 2) % (Math.PI * 2);
      const glow = Math.max(0.35, 1 - behind / 3);
      const col = t.status === "running" ? C : t.status === "done" ? hex("#3cf0a6") : hex("#ffae2e");
      rg.fillStyle = rgb(col, glow); rg.shadowColor = rgb(col); rg.shadowBlur = 10 * glow;
      circle(rg, c + Math.cos(a) * d, c + Math.sin(a) * d, t.status === "running" ? 6 : 4.5); rg.fill();
    }
    rg.shadowBlur = 0;
  }

  let last = performance.now();
  function frame(now) {
    const dt = Math.min(0.1, (now - last) / 1000);
    last = now;
    drawStage(dt, now / 1000);
    drawWave(dt);
    drawRadar();
    tickClock();
    requestAnimationFrame(frame);
  }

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

  // ------------------------------------------------------------------ event stream (footer)
  const events = [];
  function logEvent(html, cls = "") {
    const t = new Date().toLocaleTimeString("en-GB", { hour12: false });
    events.unshift(`<span class="${cls}">${t} ${html}</span>`);
    events.length = Math.min(events.length, 14);
    $("events").innerHTML = events.join("");
  }

  // ------------------------------------------------------------------ readouts, alerts and panels
  function setMeter(id, value, label, level) {
    const box = $(id);
    box.querySelector("i").style.setProperty("--p", `${Math.max(0, Math.min(100, value))}%`);
    box.querySelector("b").textContent = label;
    box.classList.toggle("hot", level === "warn");
    box.classList.toggle("crit", level === "crit");
  }

  const S = { online: null, locked: null, cpu: null, ram: null, battery: null };
  let cmds = 0, alertKey = "";
  function setStatus(s) {
    Object.assign(S, s);
    if (s.user) userName = String(s.user).toUpperCase();
    if (s.online != null) {
      $("net-pill").className = "pill " + (s.online ? "on" : "warn");
      $("net-text").textContent = s.online ? "ONLINE" : "OFFLINE";
      $("net").textContent = s.online ? "ONLINE" : "OFFLINE";
      $("net").className = s.online ? "ok" : "warn-t";
    }
    if (s.model) { $("model-text").textContent = String(s.model).toUpperCase(); $("core").textContent = String(s.model).toUpperCase(); }
    if (s.locked != null) {
      const locked = s.locked === true;
      $("lock-text").textContent = s.locked === "off" ? "NO PASSWORD" : locked ? "LOCKED" : "SECURE";
      $("lock-pill").className = "pill " + (s.locked === "off" ? "" : locked ? "crit" : "on");
      $("sec").textContent = s.locked === "off" ? "OPEN" : locked ? "LOCKED" : "CLEARED";
      $("sec").className = s.locked === "off" ? "" : locked ? "bad" : "ok";
      $("input").type = locked ? "password" : "text";
      $("input").placeholder = locked ? "ENTER PASSPHRASE…" : "ENTER COMMAND…";
    }
    if (s.cpu != null) setMeter("m-cpu", s.cpu, `${Math.round(s.cpu)}%`, s.cpu >= 95 ? "crit" : s.cpu >= 85 ? "warn" : "");
    if (s.ram != null) setMeter("m-ram", s.ram, `${Math.round(s.ram)}%`, s.ram >= 95 ? "crit" : s.ram >= 88 ? "warn" : "");
    if (s.battery !== undefined) {
      const b = s.battery;
      if (!b) setMeter("m-bat", 100, "AC", "");
      else {
        const low = !b.plugged && b.percent <= 15 ? "crit" : !b.plugged && b.percent <= 25 ? "warn" : "";
        setMeter("m-bat", b.percent, `${Math.round(b.percent)}%${b.plugged ? " ⚡" : ""}`, low);
      }
    }
    if (s.cmds != null) { cmds = s.cmds; $("cmds").textContent = String(cmds).padStart(3, "0"); }
    updateAlert();
  }

  // Amber for "keep an eye on this", red for "act now", like the suit's helmet display.
  function updateAlert() {
    const list = [];
    const b = S.battery;
    if (b && !b.plugged && b.percent <= 15) list.push(["crit", `POWER CRITICAL // BATTERY ${Math.round(b.percent)}%`]);
    if (S.cpu >= 95) list.push(["crit", `CPU OVERLOAD // ${Math.round(S.cpu)}%`]);
    if (S.ram >= 95) list.push(["crit", `MEMORY EXHAUSTED // ${Math.round(S.ram)}%`]);
    if (S.online === false) list.push(["warn", "NETWORK LINK LOST // LOCAL SYSTEMS ONLY"]);
    if (b && !b.plugged && b.percent > 15 && b.percent <= 25) list.push(["warn", `LOW POWER // BATTERY ${Math.round(b.percent)}%`]);
    if (S.cpu >= 85 && S.cpu < 95) list.push(["warn", `HIGH CPU LOAD // ${Math.round(S.cpu)}%`]);
    if (S.ram >= 88 && S.ram < 95) list.push(["warn", `HIGH MEMORY USE // ${Math.round(S.ram)}%`]);
    const top = list[0];
    const diag = $("diag").closest(".panel");
    diag.classList.toggle("warn", !!top && top[0] === "warn");
    diag.classList.toggle("crit", !!top && top[0] === "crit");
    $("alert").className = "alert mono" + (top ? ` show ${top[0]}` : "");
    if (top) $("alert-text").textContent = top[1];
    $("status-line").textContent = top ? top[1] : "ALL SYSTEMS NOMINAL";
    $("status-line").className = top ? (top[0] === "crit" ? "bad" : "warn-t") : "";
    const key = top ? top[1].split(" //")[0] : "";
    if (key && key !== alertKey) logEvent(`ALERT <b>${key}</b>`, top[0] === "crit" ? "x" : "w");
    alertKey = key;
  }

  const fmtSecs = (n) => (n < 60 ? `${n}S` : `${Math.floor(n / 60)}M ${n % 60}S`);
  function setTasks(list) {
    taskList = list || [];
    const ul = $("tasks");
    $("task-count").textContent = taskList.filter((t) => t.status === "running").length;
    if (!taskList.length) { ul.innerHTML = `<li class="empty mono">NO BACKGROUND OPERATIONS</li>`; return; }
    ul.querySelector(".empty")?.remove();
    const seen = new Set();
    taskList.forEach((t) => {
      seen.add(String(t.id));
      let li = ul.querySelector(`[data-id="${t.id}"]`);
      if (!li) {
        li = document.createElement("li");
        li.dataset.id = t.id;
        li.innerHTML = `<div class="t"></div><div class="s"></div>`;
        ul.appendChild(li);
        logEvent(`OPERATION <b>#${esc(t.id)}</b> ${esc(String(t.title).toUpperCase().slice(0, 40))}`);
      }
      li.className = `task ${t.status}`;
      li.title = t.title;
      li.querySelector(".t").textContent = `#${t.id} ${t.title}`;
      li.querySelector(".s").textContent = t.status === "running" ? `RUNNING // ${fmtSecs(t.seconds)}` : String(t.status).toUpperCase();
    });
    [...ul.children].forEach((li) => { if (!seen.has(li.dataset.id)) li.remove(); });
  }

  const JOB_STATE = { running: "IN PROGRESS", review: "AWAITING REVIEW", done: "COMPLETE", failed: "FAILED", cancelled: "CANCELLED" };
  let jobKeys = new Set();
  function setJobs(list) {
    list = list || [];
    const ul = $("jobs");
    $("job-count").textContent = list.filter((j) => j.running).length;
    if (!list.length) { ul.innerHTML = `<li class="empty mono">NO ACTIVE MISSIONS</li>`; jobKeys = new Set(); return; }
    ul.innerHTML = "";
    list.forEach((j) => {
      if (!jobKeys.has(j.id)) logEvent(`MISSION <b>#${esc(j.id)}</b> ${esc(String(j.title).toUpperCase().slice(0, 40))}`);
      const li = document.createElement("li");
      li.className = `job ${j.status}`;
      const head = document.createElement("div");
      head.className = "t";
      head.innerHTML = `<span></span><i></i>`;
      head.querySelector("span").textContent = `#${j.id} ${j.title}`;
      head.querySelector("i").textContent = JOB_STATE[j.status] || String(j.status).toUpperCase();
      const steps = document.createElement("ol");
      (j.steps || []).forEach((s) => {
        const row = document.createElement("li");
        row.className = s.status;
        row.innerHTML = `<b></b><span></span><em></em>`;
        row.querySelector("b").textContent = String(s.agent).toUpperCase();
        row.querySelector("span").textContent = s.label;
        row.querySelector("em").textContent = s.progress || "";
        steps.appendChild(row);
      });
      li.append(head, steps);
      ul.appendChild(li);
    });
    jobKeys = new Set(list.map((j) => j.id));
  }

  const openReviews = new Set();
  const KIND = { email: "EMAIL DRAFT", call: "CALL SCRIPT", publish: "PUBLISH SITE", action: "LAPTOP ACTION" };
  function setReviews(list) {
    list = list || [];
    const ul = $("reviews");
    $("review-count").textContent = list.length;
    ul.closest(".panel").classList.toggle("warn", list.length > 0);
    if (!list.length) { ul.innerHTML = `<li class="empty mono">NOTHING TO REVIEW</li>`; return; }
    ul.innerHTML = "";
    list.forEach((r) => {
      const li = document.createElement("li");
      li.className = "rev" + (openReviews.has(r.id) ? " open" : "");
      li.innerHTML = `<div class="k"></div><div class="t"></div><div class="b"></div>
        <div class="acts"><button class="approve">APPROVE</button><button class="reject">REJECT</button><button class="more">READ</button></div>`;
      li.querySelector(".k").textContent = `#${r.id} // ${KIND[r.kind] || String(r.kind).toUpperCase()}${r.to ? " // " + r.to : ""}`;
      li.querySelector(".t").textContent = r.title;
      li.querySelector(".b").textContent = r.body;
      const decide = (d) => { li.style.opacity = 0.4; if (api) api.review(r.id, d); };
      li.querySelector(".approve").onclick = () => decide("approve");
      li.querySelector(".reject").onclick = () => decide("reject");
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
    $("facts").textContent = facts.length;
    if (!facts.length) { ul.innerHTML = `<li class="empty mono">MEMORY BANK EMPTY</li>`; memoryKeys = new Set(); return; }
    const before = memoryKeys;
    memoryKeys = new Set(facts.map((f) => f.text));
    ul.innerHTML = "";
    facts.slice().reverse().forEach((f, i) => {
      const li = document.createElement("li");
      li.textContent = f.text;
      li.title = f.added ? `Stored ${f.added}` : "";
      if (before && !before.has(f.text)) { li.classList.add("fresh"); logEvent("MEMORY <b>FACT STORED</b>"); }
      else li.style.animationDelay = `${Math.min(i, 12) * 0.05}s`;
      ul.appendChild(li);
    });
  }

  const started = Date.now();
  let lastSecond = -1;
  const pad = (n) => String(n).padStart(2, "0");
  function tickClock() {
    const now = new Date();
    $("hundredths").textContent = "." + pad(Math.floor(now.getMilliseconds() / 10));
    if (now.getSeconds() === lastSecond) return;
    lastSecond = now.getSeconds();
    $("clock").textContent = now.toLocaleTimeString("en-GB", { hour12: false });
    $("date").textContent = now.toLocaleDateString("en-GB").replace(/\//g, ".");
    $("day").textContent = now.toLocaleDateString("en-GB", { weekday: "long" }).toUpperCase();
    const up = Math.floor((Date.now() - started) / 1000);
    $("uptime").textContent = `${pad(Math.floor(up / 3600))}:${pad(Math.floor(up / 60) % 60)}:${pad(up % 60)}`;
  }

  // time from a command to Jarvis's first answer
  let sentAt = 0;
  function answered() {
    if (!sentAt) return;
    $("latency").textContent = `${Math.round(performance.now() - sentAt)} MS`;
    sentAt = 0;
  }

  // ------------------------------------------------------------------ wiring
  const handlers = {
    state: (p) => (typeof p === "string" ? setState(p) : setState(p.state, p.sub)),
    user: (p) => { sentAt = performance.now(); addUser(p.text, p.via); logEvent(`INPUT <b>${p.via === "voice" ? "VOICE" : "TEXT"}</b>`); },
    thinking: (p) => thinking(p !== false),
    step: (p) => { step(p.label, p.status); if (p.status !== "ok") logEvent(`${p.status === "fail" ? "FAILED" : "EXEC"} <b>${esc(String(p.label).toUpperCase().slice(0, 40))}</b>`, p.status === "fail" ? "x" : ""); },
    reply: (p) => { answered(); reply(p.text, p.interim); },
    status: setStatus,
    tasks: setTasks,
    memory: setMemory,
    jobs: setJobs,
    reviews: setReviews,
    boot: (lines) => { boot(lines); logEvent("SYSTEM <b>BOOT SEQUENCE COMPLETE</b>"); },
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

  setTimeout(() => document.body.classList.remove("booting"), 1600);
  fit();
  requestAnimationFrame(frame);

  // ------------------------------------------------------------------ demo (plain browser only)
  function demoSend(text) {
    handlers.user({ text, via: "typed" });
    setState("thinking"); thinking(true);
    demoTimers.push(setTimeout(() => handlers.step({ label: "Analysing request", status: "ok" }), 700));
    demoTimers.push(setTimeout(() => { setState("speaking"); handlers.reply({ text: `Acknowledged: ${text}. In the live system I would carry that out now.` }); }, 1300));
    demoTimers.push(setTimeout(() => setState("idle"), 4200));
  }

  function demo(snapshot) {
    demoRan = true;
    const at = (ms, fn) => (snapshot ? fn() : demoTimers.push(setTimeout(fn, ms)));
    setStatus({ online: true, model: "Cloud AI", locked: false, cpu: 42, ram: 74, battery: { percent: 81, plugged: true }, cmds: 3, user: "Sarthak" });
    setMemory([
      { text: "Sister is Priya", added: "2026-12-02" },
      { text: "Portfolio project lives in Desktop/portfolio", added: "2026-12-05" },
      { text: "Prefers short spoken answers", added: "2026-12-08" },
      { text: "Exams start on 18 December", added: "2026-12-10" },
    ]);
    setStatus({ locked: true });
    handlers.boot([["Core systems", "Online", 0], ["Voice recognition", "Active", 0], ["Language model", "Cloud + local", 0], ["Mail monitor", "Armed", 0], ["Security", "Locked", 1]]);
    if (!snapshot) {
      setState("locked");
      at(900, () => reply("Jarvis is locked. Please say the password, or type it below."));
      at(2400, () => { handlers.user({ text: "(hidden while Jarvis is locked)", via: "voice" }); setState("thinking"); });
      at(2900, () => { setStatus({ locked: false }); setState("speaking"); handlers.reply({ text: "Password accepted. Welcome back, Sarthak." }); });
    } else {
      setStatus({ locked: false });
      reply("Password accepted. Welcome back, Sarthak.");
    }
    at(3600, () => { setState("listening"); mic = 0.6; });
    at(4600, () => { mic = 0; handlers.user({ text: "open my portfolio in VS Code and find bugs", via: "voice" }); });
    at(4800, () => { setState("thinking"); thinking(true); setStatus({ cpu: 88 }); });
    at(5200, () => handlers.step({ label: "Opening folder portfolio", status: "ok" }));
    at(5800, () => handlers.step({ label: "Opening VS Code", status: "ok" }));
    at(6400, () => handlers.step({ label: "Reviewing code app.js, contact.js", status: snapshot ? "ok" : "run" }));
    at(8200, () => {
      setState("speaking");
      setStatus({ cpu: 46 });
      handlers.reply({ text: "Two issues found in your portfolio, sir:\n- The contact form never checks for an empty email, so blank messages get sent.\n- menu.js runs before the page loads, so the mobile menu button does nothing.\nShall I patch both?" });
    });
    at(8300, () => setTasks([
      { id: 4, title: "Accessibility sweep of the portfolio", status: "running", seconds: 42 },
      { id: 3, title: "Summarize today's mail", status: "done", seconds: 18 },
      { id: 2, title: "Back up Documents to D:", status: "running", seconds: 130 },
    ]));
    at(8600, () => setJobs([{ id: 1, title: "Websites for Goa hotels", status: "running", running: true, steps: [
      { agent: "Scout", label: "Find hotels in Goa without a website", status: "done", progress: "" },
      { agent: "Dev", label: "Build a website for each place", status: "running", progress: "6/9" },
      { agent: "Scribe", label: "Write the report", status: "waiting", progress: "" },
    ] }]));
    at(9000, () => setReviews([
      { id: 1, job: 1, kind: "email", title: "Email Casa Anjuna Guest House", to: "stay@casaanjuna.in", body: "Hi,\n\nI noticed you don't have a website yet, so I made you a free sample one..." },
    ]));
    at(13000, () => setState("idle"));
  }

  if (STILL) {
    document.body.classList.add("still");
    document.body.classList.remove("booting");
    demo(true);
    finishAll();
    const shot = params.get("snapshot") || "speaking";
    if (shot === "locked") {
      feed.innerHTML = "";
      setStatus({ locked: true });
      boot([["Core systems", "Online", 0], ["Voice recognition", "Active", 0], ["Security", "Locked", 1]]);
      reply("Jarvis is locked. Please say the password, or type it below.");
      finishAll();
      $("input").value = "hunter22";
    }
    if (shot === "alert") { setStatus({ cpu: 93, battery: { percent: 19, plugged: false } }); }
    setState(shot === "alert" ? "thinking" : shot);
    mic = 0.6;
  } else {
    setState("idle");
    setTimeout(() => { if (!api && !window.pywebview) demo(false); }, 1500);
  }
})();
