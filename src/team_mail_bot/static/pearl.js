(() => {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const OCEAN_SCALE = 0.35;
  const FRAME_INTERVAL_MS = 1000 / 24;
  const IDLE_TIMEOUT_MS = 12000;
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
      float bend = exp(-length(p - m) * 2.2) * 0.14;

      float surfaceY = 0.90 + sin(uv.x * 6.5 + u_time * 1.3) * 0.014 + sin(uv.x * 12.0 - u_time * 1.9) * 0.006;
      float aboveSurface = smoothstep(surfaceY - 0.025, surfaceY + 0.04, uv.y);

      float dMix = clamp(u_dark * 0.85, 0.0, 1.0);
      vec3 topCol = mix(vec3(0.486, 0.831, 0.918), vec3(0.035, 0.150, 0.270), dMix);
      vec3 midCol = mix(vec3(0.133, 0.510, 0.682), vec3(0.024, 0.095, 0.175), dMix);
      vec3 botCol = mix(vec3(0.043, 0.192, 0.314), vec3(0.010, 0.035, 0.080), dMix);
      vec3 col = uv.y > 0.5 ? mix(midCol, topCol, (uv.y - 0.5) * 2.0) : mix(botCol, midCol, uv.y * 2.0);

      float rayCoord = (uv.x - 0.25) * aspect + (uv.y - 1.0) * (0.3 + bend * (m.x - p.x));
      float rays = pow(clamp(fbm(vec2(rayCoord * 3.4 + u_time * 0.08, uv.y * 0.8)) * 1.15, 0.0, 1.0), 2.1);
      float rayFade = smoothstep(0.0, 0.95, uv.y) * (1.0 - 0.6 * dMix);
      col += mix(vec3(0.85, 0.98, 1.0), vec3(0.37, 0.92, 0.83), dMix) * rays * rayFade * 0.34;

      float cVal = fbm(vec2(p.x * 4.4 + u_time * 0.18, p.y * 4.4 - u_time * 0.14));
      float caustic = smoothstep(0.55, 0.88, cVal);
      col += vec3(0.42, 0.95, 0.92) * caustic * 0.14 * (1.0 - 0.45 * dMix) * smoothstep(0.05, 0.88, uv.y);

      float meniscus = exp(-abs(uv.y - surfaceY) * 42.0);
      col += vec3(0.85, 0.98, 1.0) * meniscus * 0.40;
      col = mix(col, mix(vec3(0.68, 0.92, 0.98), vec3(0.04, 0.12, 0.22), u_dark), aboveSurface * 0.40);
      gl_FragColor = vec4(col, 1.0);
    }
  `;

  const oceanState = {
    mouseX: 0.5, mouseY: 0.5, targetMouseX: 0.5, targetMouseY: 0.5,
    dark: 0, targetDark: 0, time: 0
  };
  let wakeOcean = () => {};

  function initThemeToggle() {
    const themeBtn = document.getElementById('theme-toggle');
    const applyTheme = (isDark) => {
      document.documentElement.classList.toggle('dark', isDark);
      oceanState.targetDark = isDark ? 1 : 0;
      if (reducedMotion) oceanState.dark = oceanState.targetDark;
      if (themeBtn) {
        themeBtn.innerHTML = isDark ? ICONS.sun : ICONS.moon;
        themeBtn.setAttribute('aria-pressed', String(isDark));
      }
      try { localStorage.setItem('nethinat-demo-theme', isDark ? 'dark' : 'light'); } catch (_) {}
      wakeOcean(true);
    };

    let initialDark = false;
    try { initialDark = localStorage.getItem('nethinat-demo-theme') === 'dark'; } catch (_) {}
    oceanState.dark = initialDark ? 1 : 0;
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
          { duration: 480, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', pseudoElement: '::view-transition-new(root)' }
        );
      }).catch(() => {});
    });
  }

  function initAdminControls() {
    const sidebar = document.getElementById('sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    const menuBtn = document.getElementById('menu-toggle');
    const setMenu = (open) => {
      if (sidebar) sidebar.classList.toggle('is-open', open);
      if (backdrop) backdrop.classList.toggle('is-open', open);
    };
    if (menuBtn && sidebar) menuBtn.addEventListener('click', () => setMenu(!sidebar.classList.contains('is-open')));
    if (backdrop) backdrop.addEventListener('click', () => setMenu(false));

    document.querySelectorAll('[data-table-filter]').forEach((input) => {
      const targetId = input.getAttribute('data-table-filter');
      const container = targetId ? document.getElementById(targetId) : input.closest('.card, section');
      if (!container) return;
      input.addEventListener('input', () => {
        const q = input.value.trim().toLowerCase();
        container.querySelectorAll('tbody tr').forEach((row) => {
          row.style.display = !q || row.textContent.toLowerCase().includes(q) ? '' : 'none';
        });
      });
    });

    document.querySelectorAll('[data-select-all]').forEach((master) => {
      master.addEventListener('change', () => {
        document.querySelectorAll('input[type="checkbox"][name="email_id"]').forEach((cb) => {
          cb.checked = master.checked;
        });
      });
    });

    document.querySelectorAll('[data-fill-user]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const input = document.getElementById('credit-user-id');
        if (!input) return;
        input.value = btn.getAttribute('data-fill-user') || '';
        input.focus();
        input.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'center' });
      });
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
        dark: gl.getUniformLocation(program, 'u_dark')
      }
    };
  }

  function drawFishBody(ctx, kind, wag) {
    if (kind === 'dolphin') {
      ctx.globalAlpha = 0.68;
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
      ? { a: 0.78, tail: '#fb923c', body: '#fb923c', rx: 18, ry: 11, ex: 12, ey: -2, stripes: true }
      : kind === 'butterfly'
        ? { a: 0.76, tail: '#facc15', body: '#fde047', rx: 16, ry: 13, ex: 10, ey: -3, stripes: false }
        : { a: 0.76, tail: '#fde047', body: '#2563eb', rx: 18, ry: 11, ex: 11, ey: -2, stripes: false };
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

  function createFxRenderer(fxCtx) {
    const isMobile = () => window.innerWidth < 768;
    const fishes = [
      { x: 120, y: 0.16, vx: 0.55, scale: 0.88, kind: 'dolphin', phase: 0.0 },
      { x: -60, y: 0.34, vx: 0.46, scale: 0.80, kind: 'clown', phase: 1.2 },
      { x: 920, y: 0.72, vx: -0.44, scale: 0.82, kind: 'butterfly', phase: 2.5 },
      { x: 300, y: 0.85, vx: 0.50, scale: 0.78, kind: 'tang', phase: 0.9 }
    ];
    const hues = ['103, 232, 249', '94, 234, 212', '253, 230, 138', '249, 168, 212'];
    const particles = [];
    const spawn = (x, y, maxLife) => particles.push({
      x, y, vx: (Math.random() - 0.5) * 0.45, vy: -(0.4 + Math.random() * 0.9),
      r: 1.5 + Math.random() * 3.0, alpha: 0.35 + Math.random() * 0.40, life: 0,
      maxLife: maxLife ?? (120 + Math.random() * 140),
      type: Math.random() > 0.45 ? 'bubble' : 'plankton',
      hue: hues[Math.floor(Math.random() * hues.length)]
    });
    for (let i = 0; i < (isMobile() ? 8 : 14); i++) {
      spawn(Math.random() * window.innerWidth, Math.random() * window.innerHeight, 240 + Math.random() * 240);
    }

    return (dt) => {
      if (!fxCtx) return;
      const w = window.innerWidth;
      const h = window.innerHeight;
      fxCtx.clearRect(0, 0, w, h);
      if (reducedMotion) return;
      for (const f of (isMobile() ? fishes.slice(0, 2) : fishes)) {
        f.x += f.vx * (dt * 60);
        if (f.vx > 0 && f.x > w + 90) f.x = -90;
        if (f.vx < 0 && f.x < -90) f.x = w + 90;
        drawFish(fxCtx, f, oceanState.time, h);
      }
      if (particles.length < (isMobile() ? 10 : 18) && Math.random() < 0.25) spawn(Math.random() * w, h + 10);
      const step = dt * 60;
      for (let i = particles.length - 1; i >= 0; i--) {
        const pt = particles[i];
        pt.life += step;
        pt.x += (pt.vx + Math.sin(oceanState.time * 2 + i) * 0.16) * step;
        pt.y += pt.vy * step;
        const a = pt.alpha * Math.min(1, pt.life / 18) * Math.max(0, 1 - pt.life / pt.maxLife);
        fxCtx.beginPath();
        fxCtx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
        if (pt.type === 'bubble') {
          fxCtx.strokeStyle = `rgba(255, 255, 255, ${a * 0.75})`;
          fxCtx.lineWidth = 1.1;
          fxCtx.stroke();
        } else {
          fxCtx.fillStyle = `rgba(${pt.hue}, ${a})`;
          fxCtx.fill();
        }
        if (pt.life >= pt.maxLife || pt.y < -30) { particles[i] = particles[particles.length - 1]; particles.pop(); }
      }
    };
  }

  function createOceanLoop(oceanCanvas, webgl, drawFx) {
    let rafId = 0;
    let lastTime = performance.now();
    let lastFrameMs = 0;
    let lastActivityMs = performance.now();

    const renderFrame = (dt) => {
      if (!reducedMotion) oceanState.time += dt;
      oceanState.mouseX += (oceanState.targetMouseX - oceanState.mouseX) * 0.14;
      oceanState.mouseY += (oceanState.targetMouseY - oceanState.mouseY) * 0.14;
      oceanState.dark += (oceanState.targetDark - oceanState.dark) * (reducedMotion ? 1 : 0.18);
      if (webgl) {
        const { gl, uniforms } = webgl;
        gl.uniform1f(uniforms.time, oceanState.time);
        gl.uniform2f(uniforms.res, oceanCanvas.width, oceanCanvas.height);
        gl.uniform2f(uniforms.mouse, oceanState.mouseX, oceanState.mouseY);
        gl.uniform1f(uniforms.dark, oceanState.dark);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      }
      drawFx(dt);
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
      if (now - lastActivityMs > IDLE_TIMEOUT_MS && Math.abs(oceanState.targetDark - oceanState.dark) < 0.01) return;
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

  function initOceanScene() {
    const oceanCanvas = document.getElementById('ocean-canvas');
    const fxCanvas = document.getElementById('fx-canvas');
    if (!oceanCanvas || !fxCanvas) return;
    const fxCtx = fxCanvas.getContext('2d');
    const webgl = initWebGL(oceanCanvas);
    const loop = createOceanLoop(oceanCanvas, webgl, createFxRenderer(fxCtx));
    wakeOcean = loop.wake;

    const resize = () => {
      const w = Math.max(1, window.innerWidth);
      const h = Math.max(1, window.innerHeight);
      oceanCanvas.width = Math.max(1, Math.round(w * OCEAN_SCALE));
      oceanCanvas.height = Math.max(1, Math.round(h * OCEAN_SCALE));
      fxCanvas.width = Math.round(w);
      fxCanvas.height = Math.round(h);
      if (fxCtx) fxCtx.setTransform(1, 0, 0, 1, 0, 0);
      if (webgl) webgl.gl.viewport(0, 0, oceanCanvas.width, oceanCanvas.height);
      loop.renderFrame(0);
      loop.wake(false);
    };

    oceanCanvas.addEventListener('webglcontextlost', (e) => {
      e.preventDefault();
      loop.stopLoop();
      oceanCanvas.style.display = 'none';
    });
    window.addEventListener('resize', resize, { passive: true });
    window.addEventListener('pointermove', (e) => {
      oceanState.targetMouseX = e.clientX / Math.max(window.innerWidth, 1);
      oceanState.targetMouseY = e.clientY / Math.max(window.innerHeight, 1);
      loop.wake();
    }, { passive: true });
    for (const evt of ['pointerdown', 'keydown', 'scroll', 'touchstart', 'focus']) {
      window.addEventListener(evt, () => loop.wake(), { passive: true });
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) loop.stopLoop();
      else loop.wake(true);
    });
    resize();
  }

  initThemeToggle();
  initAdminControls();
  initOceanScene();
})();
