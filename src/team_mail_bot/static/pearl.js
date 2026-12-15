(() => {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const ICONS = {
    moon: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>',
    sun: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>'
  };

  const oceanState = {
    mouseX: 0.5,
    mouseY: 0.5,
    targetMouseX: 0.5,
    targetMouseY: 0.5,
    dark: 0,
    targetDark: 0,
    time: 0
  };

  // Theme toggle (synced with login page)
  const themeBtn = document.getElementById('theme-toggle');
  const applyTheme = (isDark) => {
    document.documentElement.classList.toggle('dark', isDark);
    oceanState.targetDark = isDark ? 1 : 0;
    if (themeBtn) {
      themeBtn.innerHTML = isDark ? ICONS.sun : ICONS.moon;
      themeBtn.setAttribute('aria-pressed', String(isDark));
    }
    try { localStorage.setItem('nethinat-demo-theme', isDark ? 'dark' : 'light'); } catch (_) {}
  };

  let initialDark = false;
  try { initialDark = localStorage.getItem('nethinat-demo-theme') === 'dark'; } catch (_) {}
  oceanState.dark = initialDark ? 1 : 0;
  applyTheme(initialDark);

  if (themeBtn) {
    themeBtn.addEventListener('click', (e) => {
      const nextDark = !document.documentElement.classList.contains('dark');
      if (!document.startViewTransition || reducedMotion) {
        applyTheme(nextDark);
        return;
      }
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

  // Mobile sidebar drawer
  const sidebar = document.getElementById('sidebar');
  const backdrop = document.getElementById('sidebar-backdrop');
  const menuBtn = document.getElementById('menu-toggle');
  const setMenu = (open) => {
    if (sidebar) sidebar.classList.toggle('is-open', open);
    if (backdrop) backdrop.classList.toggle('is-open', open);
  };
  if (menuBtn) menuBtn.addEventListener('click', () => setMenu(!sidebar.classList.contains('is-open')));
  if (backdrop) backdrop.addEventListener('click', () => setMenu(false));

  // Quick table filter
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

  // Bulk select-all checkbox
  document.querySelectorAll('[data-select-all]').forEach((master) => {
    master.addEventListener('change', () => {
      document.querySelectorAll('input[type="checkbox"][name="email_id"]').forEach((cb) => {
        cb.checked = master.checked;
      });
    });
  });

  // Quick-fill user ID into credit adjustment form
  document.querySelectorAll('[data-fill-user]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const input = document.getElementById('credit-user-id');
      if (input) {
        input.value = btn.getAttribute('data-fill-user') || '';
        input.focus();
        input.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'center' });
      }
    });
  });

  // WebGL Underwater Ocean + Fish/Bubbles FX (shared with login screen)
  const oceanCanvas = document.getElementById('ocean-canvas');
  const fxCanvas = document.getElementById('fx-canvas');
  if (!oceanCanvas || !fxCanvas) return;
  const fxCtx = fxCanvas.getContext('2d');

  const gl = oceanCanvas.getContext('webgl', { antialias: false, alpha: false });
  let program = null;
  let uniforms = {};

  if (gl) {
    const vsSource = `
      attribute vec2 a_pos;
      varying vec2 v_uv;
      void main() { v_uv = a_pos * 0.5 + 0.5; gl_Position = vec4(a_pos, 0.0, 1.0); }
    `;
    const fsSource = `
      precision highp float;
      varying vec2 v_uv;
      uniform float u_time;
      uniform vec2 u_res;
      uniform vec2 u_mouse;
      uniform float u_dark;

      float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453123); }
      float noise(vec2 p) {
        vec2 i = floor(p); vec2 f = fract(p);
        vec2 u = f * f * (3.0 - 2.0 * f);
        return mix(mix(hash(i), hash(i + vec2(1.0, 0.0)), u.x),
                   mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x), u.y);
      }
      float fbm(vec2 p) {
        float v = 0.0; float a = 0.5;
        mat2 rot = mat2(0.8, 0.6, -0.6, 0.8);
        for (int i = 0; i < 4; i++) { v += a * noise(p); p = rot * p * 2.05; a *= 0.5; }
        return v;
      }

      void main() {
        vec2 uv = v_uv;
        float aspect = u_res.x / max(u_res.y, 1.0);
        vec2 p = vec2((uv.x - 0.5) * aspect, uv.y - 0.5);
        vec2 m = vec2((u_mouse.x - 0.5) * aspect, (1.0 - u_mouse.y) - 0.5);
        float distM = length(p - m);
        float bend = exp(-distM * 2.2) * 0.14;

        float surfaceY = 0.90 + sin(uv.x * 6.5 + u_time * 1.3) * 0.014 + sin(uv.x * 12.0 - u_time * 1.9) * 0.006;
        float aboveSurface = smoothstep(surfaceY - 0.025, surfaceY + 0.04, uv.y);

        vec3 lightTop = vec3(0.486, 0.831, 0.918);
        vec3 lightMid = vec3(0.133, 0.510, 0.682);
        vec3 lightBot = vec3(0.043, 0.192, 0.314);

        vec3 deepTop = vec3(0.035, 0.150, 0.270);
        vec3 deepMid = vec3(0.024, 0.095, 0.175);
        vec3 deepBot = vec3(0.010, 0.035, 0.080);

        float dMix = clamp(u_dark * 0.85, 0.0, 1.0);
        vec3 topCol = mix(lightTop, deepTop, dMix);
        vec3 midCol = mix(lightMid, deepMid, dMix);
        vec3 botCol = mix(lightBot, deepBot, dMix);

        vec3 col = uv.y > 0.5
          ? mix(midCol, topCol, (uv.y - 0.5) * 2.0)
          : mix(botCol, midCol, uv.y * 2.0);

        float rayCoord = (uv.x - 0.25) * aspect + (uv.y - 1.0) * (0.3 + bend * (m.x - p.x));
        float ray1 = fbm(vec2(rayCoord * 3.0 + u_time * 0.08, uv.y * 0.7));
        float ray2 = fbm(vec2(rayCoord * 5.6 - u_time * 0.11, uv.y * 1.1));
        float rays = pow(clamp(ray1 * 0.65 + ray2 * 0.55, 0.0, 1.0), 2.2);
        float rayFade = smoothstep(0.0, 0.95, uv.y) * (1.0 - 0.6 * dMix);
        col += mix(vec3(0.85, 0.98, 1.0), vec3(0.37, 0.92, 0.83), dMix) * rays * rayFade * 0.36;

        float c1 = fbm(vec2(p.x * 4.2 + u_time * 0.20, p.y * 4.2 - u_time * 0.14));
        float c2 = fbm(vec2(p.x * 5.0 - u_time * 0.16, p.y * 5.0 + u_time * 0.18));
        float caustic = smoothstep(0.46, 0.9, 1.0 - abs(c1 - c2) * 3.5);
        col += vec3(0.42, 0.95, 0.92) * caustic * 0.16 * (1.0 - 0.45 * dMix) * smoothstep(0.05, 0.88, uv.y);

        float meniscus = exp(-abs(uv.y - surfaceY) * 42.0);
        col += vec3(0.85, 0.98, 1.0) * meniscus * 0.42;
        col = mix(col, mix(vec3(0.68, 0.92, 0.98), vec3(0.04, 0.12, 0.22), u_dark), aboveSurface * 0.40);

        gl_FragColor = vec4(col, 1.0);
      }
    `;
    const compile = (type, src) => {
      const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s;
    };
    program = gl.createProgram();
    gl.attachShader(program, compile(gl.VERTEX_SHADER, vsSource));
    gl.attachShader(program, compile(gl.FRAGMENT_SHADER, fsSource));
    gl.linkProgram(program);
    gl.useProgram(program);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(program, 'a_pos');
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    uniforms = {
      time: gl.getUniformLocation(program, 'u_time'),
      res: gl.getUniformLocation(program, 'u_res'),
      mouse: gl.getUniformLocation(program, 'u_mouse'),
      dark: gl.getUniformLocation(program, 'u_dark')
    };
  }

  const isMobile = () => window.innerWidth < 768;
  const allFishes = [
    { x: 120, y: 0.16, vx: 0.55, scale: 0.88, kind: 'dolphin', phase: 0.0 },
    { x: -60, y: 0.34, vx: 0.46, scale: 0.80, kind: 'clown', phase: 1.2 },
    { x: 920, y: 0.72, vx: -0.44, scale: 0.82, kind: 'butterfly', phase: 2.5 },
    { x: 300, y: 0.85, vx: 0.50, scale: 0.78, kind: 'tang', phase: 0.9 }
  ];

  function drawFish(ctx, f, t, h) {
    const dir = f.vx >= 0 ? 1 : -1;
    const yy = f.y * h + Math.sin(t * 1.4 + f.phase) * 12;
    const wag = Math.sin(t * 6.5 + f.phase) * 0.14;
    ctx.save();
    ctx.translate(f.x, yy);
    ctx.scale(dir * f.scale, f.scale);
    ctx.rotate(Math.cos(t * 1.4 + f.phase) * 0.04);

    if (f.kind === 'dolphin') {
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
    } else if (f.kind === 'clown') {
      ctx.globalAlpha = 0.78;
      ctx.save(); ctx.translate(-16, 0); ctx.rotate(wag * 1.4);
      ctx.fillStyle = '#fb923c';
      ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-12, -9); ctx.lineTo(-12, 9); ctx.closePath(); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#fb923c';
      ctx.beginPath(); ctx.ellipse(0, 0, 18, 11, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = 'rgba(255,255,255,0.92)';
      ctx.fillRect(-5, -10, 4, 20); ctx.fillRect(6, -9, 3.5, 18);
      ctx.fillStyle = '#0f172a';
      ctx.beginPath(); ctx.arc(12, -2, 1.8, 0, Math.PI * 2); ctx.fill();
    } else if (f.kind === 'butterfly') {
      ctx.globalAlpha = 0.76;
      ctx.save(); ctx.translate(-15, 0); ctx.rotate(wag * 1.3);
      ctx.fillStyle = '#facc15';
      ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-11, -10); ctx.lineTo(-11, 10); ctx.closePath(); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#fde047';
      ctx.beginPath(); ctx.ellipse(0, 0, 16, 13, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#0f172a';
      ctx.beginPath(); ctx.arc(10, -3, 1.8, 0, Math.PI * 2); ctx.fill();
    } else {
      ctx.globalAlpha = 0.76;
      ctx.save(); ctx.translate(-16, 0); ctx.rotate(wag * 1.4);
      ctx.fillStyle = '#fde047';
      ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-11, -8); ctx.lineTo(-11, 8); ctx.closePath(); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#2563eb';
      ctx.beginPath(); ctx.ellipse(0, 0, 18, 11, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#0f172a';
      ctx.beginPath(); ctx.arc(11, -2, 1.8, 0, Math.PI * 2); ctx.fill();
    }
    ctx.restore();
  }

  const PLANKTON_RGB = ['103, 232, 249', '94, 234, 212', '253, 230, 138', '249, 168, 212'];
  const particles = [];

  function spawnParticle(x, y, opts = {}) {
    particles.push({
      x, y,
      vx: opts.vx ?? (Math.random() - 0.5) * 0.45,
      vy: opts.vy ?? -(0.4 + Math.random() * 1.0),
      r: opts.r ?? (1.5 + Math.random() * 3.2),
      alpha: opts.alpha ?? (0.35 + Math.random() * 0.45),
      life: 0,
      maxLife: opts.maxLife ?? (120 + Math.random() * 160),
      type: opts.type ?? 'bubble',
      hue: PLANKTON_RGB[Math.floor(Math.random() * PLANKTON_RGB.length)]
    });
  }

  const initialCount = isMobile() ? 16 : 32;
  for (let i = 0; i < initialCount; i++) {
    spawnParticle(Math.random() * window.innerWidth, Math.random() * window.innerHeight, {
      type: i % 2 === 0 ? 'bubble' : 'plankton',
      maxLife: 350 + Math.random() * 350
    });
  }

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = window.innerWidth;
    const h = window.innerHeight;
    oceanCanvas.width = w * dpr;
    oceanCanvas.height = h * dpr;
    fxCanvas.width = w * dpr;
    fxCanvas.height = h * dpr;
    fxCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (gl) gl.viewport(0, 0, oceanCanvas.width, oceanCanvas.height);
  }
  window.addEventListener('resize', resize);
  resize();

  window.addEventListener('pointermove', (e) => {
    oceanState.targetMouseX = e.clientX / window.innerWidth;
    oceanState.targetMouseY = e.clientY / window.innerHeight;
  });

  let lastTime = performance.now();
  function tick(now) {
    const dt = Math.min((now - lastTime) / 1000, 0.05);
    lastTime = now;
    if (!reducedMotion) oceanState.time += dt;

    oceanState.mouseX += (oceanState.targetMouseX - oceanState.mouseX) * 0.07;
    oceanState.mouseY += (oceanState.targetMouseY - oceanState.mouseY) * 0.07;
    oceanState.dark += (oceanState.targetDark - oceanState.dark) * 0.08;

    if (gl && program) {
      gl.uniform1f(uniforms.time, oceanState.time);
      gl.uniform2f(uniforms.res, oceanCanvas.width, oceanCanvas.height);
      gl.uniform2f(uniforms.mouse, oceanState.mouseX, oceanState.mouseY);
      gl.uniform1f(uniforms.dark, oceanState.dark);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }

    const w = window.innerWidth;
    const h = window.innerHeight;
    fxCtx.clearRect(0, 0, w, h);

    if (!reducedMotion) {
      const fishList = isMobile() ? allFishes.slice(0, 2) : allFishes;
      for (const f of fishList) {
        f.x += f.vx * (dt * 60);
        if (f.vx > 0 && f.x > w + 90) f.x = -90;
        if (f.vx < 0 && f.x < -90) f.x = w + 90;
        drawFish(fxCtx, f, oceanState.time, h);
      }

      const maxP = isMobile() ? 20 : 40;
      if (particles.length < maxP && Math.random() < 0.18) {
        spawnParticle(Math.random() * w, h + 10, { type: Math.random() > 0.45 ? 'bubble' : 'plankton' });
      }

      for (let i = particles.length - 1; i >= 0; i--) {
        const pt = particles[i];
        pt.life++;
        pt.x += pt.vx + Math.sin(oceanState.time * 2 + i) * 0.16;
        pt.y += pt.vy;
        const fade = Math.min(1, pt.life / 18) * Math.max(0, 1 - pt.life / pt.maxLife);
        const a = pt.alpha * fade;

        if (pt.type === 'bubble') {
          fxCtx.beginPath();
          fxCtx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
          fxCtx.strokeStyle = `rgba(255, 255, 255, ${a * 0.75})`;
          fxCtx.lineWidth = 1.1;
          fxCtx.stroke();
        } else {
          fxCtx.beginPath();
          fxCtx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
          fxCtx.fillStyle = `rgba(${pt.hue}, ${a})`;
          fxCtx.fill();
        }
        if (pt.life >= pt.maxLife || pt.y < -30) particles.splice(i, 1);
      }
    }

    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
})();
