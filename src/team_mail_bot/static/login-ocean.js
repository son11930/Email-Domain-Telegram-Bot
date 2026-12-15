(() => {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia('(pointer: fine)').matches;
  const OCEAN_SCALE = 0.40;
  const FRAME_INTERVAL_MS = 1000 / 24;
  const IDLE_TIMEOUT_MS = 15000;
  const ICONS = {
    moon: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>',
    sun: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>'
  };

  const OCEAN_VS = `
    attribute vec2 a_pos;
    varying vec2 v_uv;
    void main() { v_uv = a_pos * 0.5 + 0.5; gl_Position = vec4(a_pos, 0.0, 1.0); }
  `;
  const OCEAN_FS = `
    precision mediump float;
    varying vec2 v_uv;
    uniform float u_time;
    uniform vec2 u_res;
    uniform vec2 u_mouse;
    uniform float u_dark;
    uniform vec3 u_pulse;
    uniform float u_error;

    float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
    float noise(vec2 p) {
      vec2 i = floor(p); vec2 f = fract(p);
      vec2 u = f * f * (3.0 - 2.0 * f);
      return mix(mix(hash(i), hash(i + vec2(1.0, 0.0)), u.x),
                 mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x), u.y);
    }
    float fbm(vec2 p) {
      float v = 0.0; float a = 0.5;
      mat2 rot = mat2(0.8, 0.6, -0.6, 0.8);
      for (int i = 0; i < 2; i++) { v += a * noise(p); p = rot * p * 2.05; a *= 0.5; }
      return v;
    }

    void main() {
      vec2 uv = v_uv;
      float aspect = u_res.x / max(u_res.y, 1.0);
      vec2 p = vec2((uv.x - 0.5) * aspect, uv.y - 0.5);
      vec2 m = vec2((u_mouse.x - 0.5) * aspect, (1.0 - u_mouse.y) - 0.5);
      float distM = length(p - m);
      float bend = exp(-distM * 2.2) * 0.16;

      float surfaceY = 0.88 + sin(uv.x * 6.5 + u_time * 1.4) * 0.016 + sin(uv.x * 12.0 - u_time * 2.0) * 0.007;
      float aboveSurface = smoothstep(surfaceY - 0.025, surfaceY + 0.04, uv.y);

      float dMix = clamp(u_dark * 0.85, 0.0, 1.0);
      vec3 topCol = mix(vec3(0.486, 0.831, 0.918), vec3(0.035, 0.150, 0.270), dMix);
      vec3 midCol = mix(vec3(0.133, 0.510, 0.682), vec3(0.024, 0.095, 0.175), dMix);
      vec3 botCol = mix(vec3(0.043, 0.192, 0.314), vec3(0.010, 0.035, 0.080), dMix);
      vec3 col = uv.y > 0.5 ? mix(midCol, topCol, (uv.y - 0.5) * 2.0) : mix(botCol, midCol, uv.y * 2.0);

      float rayCoord = (uv.x - 0.25) * aspect + (uv.y - 1.0) * (0.3 + bend * (m.x - p.x));
      float rays = pow(clamp(fbm(vec2(rayCoord * 3.4 + u_time * 0.08, uv.y * 0.8)) * 1.15, 0.0, 1.0), 2.1);
      float rayFade = smoothstep(0.0, 0.95, uv.y) * (1.0 - 0.6 * dMix);
      col += mix(vec3(0.85, 0.98, 1.0), vec3(0.37, 0.92, 0.83), dMix) * rays * rayFade * 0.38;

      float cVal = fbm(vec2(p.x * 4.4 + u_time * 0.20, p.y * 4.4 - u_time * 0.16));
      float caustic = smoothstep(0.55, 0.88, cVal);
      col += vec3(0.42, 0.95, 0.92) * caustic * 0.16 * (1.0 - 0.45 * dMix) * smoothstep(0.05, 0.88, uv.y);
      col += vec3(0.37, 0.92, 0.83) * exp(-distM * 3.5) * 0.12;

      float pulseAge = u_time - u_pulse.z;
      if (pulseAge > 0.0 && pulseAge < 2.2) {
        vec2 pc = vec2((u_pulse.x - 0.5) * aspect, (1.0 - u_pulse.y) - 0.5);
        float ring = exp(-abs(length(p - pc) - pulseAge * 0.55) * 30.0) * (1.0 - pulseAge / 2.2);
        col += vec3(0.4, 0.95, 0.92) * ring * 0.55;
      }

      float meniscus = exp(-abs(uv.y - surfaceY) * 42.0);
      col += vec3(0.85, 0.98, 1.0) * meniscus * 0.48;
      col = mix(col, mix(vec3(0.68, 0.92, 0.98), vec3(0.04, 0.12, 0.22), u_dark), aboveSurface * 0.45);
      col = mix(col, vec3(0.65, 0.1, 0.25), u_error * 0.28);
      gl_FragColor = vec4(col, 1.0);
    }
  `;

  const state = {
    mouseX: 0.5, mouseY: 0.5, targetMouseX: 0.5, targetMouseY: 0.5,
    tiltX: 0, tiltY: 0, shiftX: 0, shiftY: 0,
    dark: 0, targetDark: 0, pulseX: 0.5, pulseY: 0.5, pulseTime: -10, time: 0,
    errorGlow: document.body.dataset.hasError === 'true' ? 1.0 : 0
  };
  let wakeOcean = () => {};

  function initThemeToggle() {
    const themeBtn = document.getElementById('theme-toggle');
    const applyTheme = (isDark) => {
      document.documentElement.classList.toggle('dark', isDark);
      state.targetDark = isDark ? 1 : 0;
      if (reducedMotion) state.dark = state.targetDark;
      if (themeBtn) {
        themeBtn.innerHTML = isDark ? ICONS.sun : ICONS.moon;
        themeBtn.setAttribute('aria-pressed', String(isDark));
      }
      try { localStorage.setItem('nethinat-demo-theme', isDark ? 'dark' : 'light'); } catch (_) {}
      wakeOcean(true);
    };

    let initialDark = false;
    try { initialDark = localStorage.getItem('nethinat-demo-theme') === 'dark'; } catch (_) {}
    state.dark = initialDark ? 1 : 0;
    applyTheme(initialDark);
    if (!themeBtn) return;

    themeBtn.addEventListener('click', (e) => {
      const nextDark = !document.documentElement.classList.contains('dark');
      if (!document.startViewTransition || reducedMotion) { applyTheme(nextDark); return; }
      const r = themeBtn.getBoundingClientRect();
      const x = e.clientX || r.left + r.width / 2;
      const y = e.clientY || r.top + r.height / 2;
      const endRadius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
      const transition = document.startViewTransition(() => applyTheme(nextDark));
      transition.ready.then(() => {
        document.documentElement.animate(
          { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${endRadius}px at ${x}px ${y}px)`] },
          { duration: 520, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', pseudoElement: '::view-transition-new(root)' }
        );
      }).catch(() => {});
    });
  }

  function initWebGL(oceanCanvas) {
    const gl = oceanCanvas.getContext('webgl', {
      antialias: false, alpha: false, depth: false, stencil: false, powerPreference: 'low-power'
    });
    if (!gl) return null;
    const compile = (type, src) => {
      const s = gl.createShader(type);
      if (!s) return null;
      gl.shaderSource(s, src);
      gl.compileShader(s);
      return gl.getShaderParameter(s, gl.COMPILE_STATUS) ? s : null;
    };
    const vs = compile(gl.VERTEX_SHADER, OCEAN_VS);
    const fs = compile(gl.FRAGMENT_SHADER, OCEAN_FS);
    const program = vs && fs ? gl.createProgram() : null;
    if (!program) return null;
    gl.attachShader(program, vs);
    gl.attachShader(program, fs);
    gl.linkProgram(program);
    const loc = gl.getProgramParameter(program, gl.LINK_STATUS) ? gl.getAttribLocation(program, 'a_pos') : -1;
    if (loc < 0) return null;
    gl.useProgram(program);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    return {
      gl,
      uniforms: {
        time: gl.getUniformLocation(program, 'u_time'),
        res: gl.getUniformLocation(program, 'u_res'),
        mouse: gl.getUniformLocation(program, 'u_mouse'),
        dark: gl.getUniformLocation(program, 'u_dark'),
        pulse: gl.getUniformLocation(program, 'u_pulse'),
        error: gl.getUniformLocation(program, 'u_error')
      }
    };
  }

  function drawFishBody(ctx, kind, wag) {
    if (kind === 'dolphin') {
      ctx.globalAlpha = 0.75;
      ctx.fillStyle = '#38bdf8';
      ctx.beginPath();
      ctx.moveTo(-42, 4); ctx.quadraticCurveTo(-8, -18, 36, -4); ctx.quadraticCurveTo(46, 2, 34, 8); ctx.quadraticCurveTo(-2, 10, -42, 4);
      ctx.fill();
      ctx.fillStyle = '#0284c7';
      ctx.beginPath(); ctx.moveTo(-4, -9); ctx.quadraticCurveTo(4, -24, 12, -8); ctx.fill();
      ctx.save(); ctx.translate(-40, 4); ctx.rotate(wag);
      ctx.fillStyle = '#0ea5e9';
      ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-14, -10); ctx.lineTo(-10, 0); ctx.lineTo(-14, 10); ctx.closePath(); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#082f49';
      ctx.beginPath(); ctx.arc(26, -1, 2, 0, Math.PI * 2); ctx.fill();
      return;
    }
    const p = kind === 'clown'
      ? { a: 0.88, tail: '#fb923c', body: '#fb923c', rx: 18, ry: 11, ex: 12, ey: -2, stripes: true }
      : kind === 'butterfly'
        ? { a: 0.86, tail: '#facc15', body: '#fde047', rx: 16, ry: 13, ex: 10, ey: -3, stripes: false }
        : { a: 0.85, tail: '#fde047', body: '#2563eb', rx: 18, ry: 11, ex: 11, ey: -2, stripes: false };
    ctx.globalAlpha = p.a;
    ctx.save(); ctx.translate(-16, 0); ctx.rotate(wag * 1.35);
    ctx.fillStyle = p.tail;
    ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-11, -9); ctx.lineTo(-11, 9); ctx.closePath(); ctx.fill();
    ctx.restore();
    ctx.fillStyle = p.body;
    ctx.beginPath(); ctx.ellipse(0, 0, p.rx, p.ry, 0, 0, Math.PI * 2); ctx.fill();
    if (p.stripes) {
      ctx.fillStyle = 'rgba(255,255,255,0.92)';
      ctx.fillRect(-5, -10, 4, 20); ctx.fillRect(6, -9, 3.5, 18);
    }
    ctx.fillStyle = '#0f172a';
    ctx.beginPath(); ctx.arc(p.ex, p.ey, 1.8, 0, Math.PI * 2); ctx.fill();
  }

  function drawFish(ctx, f, t, h) {
    const dir = f.vx >= 0 ? 1 : -1;
    const yy = f.y * h + Math.sin(t * 1.4 + f.phase) * 12;
    const wag = Math.sin(t * 6.5 + f.phase) * 0.14;
    ctx.save();
    ctx.translate(f.x, yy);
    ctx.scale(dir * f.scale, f.scale);
    ctx.rotate(Math.cos(t * 1.4 + f.phase) * 0.04);
    drawFishBody(ctx, f.kind, wag);
    ctx.restore();
  }

  function updateCardTilt(card) {
    if (!finePointer || reducedMotion || !card) return;
    const targetTiltY = (state.mouseX - 0.5) * 12;
    const targetTiltX = (0.5 - state.mouseY) * 8;
    const targetShiftX = (state.mouseX - 0.5) * 14;
    const targetShiftY = (state.mouseY - 0.5) * 8;
    const dTiltX = targetTiltX - state.tiltX;
    const dTiltY = targetTiltY - state.tiltY;
    if (Math.abs(dTiltX) < 0.02 && Math.abs(dTiltY) < 0.02) return;
    state.tiltX += dTiltX * 0.16;
    state.tiltY += dTiltY * 0.16;
    state.shiftX += (targetShiftX - state.shiftX) * 0.16;
    state.shiftY += (targetShiftY - state.shiftY) * 0.16;
    card.style.transform = `translate3d(${state.shiftX.toFixed(2)}px, ${state.shiftY.toFixed(2)}px, 0) rotateX(${state.tiltX.toFixed(2)}deg) rotateY(${state.tiltY.toFixed(2)}deg)`;
  }

  function initLoginForm(card) {
    const emailInput = document.getElementById('email');
    const pwInput = document.getElementById('password');
    const togglePw = document.getElementById('toggle-pw');
    const errorMsg = document.getElementById('error-msg');
    const form = document.getElementById('pane-signin');

    document.querySelectorAll('.field input').forEach((input) => {
      input.addEventListener('focus', () => { if (card) card.classList.add('has-focus'); wakeOcean(); });
      input.addEventListener('blur', () => { if (card) card.classList.remove('has-focus'); });
    });

    if (togglePw && pwInput) {
      togglePw.addEventListener('click', () => {
        const show = pwInput.type === 'password';
        pwInput.type = show ? 'text' : 'password';
        togglePw.textContent = show ? 'ซ่อน' : 'แสดง';
      });
    }

    if (form && emailInput && pwInput) {
      form.addEventListener('submit', (e) => {
        if (emailInput.value.trim() && pwInput.value.trim()) return;
        e.preventDefault();
        document.body.classList.remove('is-error');
        void document.body.offsetWidth;
        document.body.classList.add('is-error');
        state.errorGlow = 1.0;
        if (errorMsg) errorMsg.textContent = 'กรุณากรอกอีเมลและรหัสผ่านให้ครบถ้วน';
        wakeOcean(true);
        setTimeout(() => {
          document.body.classList.remove('is-error');
          if (reducedMotion) { state.errorGlow = 0; wakeOcean(true); }
        }, 1100);
      });
    }
  }

  function createLoginFx(fxCtx) {
    const isMobile = () => window.innerWidth < 768;
    const fishes = [
      { x: 120, y: 0.18, vx: 0.65, scale: 0.95, kind: 'dolphin', phase: 0.0 },
      { x: -60, y: 0.30, vx: 0.52, scale: 0.85, kind: 'clown', phase: 1.2 },
      { x: 920, y: 0.72, vx: -0.50, scale: 0.88, kind: 'butterfly', phase: 2.5 },
      { x: 300, y: 0.82, vx: 0.58, scale: 0.82, kind: 'tang', phase: 0.9 }
    ];
    const hues = ['103, 232, 249', '94, 234, 212', '253, 230, 138', '249, 168, 212'];
    const particles = [];
    const spawn = (x, y, opts = {}) => particles.push({
      x, y, vx: opts.vx ?? (Math.random() - 0.5) * 0.5, vy: opts.vy ?? -(0.4 + Math.random() * 1.1),
      r: opts.r ?? (1.5 + Math.random() * 3.2), alpha: opts.alpha ?? (0.4 + Math.random() * 0.45),
      life: 0, maxLife: opts.maxLife ?? (120 + Math.random() * 150),
      type: opts.type ?? (Math.random() > 0.45 ? 'bubble' : 'plankton'),
      hue: hues[Math.floor(Math.random() * hues.length)]
    });
    for (let i = 0; i < (isMobile() ? 10 : 18); i++) {
      spawn(Math.random() * window.innerWidth, Math.random() * window.innerHeight, { maxLife: 240 + Math.random() * 240 });
    }

    const draw = (dt) => {
      if (!fxCtx) return;
      const w = window.innerWidth;
      const h = window.innerHeight;
      fxCtx.clearRect(0, 0, w, h);
      if (reducedMotion) return;
      for (const f of (isMobile() ? fishes.slice(0, 2) : fishes)) {
        f.x += f.vx * (dt * 60);
        if (f.vx > 0 && f.x > w + 90) f.x = -90;
        if (f.vx < 0 && f.x < -90) f.x = w + 90;
        drawFish(fxCtx, f, state.time, h);
      }
      if (particles.length < (isMobile() ? 12 : 22) && Math.random() < 0.28) spawn(Math.random() * w, h + 10);
      const step = dt * 60;
      for (let i = particles.length - 1; i >= 0; i--) {
        const pt = particles[i];
        pt.life += step;
        pt.x += (pt.vx + Math.sin(state.time * 2 + i) * 0.16) * step;
        pt.y += pt.vy * step;
        const a = pt.alpha * Math.min(1, pt.life / 18) * Math.max(0, 1 - pt.life / pt.maxLife);
        fxCtx.beginPath();
        fxCtx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
        if (pt.type === 'bubble') {
          fxCtx.strokeStyle = `rgba(255, 255, 255, ${a * 0.85})`;
          fxCtx.lineWidth = 1.1;
          fxCtx.stroke();
        } else {
          fxCtx.fillStyle = `rgba(${pt.hue}, ${a})`;
          fxCtx.fill();
        }
        if (pt.life >= pt.maxLife || pt.y < -30) { particles[i] = particles[particles.length - 1]; particles.pop(); }
      }
    };
    return { draw, spawn };
  }

  function createLoginLoop(oceanCanvas, webgl, fx, card) {
    let rafId = 0;
    let lastTime = performance.now();
    let lastFrameMs = 0;
    let lastActivityMs = performance.now();

    const renderFrame = (dt) => {
      if (!reducedMotion) state.time += dt;
      state.mouseX += (state.targetMouseX - state.mouseX) * 0.16;
      state.mouseY += (state.targetMouseY - state.mouseY) * 0.16;
      state.dark += (state.targetDark - state.dark) * (reducedMotion ? 1 : 0.18);
      state.errorGlow += (0 - state.errorGlow) * 0.05;
      updateCardTilt(card);
      if (webgl) {
        const { gl, uniforms } = webgl;
        gl.uniform1f(uniforms.time, state.time);
        gl.uniform2f(uniforms.res, oceanCanvas.width, oceanCanvas.height);
        gl.uniform2f(uniforms.mouse, state.mouseX, state.mouseY);
        gl.uniform1f(uniforms.dark, state.dark);
        gl.uniform3f(uniforms.pulse, state.pulseX, state.pulseY, state.pulseTime);
        gl.uniform1f(uniforms.error, state.errorGlow);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      }
      fx.draw(dt);
    };

    const stopLoop = () => { if (rafId) { cancelAnimationFrame(rafId); rafId = 0; } };
    const tick = (now) => {
      rafId = 0;
      if (document.hidden || reducedMotion) return;
      if (now - lastFrameMs < FRAME_INTERVAL_MS) { rafId = requestAnimationFrame(tick); return; }
      const dt = Math.max(0, Math.min((now - lastTime) / 1000, 0.08));
      lastTime = now;
      lastFrameMs = now;
      renderFrame(dt);
      const settled = Math.abs(state.targetDark - state.dark) < 0.01 && state.errorGlow < 0.02;
      if (now - lastActivityMs > IDLE_TIMEOUT_MS && settled) return;
      rafId = requestAnimationFrame(tick);
    };
    const wake = (forceSingle = false) => {
      lastActivityMs = performance.now();
      if (document.hidden) return;
      if (reducedMotion) { if (forceSingle) renderFrame(0); return; }
      if (!rafId) { lastTime = performance.now(); lastFrameMs = 0; rafId = requestAnimationFrame(tick); }
    };
    return { renderFrame, stopLoop, wake };
  }

  function bindLoginEvents(oceanCanvas, card, fx, loop, getCardRect) {
    oceanCanvas.addEventListener('webglcontextlost', (e) => {
      e.preventDefault();
      loop.stopLoop();
      oceanCanvas.style.display = 'none';
    });
    window.addEventListener('pointermove', (e) => {
      state.targetMouseX = e.clientX / Math.max(window.innerWidth, 1);
      state.targetMouseY = e.clientY / Math.max(window.innerHeight, 1);
      const rect = getCardRect();
      if (card && rect) {
        card.style.setProperty('--gx', `${e.clientX - rect.left}px`);
        card.style.setProperty('--gy', `${e.clientY - rect.top}px`);
      }
      loop.wake();
    }, { passive: true });
    document.documentElement.addEventListener('pointerleave', () => {
      state.targetMouseX = 0.5;
      state.targetMouseY = 0.5;
      loop.wake();
    }, { passive: true });
    window.addEventListener('pointerdown', (e) => {
      loop.wake();
      if (reducedMotion || (e.target instanceof Element && e.target.closest('.login-card, .top-actions'))) return;
      state.pulseX = e.clientX / Math.max(window.innerWidth, 1);
      state.pulseY = e.clientY / Math.max(window.innerHeight, 1);
      state.pulseTime = state.time;
      for (let i = 0; i < 8; i++) {
        fx.spawn(e.clientX + (Math.random() - 0.5) * 16, e.clientY, {
          type: 'bubble', vx: (Math.random() - 0.5) * 1.4, vy: -(1.2 + Math.random() * 2.0),
          r: 1.8 + Math.random() * 3.5, maxLife: 80 + Math.random() * 45
        });
      }
    }, { passive: true });
    for (const evt of ['keydown', 'touchstart', 'focus']) {
      window.addEventListener(evt, () => loop.wake(), { passive: true });
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) loop.stopLoop();
      else loop.wake(true);
    });
  }

  function initLoginOcean() {
    const oceanCanvas = document.getElementById('ocean-canvas');
    const fxCanvas = document.getElementById('fx-canvas');
    const card = document.getElementById('login-card');
    initLoginForm(card);
    if (!oceanCanvas || !fxCanvas) return;

    const fxCtx = fxCanvas.getContext('2d');
    const webgl = initWebGL(oceanCanvas);
    const fx = createLoginFx(fxCtx);
    const loop = createLoginLoop(oceanCanvas, webgl, fx, card);
    wakeOcean = loop.wake;

    let cardRect = null;
    const resize = () => {
      const w = Math.max(1, window.innerWidth);
      const h = Math.max(1, window.innerHeight);
      oceanCanvas.width = Math.max(1, Math.round(w * OCEAN_SCALE));
      oceanCanvas.height = Math.max(1, Math.round(h * OCEAN_SCALE));
      fxCanvas.width = Math.round(w);
      fxCanvas.height = Math.round(h);
      if (fxCtx) fxCtx.setTransform(1, 0, 0, 1, 0, 0);
      if (webgl) webgl.gl.viewport(0, 0, oceanCanvas.width, oceanCanvas.height);
      cardRect = card ? card.getBoundingClientRect() : null;
      loop.renderFrame(0);
      loop.wake(false);
    };

    window.addEventListener('resize', resize, { passive: true });
    bindLoginEvents(oceanCanvas, card, fx, loop, () => cardRect);
    resize();
  }

  initThemeToggle();
  initLoginOcean();
})();
