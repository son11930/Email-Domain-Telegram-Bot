(() => {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia('(pointer: fine)').matches;

  const ICONS = {
    moon: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>',
    sun: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>'
  };

  const oceanCanvas = document.getElementById('ocean-canvas');
  const fxCanvas = document.getElementById('fx-canvas');
  const fxCtx = fxCanvas.getContext('2d');
  const card = document.getElementById('login-card');

  const state = {
    mouseX: 0.5,
    mouseY: 0.5,
    targetMouseX: 0.5,
    targetMouseY: 0.5,
    tiltX: 0,
    tiltY: 0,
    shiftX: 0,
    shiftY: 0,
    dark: 0,
    targetDark: 0,
    pulseX: 0.5,
    pulseY: 0.5,
    pulseTime: -10,
    time: 0,
    errorGlow: document.body.dataset.hasError === 'true' ? 1.0 : 0
  };

  const themeBtn = document.getElementById('theme-toggle');
  const applyTheme = (isDark) => {
    document.documentElement.classList.toggle('dark', isDark);
    state.targetDark = isDark ? 1 : 0;
    themeBtn.innerHTML = isDark ? ICONS.sun : ICONS.moon;
    themeBtn.setAttribute('aria-pressed', String(isDark));
    try { localStorage.setItem('nethinat-demo-theme', isDark ? 'dark' : 'light'); } catch (_) {}
  };

  let initialDark = false;
  try {
    initialDark = localStorage.getItem('nethinat-demo-theme') === 'dark';
  } catch (_) {}
  state.dark = initialDark ? 1 : 0;
  applyTheme(initialDark);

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
        { duration: 520, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', pseudoElement: '::view-transition-new(root)' }
      );
    }).catch(() => {});
  });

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
      uniform vec3 u_pulse;
      uniform float u_error;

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
        float bend = exp(-distM * 2.2) * 0.16;

        float surfaceY = 0.88 + sin(uv.x * 6.5 + u_time * 1.4) * 0.016 + sin(uv.x * 12.0 - u_time * 2.0) * 0.007;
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
        col += mix(vec3(0.85, 0.98, 1.0), vec3(0.37, 0.92, 0.83), dMix) * rays * rayFade * 0.40;

        float c1 = fbm(vec2(p.x * 4.2 + u_time * 0.22, p.y * 4.2 - u_time * 0.16));
        float c2 = fbm(vec2(p.x * 5.0 - u_time * 0.18, p.y * 5.0 + u_time * 0.20));
        float caustic = smoothstep(0.46, 0.9, 1.0 - abs(c1 - c2) * 3.5);
        col += vec3(0.42, 0.95, 0.92) * caustic * 0.18 * (1.0 - 0.45 * dMix) * smoothstep(0.05, 0.88, uv.y);

        col += vec3(0.37, 0.92, 0.83) * exp(-distM * 3.5) * 0.14;

        float pulseAge = u_time - u_pulse.z;
        if (pulseAge > 0.0 && pulseAge < 2.2) {
          vec2 pc = vec2((u_pulse.x - 0.5) * aspect, (1.0 - u_pulse.y) - 0.5);
          float d = length(p - pc);
          float ring = exp(-abs(d - pulseAge * 0.55) * 30.0) * (1.0 - pulseAge / 2.2);
          col += vec3(0.4, 0.95, 0.92) * ring * 0.55;
        }

        float meniscus = exp(-abs(uv.y - surfaceY) * 42.0);
        col += vec3(0.85, 0.98, 1.0) * meniscus * 0.52;
        col = mix(col, mix(vec3(0.68, 0.92, 0.98), vec3(0.04, 0.12, 0.22), u_dark), aboveSurface * 0.45);
        col = mix(col, vec3(0.65, 0.1, 0.25), u_error * 0.28);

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
      dark: gl.getUniformLocation(program, 'u_dark'),
      pulse: gl.getUniformLocation(program, 'u_pulse'),
      error: gl.getUniformLocation(program, 'u_error')
    };
  }

  const isMobile = () => window.innerWidth < 768;
  const allFishes = [
    { x: 120, y: 0.18, vx: 0.65, scale: 0.95, kind: 'dolphin', phase: 0.0 },
    { x: -60, y: 0.30, vx: 0.52, scale: 0.85, kind: 'clown', phase: 1.2 },
    { x: 920, y: 0.72, vx: -0.50, scale: 0.88, kind: 'butterfly', phase: 2.5 },
    { x: 300, y: 0.82, vx: 0.58, scale: 0.82, kind: 'tang', phase: 0.9 }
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
    } else if (f.kind === 'clown') {
      ctx.globalAlpha = 0.88;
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
      ctx.globalAlpha = 0.86;
      ctx.save(); ctx.translate(-15, 0); ctx.rotate(wag * 1.3);
      ctx.fillStyle = '#facc15';
      ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-11, -10); ctx.lineTo(-11, 10); ctx.closePath(); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#fde047';
      ctx.beginPath(); ctx.ellipse(0, 0, 16, 13, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#0f172a';
      ctx.beginPath(); ctx.arc(10, -3, 1.8, 0, Math.PI * 2); ctx.fill();
    } else {
      ctx.globalAlpha = 0.85;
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
      vx: opts.vx ?? (Math.random() - 0.5) * 0.5,
      vy: opts.vy ?? -(0.4 + Math.random() * 1.2),
      r: opts.r ?? (1.5 + Math.random() * 3.5),
      alpha: opts.alpha ?? (0.4 + Math.random() * 0.5),
      life: 0,
      maxLife: opts.maxLife ?? (120 + Math.random() * 160),
      type: opts.type ?? 'bubble',
      hue: PLANKTON_RGB[Math.floor(Math.random() * PLANKTON_RGB.length)]
    });
  }

  const initialCount = isMobile() ? 20 : 40;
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

  let lastTime = performance.now();
  function tick(now) {
    const dt = Math.min((now - lastTime) / 1000, 0.05);
    lastTime = now;
    if (!reducedMotion) state.time += dt;

    state.mouseX += (state.targetMouseX - state.mouseX) * 0.085;
    state.mouseY += (state.targetMouseY - state.mouseY) * 0.085;
    state.dark += (state.targetDark - state.dark) * 0.08;

    if (finePointer && !reducedMotion && card) {
      const targetTiltY = (state.mouseX - 0.5) * 14;
      const targetTiltX = (0.5 - state.mouseY) * 10;
      const targetShiftX = (state.mouseX - 0.5) * 16;
      const targetShiftY = (state.mouseY - 0.5) * 10;

      state.tiltX += (targetTiltX - state.tiltX) * 0.09;
      state.tiltY += (targetTiltY - state.tiltY) * 0.09;
      state.shiftX += (targetShiftX - state.shiftX) * 0.09;
      state.shiftY += (targetShiftY - state.shiftY) * 0.09;

      card.style.transform = `translate3d(${state.shiftX.toFixed(2)}px, ${state.shiftY.toFixed(2)}px, 0) rotateX(${state.tiltX.toFixed(2)}deg) rotateY(${state.tiltY.toFixed(2)}deg)`;
    }

    state.errorGlow += (0 - state.errorGlow) * 0.02;

    if (gl && program) {
      gl.uniform1f(uniforms.time, state.time);
      gl.uniform2f(uniforms.res, oceanCanvas.width, oceanCanvas.height);
      gl.uniform2f(uniforms.mouse, state.mouseX, state.mouseY);
      gl.uniform1f(uniforms.dark, state.dark);
      gl.uniform3f(uniforms.pulse, state.pulseX, state.pulseY, state.pulseTime);
      gl.uniform1f(uniforms.error, state.errorGlow);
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
        drawFish(fxCtx, f, state.time, h);
      }

      const maxP = isMobile() ? 24 : 50;
      if (particles.length < maxP && Math.random() < 0.22) {
        spawnParticle(Math.random() * w, h + 10, { type: Math.random() > 0.45 ? 'bubble' : 'plankton' });
      }

      for (let i = particles.length - 1; i >= 0; i--) {
        const pt = particles[i];
        pt.life++;
        pt.x += pt.vx + Math.sin(state.time * 2 + i) * 0.16;
        pt.y += pt.vy;
        const fade = Math.min(1, pt.life / 18) * Math.max(0, 1 - pt.life / pt.maxLife);
        const a = pt.alpha * fade;

        if (pt.type === 'bubble') {
          fxCtx.beginPath();
          fxCtx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
          fxCtx.strokeStyle = `rgba(255, 255, 255, ${a * 0.85})`;
          fxCtx.lineWidth = 1.2;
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

  window.addEventListener('pointermove', (e) => {
    state.targetMouseX = e.clientX / window.innerWidth;
    state.targetMouseY = e.clientY / window.innerHeight;
    if (card) {
      const rect = card.getBoundingClientRect();
      card.style.setProperty('--gx', `${e.clientX - rect.left}px`);
      card.style.setProperty('--gy', `${e.clientY - rect.top}px`);
    }
  });

  window.addEventListener('pointerleave', () => {
    state.targetMouseX = 0.5;
    state.targetMouseY = 0.5;
  });

  window.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.login-card, .top-actions')) return;
    state.pulseX = e.clientX / window.innerWidth;
    state.pulseY = e.clientY / window.innerHeight;
    state.pulseTime = state.time;
    for (let i = 0; i < 12; i++) {
      spawnParticle(e.clientX + (Math.random() - 0.5) * 16, e.clientY, {
        type: 'bubble',
        vx: (Math.random() - 0.5) * 1.4,
        vy: -(1.2 + Math.random() * 2.2),
        r: 1.8 + Math.random() * 4,
        maxLife: 90 + Math.random() * 50
      });
    }
  });

  const pwInput = document.getElementById('password');
  const togglePw = document.getElementById('toggle-pw');
  const errorMsg = document.getElementById('error-msg');
  const form = document.getElementById('pane-signin');

  document.querySelectorAll('.field input').forEach((input) => {
    input.addEventListener('focus', () => card && card.classList.add('has-focus'));
    input.addEventListener('blur', () => card && card.classList.remove('has-focus'));
  });

  if (togglePw && pwInput) {
    togglePw.addEventListener('click', () => {
      const show = pwInput.type === 'password';
      pwInput.type = show ? 'text' : 'password';
      togglePw.textContent = show ? 'ซ่อน' : 'แสดง';
    });
  }

  if (form) {
    form.addEventListener('submit', (e) => {
      const email = document.getElementById('email').value.trim();
      const pw = pwInput.value.trim();
      if (!email || !pw) {
        e.preventDefault();
        document.body.classList.remove('is-error');
        void document.body.offsetWidth;
        document.body.classList.add('is-error');
        state.errorGlow = 1.0;
        errorMsg.textContent = 'กรุณากรอกอีเมลและรหัสผ่านให้ครบถ้วน';
        setTimeout(() => document.body.classList.remove('is-error'), 1100);
      }
    });
  }
})();
